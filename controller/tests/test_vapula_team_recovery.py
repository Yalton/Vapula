import contextlib
import io
import json
import shutil
import unittest
from pathlib import Path
from unittest.mock import MagicMock
from unittest.mock import patch

from fleet import settings as fleet_settings
from vapula import engine, lead, team_messages
from team_fixture import TeamCase, piece


class RecoveryTests(TeamCase):
    def test_attached_opencode_builder_keeps_attempt_and_token(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        attempt = self.live("builder", "p1")
        self.store.update_attempt(attempt["id"], runtime="opencode")
        token = self.store.attempt(attempt["id"])["team_token_hash"]
        runtime = MagicMock()
        runtime.interrupted_by_restart.return_value = False
        self.eng = engine.Engine(self.store, self.cfg, self.git, self.cap, workspace_root=self.root / "ws",
                                 token="T", opencode_runtime=runtime)
        with patch.object(engine.Engine, "_stop_attempt") as stop:
            self.eng.recover()
        stop.assert_not_called()
        runtime.recover_attempt.assert_called_once()
        recovered = self.store.attempt(attempt["id"])
        self.assertIsNone(recovered["finished_at"])
        self.assertEqual(recovered["container"], attempt["container"])
        self.assertEqual(recovered["team_token_hash"], token)

    def restart(self):
        self.eng = engine.Engine(self.store, self.cfg, self.git, self.cap, workspace_root=self.root / "ws",
                                 token="T")
        self.eng.recover()

    def enable_auto_fallback(self):
        path = self.root / "fleet.json"
        raw = json.loads(path.read_text())
        for agent in raw["agents"]:
            if agent["id"] == "frontier":
                agent["engine"]["fallback_model"] = "fallback-model"
        path.write_text(json.dumps(raw))
        fleet_settings._cache.pop(path, None)
        self.cap.decide.side_effect = lambda c: (("local", "usage full") if c.id == "frontier"
                                                 else (c.provider or "local", ""))

    @staticmethod
    def import_partial(source, dest, *args, **kwargs):
        # Real import_candidate never carries read-only sibling fixtures forward.
        shutil.copytree(source, dest, dirs_exist_ok=True,
                        ignore=lambda root, names: {".fleet-repos"} if Path(root) == Path(source) else set())
        return MagicMock(workspace=Path(dest))

    def test_a_quota_fallback_lead_gets_the_teams_messages_again_as_new(self):
        self.tick()
        self.finish("lead", files={".fleet-lead.json": {"actions": [{"add_pieces": [piece("p1")]}]}})
        self.tick()
        builder = self.live("builder", "p1")
        team_messages.send(self.store, self.cfg, self.job, builder["id"], "lead", "which API?", urgent=True)
        self.tick()
        first = self.live("lead")
        self.enable_auto_fallback()
        self.store.add_events(self.job, [{"id": "lead-quota", "type": "error",
                                          "error": "You've hit your usage limit"}], role="lead")
        self.finish("lead", status="ERROR")
        self.tick()
        self.assertEqual(self.store.attempt(first["id"])["status"], "quota-switch")
        self.restart()
        with patch("fleet.recovery.import_candidate", side_effect=self.import_partial):
            self.tick()
        successor = self.live("lead")
        self.assertNotEqual(successor["id"], first["id"])
        state = json.loads((Path(successor["workspace"]) / lead.STATE_FILE).read_text())
        self.assertEqual([(m["text"], m["earlier"]) for m in state["agent_messages"]], [("which API?", False)])
        self.finish("lead", files={".fleet-lead.json": {"actions": [{"say": "use REST"}]}})
        self.tick()
        row = self.store.agent_messages(self.job)[0]
        self.assertEqual((row["delivered_attempt"], row["delivered_by"]), (successor["id"], "lead-state"))

    def test_lead_quota_handoff_survives_restart_without_new_run(self):
        self.tick()
        first = self.live("lead")
        (Path(first["workspace"]) / "lead-progress.txt").write_text("partial plan")
        self.enable_auto_fallback()
        self.store.add_events(self.job, [{"id": "lead-quota", "type": "error",
                                          "error": "You've hit your usage limit"}], role="lead")
        self.finish("lead", status="ERROR")
        self.tick()
        self.assertEqual(self.store.attempt(first["id"])["status"], "quota-switch")
        self.assertEqual(self.thread()["state"], "leading")
        runs = self.thread()["lead_runs"]
        self.restart()
        with patch("fleet.recovery.import_candidate", side_effect=self.import_partial):
            self.tick()
        successor = self.live("lead")
        self.assertIsNotNone(successor, (self.thread()["state"], self.thread()["reason"],
                                         [(a["status"], a["detail"]) for a in self.store.attempts(self.job)]))
        self.assertEqual((successor["provider"], successor["model"]), ("local", "fallback-model"))
        self.assertEqual(self.thread()["lead_runs"], runs)
        self.assertEqual((Path(successor["workspace"]) / "lead-progress.txt").read_text(), "partial plan")
        self.assertEqual(self.store.attempt(first["id"])["status"], "continued")

    def test_unchanged_lead_workspace_can_continue_after_quota(self):
        self.tick()
        first = self.live("lead")
        self.enable_auto_fallback()
        self.store.add_events(self.job, [{"id": "unchanged-lead-quota", "type": "error",
                                          "error": "You've hit your usage limit"}], role="lead")
        self.finish("lead", status="ERROR")
        self.tick()
        with patch("fleet.recovery.import_candidate", return_value=None) as imported:
            self.tick()
        imported.assert_called_once()
        successor = self.live("lead")
        self.assertIsNotNone(successor)
        self.assertEqual((successor["provider"], successor["continuation_of"]), ("local", first["id"]))

    def test_piece_review_quota_handoff_keeps_the_piece_unpublished(self):
        self.enable_auto_fallback()
        self.store.set_team(self.job, {"lead": "frontier", "builders": ["local", "codex"],
                                       "piece_reviewer": "frontier", "final_reviewer": "frontier",
                                       "max_parallel": 3}, ["o/r", "o/kit"])
        self.cap.decide.side_effect = lambda c: (("claude", "") if c.id == "frontier"
                                                 else (c.provider or "local", ""))
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        self.finish("builder", "p1")
        self.tick()
        first = self.live("piece-review", "p1")
        self.assertEqual(first["provider"], "claude")
        self.store.add_events(self.job, [{"id": "review-quota", "type": "error",
                                          "error": "You've hit your usage limit"}],
                              piece_id="p1", role="piece-review")
        self.cap.decide.side_effect = lambda c: (("local", "usage full") if c.id == "frontier"
                                                 else (c.provider or "local", ""))
        self.finish("piece-review", "p1", status="ERROR")
        self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "reviewing")
        self.git.open_pull.assert_not_called()
        self.cap.decide.side_effect = RuntimeError("broker unavailable after checkpoint")
        self.restart()
        with patch("fleet.recovery.import_candidate", side_effect=self.import_partial):
            self.tick()
        successor = self.live("piece-review", "p1")
        self.assertEqual((successor["provider"], successor["model"]), ("local", "fallback-model"))
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "reviewing")
        self.assertTrue(any("local model fallback-model" in e["event"].get("text", "")
                            for e in self.store.events(self.job)))

    def test_restart_during_local_builder_continuation_keeps_both_workspaces(self):
        self.enable_auto_fallback()
        self.store.set_team(self.job, {"lead": "frontier", "builders": ["frontier"],
                                       "piece_reviewer": "claude", "final_reviewer": "frontier",
                                       "max_parallel": 2}, ["o/r", "o/kit"])
        self.cap.decide.side_effect = lambda c: (("claude", "") if c.id == "frontier"
                                                 else (c.provider or "local", ""))
        self.tick()
        self.lead_says({"add_pieces": [piece("p1", builder="frontier")]})
        first = self.live("builder", "p1")
        Path(first["workspace"], "frontier.txt").write_text("frontier edit")
        self.store.add_events(self.job, [{"id": "builder-quota", "type": "error",
                                          "error": "You've hit your usage limit"}],
                              piece_id="p1", role="builder")
        self.cap.decide.side_effect = lambda c: (("local", "usage full") if c.id == "frontier"
                                                 else (c.provider or "local", ""))
        self.finish("builder", "p1", status="ERROR")
        self.tick()
        with patch("fleet.recovery.import_candidate", side_effect=self.import_partial):
            self.tick()
        local = self.live("builder", "p1")
        self.assertEqual((local["provider"], local["continuation_of"]), ("local", first["id"]))
        Path(local["workspace"], "local.txt").write_text("local edit")
        self.store.update_attempt(local["id"], runtime="opencode")
        with patch.object(engine.Engine, "_stop_attempt"):
            self.restart()
        self.assertEqual(self.store.attempt(local["id"])["status"], "quota-resume")
        with patch("fleet.recovery.import_candidate", side_effect=self.import_partial):
            self.tick()
        resumed = self.live("builder", "p1")
        self.assertEqual((resumed["provider"], resumed["model"], resumed["continuation_of"]),
                         ("local", "fallback-model", local["id"]))
        self.assertEqual(Path(resumed["workspace"], "frontier.txt").read_text(), "frontier edit")
        self.assertEqual(Path(resumed["workspace"], "local.txt").read_text(), "local edit")

    def test_team_restart_uses_only_a_completed_import_as_continuation_source(self):
        for imported in (False, True):
            with self.subTest(imported=imported):
                role = "lead" if imported else "final-review"
                parent = self.store.new_attempt(self.job, "team/recovery", str(self.root / f"parent-{role}"),
                                                "claude", role=role)
                self.store.update_attempt(parent, status="quota-switch", starting_sha="sha0",
                                          finished_at=engine.now())
                path = self.root / f"child-{role}"
                child = self.store.new_attempt(self.job, "team/recovery", str(path), "local", role=role,
                                               continuation_of=parent)
                self.store.update_attempt(child, container=f"fleet-direct-{child:016x}",
                                          starting_sha="sha0" if imported else "")
                if imported:
                    path.mkdir()
                with patch.object(self.eng, "_stop_attempt") as stop:
                    self.eng.team.recover()
                stop.assert_called_once()
                self.assertEqual(self.store.attempt(child)["status"],
                                 "quota-resume" if imported else "launch-failed")
                self.assertEqual(self.store.continuation_source(self.job, 0, role=role)["id"],
                                 child if imported else parent)

    def test_live_workers_are_found_again_and_merged_pieces_are_never_redone(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2")]})
        self.store.update_piece(self.job, "p2", state="merged")
        builder = self.live("builder", "p1")
        self.restart()
        self.assertEqual(self.live("builder", "p1")["id"], builder["id"])
        self.finish("builder", "p1")
        self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "reviewing")
        self.assertEqual(len(self.eng.team._attempts(self.thread(), "builder", "p2")), 1)

    def test_a_lead_run_interrupted_before_launch_is_rerun(self):
        self.tick()
        attempt = self.live("lead")
        self.store.update_attempt(attempt["id"], endpoint="", conversation="")
        self.restart()
        self.assertIsNotNone(self.store.attempt(attempt["id"])["finished_at"])
        self.assertIn("restarted", self.store.checkpoints(self.job))
        self.tick()
        self.assertNotEqual(self.live("lead")["id"], attempt["id"])

    def test_an_opencode_builder_is_restarted_because_its_session_died_with_the_process(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        attempt = self.live("builder", "p1")
        self.store.update_attempt(attempt["id"], runtime="opencode")
        # No OpenCode runtime in the fixture: the stop itself is the engine's business.
        with patch.object(engine.Engine, "_stop_attempt") as stop:
            self.restart()
        stop.assert_called_once()
        self.assertEqual(self.store.attempt(attempt["id"])["status"], "interrupted")
        self.tick()
        self.assertNotEqual(self.live("builder", "p1")["id"], attempt["id"])

    def test_a_stop_that_fails_during_recovery_does_not_stop_the_messenger(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2")]})
        first, second = self.live("builder", "p1"), self.live("builder", "p2")
        for attempt in (first, second):
            self.store.update_attempt(attempt["id"], runtime="opencode")
        with patch.object(engine.Engine, "_stop_attempt", side_effect=[RuntimeError("docker down"), None]), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.restart()
        self.assertIn("docker down", err.getvalue())
        self.assertEqual([self.store.attempt(a["id"])["status"] for a in (first, second)],
                         ["", "interrupted"])
        self.assertIsNone(self.store.attempt(first["id"])["finished_at"])

    def test_a_worker_that_never_named_a_container_is_not_stopped(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        attempt = self.live("builder", "p1")
        self.store.update_attempt(attempt["id"], runtime="opencode", container="", endpoint="", conversation="")
        with patch.object(engine.Engine, "_stop_attempt") as stop:
            self.restart()
        stop.assert_not_called()
        self.assertEqual(self.store.attempt(attempt["id"])["status"], "interrupted")

    def test_an_interrupted_final_review_wakes_the_lead(self):
        attempt_id = self.store.new_attempt(self.job, "team/final", str(self.root / "ws" / "final1"), "claude",
                                            role="final-review")
        self.restart()
        self.assertEqual(self.store.attempt(attempt_id)["status"], "interrupted")
        self.assertIn("final-review-failed: interrupted by a restart", self.store.checkpoints(self.job))

    def test_a_fleet_worker_kept_across_a_restart_keeps_its_team_token(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        builder = self.live("builder", "p1")
        token_hash = builder["team_token_hash"]
        self.assertRegex(token_hash, r"^[0-9a-f]{64}$")
        self.restart()
        self.assertEqual(self.store.attempt(builder["id"])["team_token_hash"], token_hash)
        self.assertEqual(self.store.attempt_for_team_token(token_hash)["id"], builder["id"])

    def test_workers_finished_by_a_restart_lose_their_team_tokens(self):
        self.tick()
        lead = self.live("lead")
        self.store.update_attempt(lead["id"], endpoint="", conversation="")  # interrupted before launch
        self.restart()
        self.assertEqual(self.store.attempt(lead["id"])["team_token_hash"], "")
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        builder = self.live("builder", "p1")
        self.store.update_attempt(builder["id"], runtime="opencode")  # its session died with the process
        with patch.object(engine.Engine, "_stop_attempt"):
            self.restart()
        self.assertEqual(self.store.attempt(builder["id"])["status"], "interrupted")
        self.assertEqual(self.store.attempt(builder["id"])["team_token_hash"], "")

    def test_a_worker_recovery_ends_loses_its_token_even_if_its_stop_fails(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        builder = self.live("builder", "p1")
        self.store.update_attempt(builder["id"], runtime="opencode")
        with patch.object(engine.Engine, "_stop_attempt", side_effect=RuntimeError("docker down")), \
                contextlib.redirect_stderr(io.StringIO()):
            self.restart()
        live = self.store.attempt(builder["id"])
        self.assertIsNone(live["finished_at"])  # the live attempt still owns its checkout
        self.assertEqual(live["team_token_hash"], "")

    def test_a_settled_opencode_turn_kept_by_recovery_holds_no_token(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        builder = self.live("builder", "p1")
        self.store.update_attempt(builder["id"], runtime="opencode")
        self.store.settle_opencode_attempt(builder["id"], self.job, {"id": "turn-end", "type": "message"},
                                           "FINISHED", piece_id="p1", role="builder")
        self.assertEqual(self.store.attempt(builder["id"])["team_token_hash"], "")
        # A row settled before settling revoked tokens is cleared by the restart.
        self.store.set_team_token(builder["id"], "b" * 64)
        self.restart()
        settled = self.store.attempt(builder["id"])
        self.assertIsNone(settled["finished_at"])  # its role handler still finishes it
        self.assertEqual(settled["team_token_hash"], "")

    def test_a_restart_clears_tokens_left_on_finished_attempts(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        lead = self.store.attempts(self.job)[0]
        # A crash between finishing an attempt and clearing its token, or a row from before revocation.
        self.store.set_team_token(lead["id"], "a" * 64)
        self.restart()
        self.assertEqual(self.store.attempt(lead["id"])["team_token_hash"], "")
        self.assertNotEqual(self.live("builder", "p1")["team_token_hash"], "")


if __name__ == "__main__":
    unittest.main()
