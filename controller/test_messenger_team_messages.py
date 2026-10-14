"""Messages between a team job's agents: addresses, the permission matrix, resolution and send()
(spec 2026-10-12-team-agent-messaging-design: Addressing, Limits, Owner messages to one agent)."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
from messenger import store as store_module
from messenger import team_messages as tm
from messenger.opencode_runtime import OpenCodeRuntime, _Session
from messenger.team_engine import TeamRunner
from messenger.config import Config
from messenger.store import Store

TEAM = {"lead": "frontier", "builders": ["local"], "piece_reviewer": "local",
        "final_reviewer": "frontier", "max_parallel": 3}
PIECE = {"repo": "o/r", "title": "t", "description": "d", "acceptance": "a", "builder": "local", "depends_on": []}


def config(**limits):
    return Config(contacts=(), repos=("o/r",), password_scrypt="", max_direct_workers=1,
                  team_limits=tuple(limits.items()))


class AddressTests(unittest.TestCase):
    def test_every_address_parses_to_an_attempt_role_and_back(self):
        for text, parsed in (("lead", ("lead", "")), ("p3", ("builder", "p3")), ("p0", ("builder", "p0")),
                             ("reviewer:p3", ("piece-review", "p3")), ("final-reviewer", ("final-review", "")),
                             ("builders", ("builders", ""))):
            with self.subTest(text=text):
                self.assertEqual(tm.parse_address(text), parsed)
                self.assertEqual(tm.format_address(*parsed), text)

    def test_anything_else_is_no_address(self):
        for text in ("owner", "p01", "p1000", "P3", " p3", "p3 ", "reviewer:", "reviewer:lead", "reviewer:p01",
                     "final-review", "builder", "piece-review", "Lead", "", None, 3, ["p1"]):
            with self.subTest(text=text):
                self.assertIsNone(tm.parse_address(text))


class PermissionTests(unittest.TestCase):
    """Addressing's table, and the owner's row from Owner messages to one agent."""

    ADDRESSES = ("lead", "p1", "p2", "reviewer:p1", "reviewer:p2", "final-reviewer", "builders")
    ALLOWED = {
        ("lead", ""): {"p1", "p2", "reviewer:p1", "reviewer:p2", "final-reviewer", "builders"},
        ("builder", "p1"): {"lead", "p2"},
        ("piece-review", "p1"): {"lead"},
        ("final-review", ""): {"lead"},
        ("owner", ""): {"p1", "p2", "reviewer:p1", "reviewer:p2", "final-reviewer", "builders"},
    }

    def test_the_matrix(self):
        for sender, allowed in self.ALLOWED.items():
            for to in self.ADDRESSES:
                with self.subTest(sender=sender, to=to):
                    reason = tm.refusal(*sender, *tm.parse_address(to))
                    if to in allowed:
                        self.assertIsNone(reason)
                    else:
                        self.assertIsInstance(reason, str)

    def test_refusals_say_why(self):
        self.assertIn("ask the lead", tm.refusal("builder", "p1", "piece-review", "p1"))
        self.assertIn("ask the lead", tm.refusal("builder", "p1", "final-review", ""))
        self.assertIn("only the lead", tm.refusal("builder", "p1", "builders", ""))
        self.assertIn("only the lead", tm.refusal("piece-review", "p1", "builder", "p2"))
        self.assertIn("verdict", tm.refusal("piece-review", "p1", "builder", "p1"))
        self.assertIn("message box", tm.refusal("owner", "", "lead", ""))
        self.assertEqual(tm.refusal("builder", "p1", "builder", "p1"), "that is your own address")
        self.assertEqual(tm.refusal("lead", "", "lead", ""), "that is your own address")
        self.assertIsNotNone(tm.refusal("someone", "", "lead", ""))

    def test_the_broadcast_reaches_every_piece_not_merged_or_cancelled(self):
        pieces = [{"id": f"p{n}", "state": state} for n, state in
                  enumerate(("pending", "building", "reviewing", "stuck", "merged", "cancelled"), 1)]
        self.assertEqual(tm.broadcast_pieces(pieces), ["p1", "p2", "p3", "p4"])


class SendTests(unittest.TestCase):
    def setUp(self):
        self.clock = datetime(2026, 10, 12, 10, 0, 0, tzinfo=timezone.utc)
        patcher = mock.patch.object(store_module, "now", side_effect=lambda: self.clock.isoformat(timespec="seconds"))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "m.db")
        self.cfg = config()
        self.tid = self.store.create_team("o/r", "Add co-op", TEAM, ["o/r"])
        self.store.add_pieces(self.tid, [dict(PIECE, id=f"p{n}") for n in (1, 2, 3)])
        self.lead = self.attempt("lead")
        self.p1 = self.attempt("builder", "p1")
        self.p2 = self.attempt("builder", "p2")

    def attempt(self, role, piece=""):
        return self.store.attempt(self.store.new_attempt(self.tid, "b", "/w", "local", piece_id=piece, role=role))

    def send(self, sender, to, text, **options):
        self.clock += timedelta(seconds=11)  # past the per-attempt spacing
        options.setdefault("limits", self.cfg)
        limits = options.pop("limits")
        return tm.send(self.store, limits, self.tid, sender, to, text, **options)

    def rows(self):
        return [(m["from_role"], m["from_piece"], m["to_role"], m["to_piece"], m["text"])
                for m in self.store.agent_messages(self.tid)]

    def test_a_builder_asks_the_lead(self):
        result = self.send(self.p2, "lead", "Is the port 8080?", urgent=True)
        self.assertEqual(result, {"ok": True, "left": 11, "woke": True, "wakes_left": 3, "skipped": [],
                                  "messages": [{"id": result["messages"][0]["id"], "to": "lead",
                                                "delivery": "next-run"}]})
        self.assertEqual(self.rows(), [("builder", "p2", "lead", "", "Is the port 8080?")])

    def test_delivery_is_the_inbox_of_a_live_worker_or_the_next_run(self):
        self.assertEqual(self.send(self.lead, "p1", "live")["messages"][0]["delivery"], "inbox")
        self.assertEqual(self.send(self.lead, "p3", "not started")["messages"][0]["delivery"], "next-run")
        self.assertEqual(self.send(self.lead, "reviewer:p1", "no reviewer yet")["messages"][0]["delivery"], "next-run")
        reviewer = self.attempt("piece-review", "p1")
        self.assertEqual(self.send(self.lead, "reviewer:p1", "now")["messages"][0]["delivery"], "inbox")
        self.store.update_attempt(reviewer["id"], finished_at=self.clock.isoformat())
        self.attempt("final-review")
        self.assertEqual(self.send(self.lead, "final-reviewer", "hi")["messages"][0]["delivery"], "inbox")
        # The lead reads its messages in the next run's state, even while a run is live.
        self.assertEqual(self.send(self.p1, "lead", "q")["messages"][0]["delivery"], "next-run")

    def test_resolve_names_the_newest_live_attempt_after_a_reassign(self):
        self.store.update_attempt(self.p1["id"], finished_at=self.clock.isoformat())
        self.assertEqual(tm.resolve(self.store, self.tid, "builder", "p1"),
                         {"address": "p1", "attempt": None, "delivery": "next-run"})
        self.store.update_piece(self.tid, "p1", state="stuck")
        # Kept for whichever builder the lead reassigns p1 to, if it does.
        self.assertEqual(self.send(self.lead, "p1", "for whoever builds p1 next")["messages"][0]["delivery"], "held")
        self.assertEqual(tm.resolve(self.store, self.tid, "builder", "p1")["delivery"], "held")
        self.assertEqual(self.send(self.lead, "reviewer:p1", "held too")["messages"][0]["delivery"], "held")
        self.store.update_piece(self.tid, "p1", state="pending")  # the lead reassigned it
        rebuilt = self.attempt("builder", "p1")
        self.assertEqual(tm.resolve(self.store, self.tid, "builder", "p1"),
                         {"address": "p1", "attempt": rebuilt["id"], "delivery": "inbox"})
        # Addresses resolve on delivery: the rebuilt builder's inbox has the message sent before it started.
        inbox = self.store.inbox(self.tid, "builder", "p1", rebuilt["id"])
        self.assertEqual([m["text"] for m in inbox["messages"]], ["for whoever builds p1 next"])

    def test_the_matrix_refuses_before_anything_is_stored(self):
        reviewer = self.attempt("piece-review", "p1")
        for sender, to in ((self.p1, "reviewer:p1"), (self.p1, "final-reviewer"), (self.p1, "builders"),
                           (self.p1, "p1"), (reviewer, "p1"), (reviewer, "p2"), (self.lead, "lead"), (None, "lead")):
            with self.subTest(sender=sender and sender["role"], to=to):
                result = self.send(sender, to, "hello")
                self.assertEqual((result["ok"], result["refused"]), (False, "not-allowed"))
                self.assertTrue(result["error"])
        self.assertEqual(self.rows(), [])
        self.assertTrue(self.send(reviewer, "lead", "p1 looks fine so far")["ok"])
        self.assertTrue(self.send(self.p1, "p2", "use v2 of the schema")["ok"])

    def test_the_role_checked_is_the_one_stored_not_the_callers_row(self):
        reviewer = self.attempt("piece-review", "p1")
        # A stale or forged row claiming the lead's role: the store reads the reviewer's.
        result = self.send(dict(reviewer, role="lead", piece_id=""), "p2", "do this")
        self.assertEqual((result["ok"], result["refused"]), (False, "not-allowed"))
        self.assertIn("reviewers message only the lead", result["error"])
        result = self.send(dict(reviewer, role="lead", piece_id=""), "builders", "all of you")
        self.assertEqual(result["refused"], "not-allowed")
        # A row claiming a reviewer's role for a builder: the builder may message another builder.
        self.assertTrue(self.send(dict(self.p1, role="piece-review"), "p2", "use v2")["ok"])
        self.assertEqual(self.rows(), [("builder", "p1", "builder", "p2", "use v2")])
        self.assertTrue(self.send(self.lead["id"], "p1", "by id")["ok"])  # the id alone will do

    def test_a_bad_merged_or_cancelled_address_is_no_such_address(self):
        self.store.update_piece(self.tid, "p2", state="merged")
        self.store.update_piece(self.tid, "p3", state="cancelled")
        for to in ("p2", "reviewer:p3", "p9", "owner", "p01", "everyone"):
            with self.subTest(to=to):
                self.assertEqual(self.send(self.lead, to, "hi"),
                                 {"ok": False, "refused": "address", "error": "no such address"})
        self.assertEqual(self.rows(), [])

    def test_the_lead_broadcasts_to_every_unfinished_piece(self):
        self.store.update_piece(self.tid, "p2", state="merged")
        self.store.add_pieces(self.tid, [dict(PIECE, id="p4")])
        self.store.update_piece(self.tid, "p4", state="stuck")
        result = self.send(self.lead, "builders", "the plan changed: use the v2 API", urgent=True)
        self.assertEqual([(m["to"], m["delivery"]) for m in result["messages"]],
                         [("p1", "inbox"), ("p3", "next-run"), ("p4", "held")])
        self.assertEqual((result["left"], result["woke"]), (None, False))
        self.assertEqual([r[3] for r in self.rows()], ["p1", "p3", "p4"])
        self.assertEqual(len({m["id"] for m in result["messages"]}), 3)

    def test_the_owner_messages_one_builder_or_all(self):
        result = self.send(None, "p1", "rename it", urgent=True)
        self.assertEqual((result["ok"], result["left"], result["woke"]), (True, None, False))
        self.assertEqual([m["to"] for m in self.send(None, "builders", "all of you")["messages"]], ["p1", "p2", "p3"])
        self.assertEqual({r[0] for r in self.rows()}, {"owner"})
        self.assertEqual(self.store.checkpoints(self.tid), [])

    def test_a_broadcast_that_would_pass_a_limit_part_way_stores_nothing(self):
        self.send(self.lead, "p1", "one")
        result = self.send(self.lead, "builders", "to all three", limits=config(messages_per_job=3))
        self.assertEqual({k: result[k] for k in ("ok", "refused", "count", "cap")},
                         {"ok": False, "refused": "messages_per_job", "count": 3, "cap": 3})
        self.assertEqual(self.rows(), [("lead", "", "builder", "p1", "one")])
        # So does the pair counter between the lead and one builder.
        for n in range(6):
            self.send(self.lead, "p2", f"p2 {n}")
        self.assertEqual(self.send(self.lead, "builders", "seventh to p2")["refused"], "pair_exchanges")
        self.assertEqual(len(self.rows()), 7)
        self.assertTrue(self.send(self.lead, "builders", "fits now", limits=config(pair_exchanges=7))["ok"])
        self.assertEqual(len(self.rows()), 10)

    def test_a_broadcast_skips_the_builders_that_already_have_it(self):
        self.send(self.lead, "p2", "use v2")
        result = self.send(self.lead, "builders", "use v2")
        self.assertEqual(([m["to"] for m in result["messages"]], result["skipped"]),
                         (["p1", "p3"], [{"to": "p2", "reason": "repeat"}]))
        self.assertEqual([r[3] for r in self.rows()], ["p2", "p1", "p3"])
        again = self.send(self.lead, "builders", "use v2")  # every builder has it now
        self.assertEqual((again["ok"], again["refused"]), (False, "repeat"))
        self.assertEqual(len(self.rows()), 3)

    def test_a_broadcast_with_no_unfinished_piece_is_no_such_address(self):
        for piece in ("p1", "p2", "p3"):
            self.store.update_piece(self.tid, piece, state="merged")
        self.assertEqual(self.send(self.lead, "builders", "anyone?")["refused"], "address")

    def test_the_limits_are_the_configs_and_refusals_carry_their_details(self):
        cfg = config(messages_per_attempt=2, message_chars=10)
        self.assertEqual(self.send(self.p1, "lead", "x" * 11, limits=cfg)["refused"], "message_chars")
        self.assertEqual(self.send(self.p1, "lead", "one", limits=cfg)["left"], 1)
        self.clock -= timedelta(seconds=8)
        early = self.send(self.p1, "p2", "two", limits=cfg)
        self.assertEqual((early["refused"], early["retry_after"]), ("message_interval_seconds", 7))
        self.assertEqual(self.send(self.p1, "p2", "two", limits=cfg)["left"], 0)
        spent = self.send(self.p1, "lead", "three", limits=cfg)
        self.assertEqual((spent["refused"], spent["count"], spent["cap"]), ("messages_per_attempt", 2, 2))
        self.assertNotIn("retry_after", spent)

    def test_owner_messages_skip_the_agents_limits_but_count_toward_the_job(self):
        cfg = config(messages_per_attempt=1, pair_exchanges=1, messages_per_job=8)
        for n in range(7):
            self.clock -= timedelta(seconds=10)  # no spacing for the owner either
            self.assertTrue(self.send(None, "p1", f"owner {n}", limits=cfg)["ok"])
        self.assertTrue(self.send(self.p1, "lead", "mine", limits=cfg)["ok"])  # the owner's took no budget of p1's
        self.assertEqual(self.send(None, "p2", "one more", limits=cfg)["refused"], "messages_per_job")

    def test_a_finished_job_a_finished_sender_and_empty_text(self):
        self.assertEqual(self.send(self.p1, "lead", "  ")["refused"], "text")
        self.store.update_attempt(self.p2["id"], finished_at=self.clock.isoformat())
        self.assertEqual(self.send(self.p2, "lead", "too late")["refused"], "sender")
        self.store.set_state(self.tid, "stopping", "owner stopped it")
        self.assertEqual(self.send(self.lead, "p1", "hi"),
                         {"ok": False, "refused": "finished", "error": "this job has finished"})
        self.assertEqual(self.send(None, "builders", "hi")["refused"], "finished")
        self.assertEqual(self.rows(), [])

    def test_a_sender_of_another_job_cannot_reach_this_one(self):
        other = self.store.create_team("o/r", "Other", TEAM, ["o/r"])
        stranger = self.store.attempt(self.store.new_attempt(other, "b", "/w", "local", piece_id="p1", role="builder"))
        self.assertEqual(self.send(stranger, "p2", "hi")["refused"], "sender")
        self.assertEqual(self.rows(), [])

    def tool_send(self, sender, to, text, **options):
        """A send_to_agent call. Its sender holds a team token, as /team-mcp's callers do, until its run ends."""
        row = self.store.attempt(sender["id"])
        if not row["team_token_hash"] and not row["finished_at"]:
            self.store.set_team_token(sender["id"], store_module.hash_team_token(f"token-{sender['id']}"))
        return self.send(sender, to, text, tool=True, **options)

    def test_a_running_lead_sends_at_most_lead_tool_messages_with_the_tool(self):
        # vap-7szr: a live lead looped on send_to_agent with 'ping', 'bye', 'ok', 'stop', ...
        cfg = config(lead_tool_messages=3, pair_exchanges=50)
        self.assertTrue(self.tool_send(self.lead, "builders", "the plan changed", limits=cfg)["ok"])  # counts once
        self.assertTrue(self.tool_send(self.lead, "p2", "ping", limits=cfg)["ok"])
        self.clock -= timedelta(seconds=11)  # no spacing for the lead: same second as the last send
        self.assertTrue(self.tool_send(self.lead, "p2", "bye", limits=cfg)["ok"])
        spent = self.tool_send(self.lead, "p2", "stop", limits=cfg)
        self.assertEqual((spent["ok"], spent["refused"], spent["count"], spent["cap"]),
                         (False, "lead_tool_messages", 3, 3))
        self.assertEqual(self.tool_send(self.lead, "builders", "end", limits=cfg)["refused"], "lead_tool_messages")
        self.assertEqual(len(self.rows()), 5)

    def test_identical_tool_sends_in_one_second_each_count(self):
        cfg = config(lead_tool_messages=3, pair_exchanges=50)
        for to in ("p1", "p2", "p3"):
            self.assertTrue(self.tool_send(self.lead, to, "ok", limits=cfg)["ok"])
            self.clock -= timedelta(seconds=11)  # every send in the same second
        self.assertEqual(self.tool_send(self.lead, "reviewer:p1", "ok", limits=cfg)["refused"], "lead_tool_messages")
        self.assertEqual(len(self.rows()), 3)

    def test_the_batch_is_not_capped_and_a_finished_run_cannot_use_the_tool(self):
        cfg = config(lead_tool_messages=1, pair_exchanges=50)
        self.assertTrue(self.tool_send(self.lead, "p1", "one", limits=cfg)["ok"])
        # A call authorized while the run was live, stored after finish_worker revoked its token.
        self.store.update_attempt(self.lead["id"], finished_at=self.clock.isoformat())
        self.assertEqual(self.tool_send(self.lead, "p2", "late", limits=cfg)["refused"], "sender")
        # The batch's message actions are sent after the run has finished, and are not capped.
        for n in range(4):
            self.assertTrue(self.send(self.lead, "p2", f"batch {n}", limits=cfg)["ok"])
        self.assertTrue(self.send(self.lead, "builders", "end", limits=cfg)["ok"])

    def test_the_lead_tool_cap_defaults_to_eight_sends(self):
        for n in range(8):
            self.assertTrue(self.tool_send(self.lead, f"p{n % 3 + 1}", f"note {n}")["ok"])
        self.assertEqual(self.tool_send(self.lead, "p1", "ninth")["refused"], "lead_tool_messages")
        # Builders keep their own per-attempt limit.
        self.assertTrue(self.tool_send(self.p1, "lead", "still mine")["ok"])


