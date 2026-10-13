import contextlib
import io
import itertools
import json
import sqlite3
import unittest
from datetime import datetime
from unittest.mock import patch

from fleet import launch, settings as fleet_settings
from messenger import team
from messenger.store import hash_team_token
from settings_fixture import sample
from team_fixture import SETTINGS, TeamCase, piece


def settings_with(**changes):
    raw = sample()
    for agent in raw["agents"]:
        agent.update(changes.get(agent["id"], {}))
    return fleet_settings.validate(raw)


GOOD = {"lead": "frontier", "builders": ["local"], "piece_reviewer": "local",
        "final_reviewer": "frontier", "max_parallel": 3}


class ParseTests(unittest.TestCase):
    def test_a_good_team_parses(self):
        self.assertEqual(team.parse(GOOD), GOOD)

    def test_bad_shapes_name_their_field(self):
        cases = [({**GOOD, "builders": []}, "team.builders"),
                 ({**GOOD, "builders": ["a", "a"]}, "team.builders"),
                 ({**GOOD, "lead": "Not An Id"}, "team.lead"),
                 ({**GOOD, "max_parallel": 0}, "team.max_parallel"),
                 ({**GOOD, "max_parallel": True}, "team.max_parallel"),
                 ({k: v for k, v in GOOD.items() if k != "lead"}, "team"),
                 ("nope", "team")]
        for raw, field in cases:
            with self.subTest(raw=raw), self.assertRaises(team.TeamError) as caught:
                team.parse(raw)
            self.assertEqual(caught.exception.field, field)


class CheckTests(unittest.TestCase):
    def test_a_team_of_active_direct_agents_passes(self):
        self.assertEqual(team.check(GOOD, settings_with()), [])

    def test_archived_missing_and_ticket_only_agents_are_named(self):
        settings = settings_with(local={"archived": True})
        problems = team.check({**GOOD, "final_reviewer": "ghost"}, settings)
        self.assertIn(("team.builders.0", "Forge is archived"), problems)
        self.assertIn(("team.piece_reviewer", "Forge is archived"), problems)
        self.assertIn(("team.final_reviewer", "no agent ghost"), problems)

    def test_effective_parallel_never_exceeds_the_fleet_limit(self):
        self.assertEqual(team.effective_parallel(GOOD, 2), 2)
        self.assertEqual(team.effective_parallel(GOOD, 10), 3)


class OrderTests(unittest.TestCase):
    def test_builders_are_ordered_cheapest_first_keeping_the_owner_order_within_a_tier(self):
        settings = settings_with()
        order = team.builder_order({**GOOD, "builders": ["frontier", "claude", "local", "codex"]}, settings)
        self.assertEqual([b["agent"] for b in order], ["local", "claude", "codex", "frontier"])
        self.assertEqual(order[0]["tier"], "local")
        self.assertEqual(order[0]["name"], "Forge")

    def test_builders_that_take_no_direct_tasks_are_left_out(self):
        settings = settings_with(codex={"modes": ["tickets"]}, claude={"archived": True})
        order = team.builder_order({**GOOD, "builders": ["local", "codex", "claude"]}, settings)
        self.assertEqual([b["agent"] for b in order], ["local"])


class ReviewerTests(unittest.TestCase):
    PAIRS = (("qwen", "gpt-oss"), ("gpt-oss", "qwen"))

    def test_different_models_keep_the_chosen_reviewer(self):
        self.assertIsNone(team.reviewer_engine("qwen", "gpt-oss", self.PAIRS, "http://l/v1"))

    def test_same_model_swaps_to_the_paired_model_on_the_local_endpoint(self):
        swapped = team.reviewer_engine("qwen", "qwen", self.PAIRS, "http://l/v1")
        self.assertEqual((swapped.runtime, swapped.provider, swapped.model, swapped.endpoint),
                         ("opencode", "local", "gpt-oss", "http://l/v1"))

    def test_unpaired_model_takes_the_first_different_model_in_the_map(self):
        swapped = team.reviewer_engine("mistral", "mistral", self.PAIRS, "http://l/v1")
        self.assertEqual(swapped.model, "qwen")

    def test_no_alternative_means_no_swap(self):
        self.assertIsNone(team.reviewer_engine("qwen", "qwen", (), "http://l/v1"))