def _message(message_id, from_role, text, *, urgent=True, to_piece="p1", push_attempt=None):
    return {"id": message_id, "to_role": "builder", "to_piece": to_piece, "delivered_attempt": None,
            "push_attempt": push_attempt, "from_role": from_role, "urgent": urgent, "text": text}


class UrgentPushTests(unittest.TestCase):
    def runner(self, messages, attempts, runtime):
        store = SimpleNamespace(live_attempts=mock.Mock(return_value=attempts),
                                agent_messages=mock.Mock(return_value=messages))
        engine = SimpleNamespace(store=store, opencode_runtime=runtime, _clean=lambda exc, limit: str(exc)[:limit])
        runner = TeamRunner(engine)
        runner._log_once = mock.Mock()
        return runner, store

    def test_only_urgent_lead_or_owner_messages_to_live_opencode_builders_are_pushed(self):
        live = {"id": 8, "thread_id": "t", "role": "builder", "piece_id": "p1", "runtime": "opencode"}
        other = {"id": 9, "thread_id": "t", "role": "builder", "piece_id": "p2", "runtime": "opencode"}
        messages = [_message(1, "lead", "lead urgent"), _message(2, "owner", 'owner "urgent"\nnow'),
                    _message(3, "builder", "peer urgent"), _message(4, "owner", "owner normal", urgent=False),
                    _message(5, "lead", "already reserved", push_attempt=8)]
        runtime = SimpleNamespace(push_urgent=mock.Mock(return_value=False),
                                  push_backing_off=mock.Mock(return_value=False))
        runner, store = self.runner(messages, [live, other], runtime)
        runner._push_urgent_messages({"id": "t"})
        self.assertEqual(runtime.push_urgent.call_args_list, [
            mock.call(live, 1, 'Team message 1 (urgent). A message from your team lead: "lead urgent"\n'
                               "It is already marked read. Take it into account and carry on with your task."),
            mock.call(live, 2, 'Team message 2 (urgent). A message from the owner: "owner \\"urgent\\"\\nnow"\n'
                               "It is already marked read. Take it into account and carry on with your task.")])
        store.agent_messages.assert_called_once_with("t")  # once per job, not once per attempt

    def test_no_pending_urgent_message_reads_no_attempts(self):
        runtime = SimpleNamespace(push_urgent=mock.Mock())
        runner, store = self.runner([_message(1, "lead", "normal", urgent=False)], [], runtime)
        runner._push_urgent_messages({"id": "t"})
        store.live_attempts.assert_not_called()
        runtime.push_urgent.assert_not_called()

    def test_a_failed_push_backs_off_the_job(self):
        # The real path: the engine schedules the pushes on a real OpenCodeRuntime, and OpenCode
        # refuses them on the runtime's loop after push_urgent returned, so the messages are
        # unread again. The next tick sees the session refusing pushes and pauses the job's.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = Store(Path(tmp.name) / "messenger.db")
        runtime = OpenCodeRuntime(store, model="m", base_url="http://127.0.0.1:1/v1")
        self.addCleanup(runtime.close)
        thread_id = store.create_team("o/r", "task", TEAM, ["o/r"])
        store.add_pieces(thread_id, [dict(PIECE, id="p1")])
        attempt_id = store.new_attempt(thread_id, "team/p1", "/w", "local", runtime="opencode",
                                       piece_id="p1", role="builder")
        store.update_attempt(attempt_id, container="test-push")
        first = store.add_agent_message(thread_id, 0, "builder", "p1", "a", urgent=True)["id"]
        second = store.add_agent_message(thread_id, 0, "builder", "p1", "b", urgent=True)["id"]
        # No sleeps or timers: time.monotonic, which the loop's clock reads, is patched below.
        gate = asyncio.Event()

        async def refuse(*_args, **_kwargs):
            await gate.wait()  # both pushes start before either is refused
            return False
        harness = mock.MagicMock()
        harness.push_prompt = mock.AsyncMock(side_effect=refuse)
        session = _Session(mock.MagicMock(), harness, thread_id, attempt_id, 0, 0, piece_id="p1", role="builder")
        session.accepting = True

        async def install():
            runtime._sessions["test-push"] = session
        runtime._call(install())
        engine = SimpleNamespace(store=store, opencode_runtime=runtime, _clean=lambda exc, limit: str(exc)[:limit])
        runner = TeamRunner(engine)
        runner._log_once = mock.Mock()
        job = {"id": thread_id}
        with mock.patch("messenger.team_engine.time.monotonic", return_value=100.0):
            runner._push_urgent_messages(job)  # starts both pushes

            async def settled():
                gate.set()
                await asyncio.wait(list(session.pushes.values()))
            runtime._call(settled(), timeout=10)
            runner._log_once.assert_not_called()  # push_urgent itself did not fail
            runner._push_urgent_messages(job)
            runner._log_once.assert_called_once()
            self.assertIn("pushes pause", runner._log_once.call_args.args[1])
            with mock.patch.object(store, "agent_messages", wraps=store.agent_messages) as read:
                runner._push_urgent_messages(job)  # within the backoff: nothing is read
            read.assert_not_called()
        self.assertEqual(harness.push_prompt.await_count, 2)
        unread = [m["id"] for m in store.inbox(thread_id, "builder", "p1", attempt_id)["messages"]]
        self.assertEqual(unread, [first, second])

    def test_an_exception_from_push_urgent_backs_off_the_job(self):
        live = {"id": 8, "thread_id": "t", "role": "builder", "piece_id": "p1", "runtime": "opencode"}
        runtime = SimpleNamespace(push_urgent=mock.Mock(side_effect=TimeoutError("loop busy")))
        runner, store = self.runner([_message(1, "lead", "a"), _message(2, "lead", "b")], [live], runtime)
        with mock.patch("messenger.team_engine.time.monotonic", return_value=100.0):
            runner._push_urgent_messages({"id": "t"})
            runner._push_urgent_messages({"id": "t"})
        self.assertEqual(runtime.push_urgent.call_count, 1)  # the rest wait for the backoff
        self.assertEqual(store.agent_messages.call_count, 1)
        runner._log_once.assert_called_once()
        with mock.patch("messenger.team_engine.time.monotonic", return_value=131.0):
            runner._push_urgent_messages({"id": "t"})
        self.assertEqual(runtime.push_urgent.call_count, 2)

    def test_claude_attempts_stay_pull_only(self):
        live = {"id": 8, "thread_id": "t", "role": "builder", "piece_id": "p1", "runtime": "openhands"}
        runtime = SimpleNamespace(push_urgent=mock.Mock())
        runner, _ = self.runner([_message(1, "lead", "urgent")], [live], runtime)
        runner._push_urgent_messages({"id": "t"})
        runtime.push_urgent.assert_not_called()


if __name__ == "__main__":
    unittest.main()