class TeamTokenTests(TeamCase):
    """Each team worker gets its own /team-mcp token; only its hash is kept, and ending the attempt clears it."""

    def setUp(self):
        super().setUp()
        tokens = (f"team-token-{i:04d}-{'x' * 32}" for i in itertools.count(1))
        minted = patch("messenger.team_engine.secrets.token_urlsafe", side_effect=lambda n: next(tokens))
        minted.start()
        self.addCleanup(minted.stop)

    def plan(self, *pieces):
        self.tick()
        self.lead_says({"add_pieces": list(pieces)})

    def token_of(self, attempt):
        call = next(c for c in self.launch.call_args_list if c.kwargs["name"] == attempt["container"])
        return call.kwargs["team_token"]

    def dump(self):
        with contextlib.closing(sqlite3.connect(self.root / "m.db")) as db:
            return "\n".join(db.iterdump())

    def test_every_team_worker_gets_its_own_token_and_only_its_hash_is_stored(self):
        # The token appears in a piece's description, so the builder's prompt carries it.
        self.plan(piece("p1") | {"description": "build p1 with team-token-0002-" + "x" * 32}, piece("p2"))
        lead = self.store.attempts(self.job)[0]
        builders = [self.live("builder", "p1"), self.live("builder", "p2")]
        tokens = [self.token_of(a) for a in (lead, *builders)]
        self.assertEqual(len(set(tokens)), 3)
        self.assertEqual(tokens[1], "team-token-0002-" + "x" * 32)
        for attempt, token in zip(builders, tokens[1:]):
            self.assertEqual(self.store.attempt(attempt["id"])["team_token_hash"], hash_team_token(token))
        self.assertIn("team-token-0002-", self.launch.call_args_list[1].args[1])  # the worker still sees its brief
        events = json.dumps(self.store.events(self.job))
        dump = self.dump()
        for token in tokens:
            self.assertNotIn(token, events)
        for token in (tokens[0], tokens[2]):  # p1's token is in its description, which the DB keeps
            self.assertNotIn(token, dump)
        prompt = next(e["event"]["text"] for e in self.store.events(self.job)
                      if e["event"]["id"] == f"prompt-{builders[0]['id']}")
        self.assertIn("[redacted]", prompt)

    def test_engine_spawn_redacts_the_token_from_the_recorded_prompt_and_other_spawns_get_none(self):
        token = "plain-team-token-" + "y" * 32
        workdir = self.root / "ws" / "w1"
        workdir.mkdir(parents=True)
        aid = self.store.new_attempt(self.job, "team/x", str(workdir), "claude", role="builder", piece_id="p1")
        self.eng.spawn(aid, workdir, "fleet-direct-a", f"do it; your token is {token}", "claude", None,
                       SETTINGS, use_opencode=False, team_token=token)
        self.assertEqual(self.launch.call_args.kwargs["team_token"], token)
        other = self.store.new_attempt(self.job, "team/y", str(workdir), "claude", role="builder", piece_id="p2")
        self.eng.spawn(other, workdir, "fleet-direct-b", "do it", "claude", None, SETTINGS, use_opencode=False)
        self.assertNotIn("team_token", self.launch.call_args.kwargs)
        texts = [e["event"]["text"] for e in self.store.events(self.job) if e["event"]["type"] == "fleet.prompt"]
        self.assertEqual(texts[0], "do it; your token is [redacted]")
        self.assertNotIn(token, json.dumps(self.store.events(self.job)))

    def test_finishing_a_worker_revokes_its_token(self):
        self.plan(piece("p1"))
        lead = self.store.attempts(self.job)[0]
        self.assertEqual(self.store.attempt(lead["id"])["team_token_hash"], "")  # finish_worker ended the lead
        builder = self.live("builder", "p1")
        self.assertNotEqual(builder["team_token_hash"], "")
        self.finish("builder", "p1")
        self.tick()
        self.assertEqual(self.store.attempt(builder["id"])["team_token_hash"], "")
        self.assertIsNone(self.store.attempt_for_team_token(hash_team_token(self.token_of(builder))))

    def test_a_timed_out_worker_loses_its_token(self):
        self.plan(piece("p1"))
        first = self.live("builder", "p1")
        started = datetime.fromisoformat(first["created_at"]).timestamp()
        self.eng.clock = lambda: started + self.cfg.limit("builder_timeout_seconds") + 1
        self.tick()
        self.assertEqual(self.store.attempt(first["id"])["status"], "TIMED_OUT")
        self.assertEqual(self.store.attempt(first["id"])["team_token_hash"], "")

    def test_a_failed_launch_revokes_the_token_and_keeps_it_out_of_the_reason(self):
        self.tick()

        def refused(workdir, prompt, provider, **kw):
            raise RuntimeError(f"docker run failed: --env TEAM={kw['team_token']}")

        self.launch.side_effect = refused
        with contextlib.redirect_stderr(io.StringIO()):
            self.lead_says({"add_pieces": [piece("p1")]})
        failed = [a for a in self.store.attempts(self.job) if a["status"] == "launch-failed"]
        self.assertTrue(failed)
        for attempt in failed:
            self.assertEqual(attempt["team_token_hash"], "")
            self.assertIn("[redacted]", attempt["detail"])
        self.assertNotIn("team-token-", self.dump())

    def test_a_finished_worker_whose_stop_fails_holds_no_token(self):
        self.plan(piece("p1"))
        builder = self.finish("builder", "p1")
        with patch("fleet.launch.stop_and_revoke", side_effect=launch.StopFailed("docker timed out")), \
                contextlib.redirect_stderr(io.StringIO()):
            self.tick()
        live = self.store.attempt(builder["id"])
        self.assertEqual((live["status"], live["finished_at"]), ("FINISHED", None))  # cleanup is retried
        self.assertEqual(live["team_token_hash"], "")

    def test_a_failed_launch_whose_cleanup_fails_still_revokes_the_token(self):
        aid = self.store.new_attempt(self.job, "team/x", str(self.root / "ws" / "x"), "claude",
                                     role="builder", piece_id="p1")
        self.store.set_team_token(aid, "c" * 64)
        with patch("fleet.launch.stop_and_revoke", side_effect=RuntimeError("docker down")):
            why = self.eng.abort_spawn(aid, "fleet-direct-x", RuntimeError("docker run failed"))
        self.assertIn("cleanup failed", why)
        failed = self.store.attempt(aid)
        self.assertEqual((failed["status"], failed["team_token_hash"]), ("launch-failed", ""))

    def test_a_cancelled_piece_revokes_its_builder_token(self):
        self.plan(piece("p1"))
        builder = self.live("builder", "p1")
        self.eng.team._cancel_piece(self.thread(), "p1", "not needed")
        self.assertEqual(self.store.attempt(builder["id"])["team_token_hash"], "")
