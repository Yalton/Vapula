import dataclasses
import contextlib
import io
import json
import os
import shutil
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from fleet import settings as fleet_settings
from vapula import capacity
from team_fixture import TEAM, TeamCase, piece


class FinalTests(TeamCase):
    def merged_one(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        self.finish("builder", "p1")
        self.tick()
        self.review("p1", "approve")
        self.git.pull.return_value = {"state": "open", "merged": True}
        self.tick()  # merged: the lead wakes

    def test_the_lead_asks_for_a_final_review_over_every_repository(self):
        self.merged_one()
        self.lead_says({"final_review": True})
        self.assertEqual(self.thread()["state"], "final-review")
        attempt = self.live("final-review")
        kwargs = self.launch.call_args.kwargs
        self.assertEqual(kwargs["writable"], (".fleet-final-review.json",))
        prompt = self.launch.call_args.args[1]
        bases = json.loads(self.thread()["bases_json"])
        self.assertIn(f"after commit {bases['o/r']}", prompt)
        self.assertTrue((Path(attempt["workspace"]) / ".fleet-repos" / "o__kit" / ".git").is_dir())

    def test_the_final_review_prompt_lists_changed_files_from_the_reviewers_clones(self):
        self.merged_one()
        calls = []

        def changed_files(workspace, base, head):
            # Called after _start clones each integration branch into the reviewer's workspace.
            self.assertTrue((Path(workspace) / ".git").is_dir())
            calls.append((Path(workspace), base, head))
            return ['A "kit/save.py"'] if Path(workspace).name == "o__kit" else ['M "game.py"']
        with patch("fleet.recovery.changed_files", side_effect=changed_files):
            self.lead_says({"final_review": True})
        workspace = Path(self.live("final-review")["workspace"])
        bases = json.loads(self.thread()["bases_json"])
        self.assertEqual(calls, [(workspace, bases["o/r"], "HEAD"),
                                 (workspace / ".fleet-repos" / "o__kit", bases["o/kit"], "HEAD")])
        prompt = self.launch.call_args.args[1]
        self.assertIn(f'after commit {bases["o/r"]}:\n  - M "game.py"\n', prompt)
        self.assertIn(f'after commit {bases["o/kit"]}:\n  - A "kit/save.py"\n', prompt)

    def test_a_message_for_the_final_reviewer_is_in_its_prompt_and_delivered(self):
        self.merged_one()
        sent = self.store.add_agent_message(self.job, 0, "final-review", "", "check the save files")["id"]
        with patch.dict(os.environ, {"FLEET_TEAM_MCP_URL": "http://172.17.0.1:8801/team-mcp"}):
            self.lead_says({"final_review": True})
        attempt = self.live("final-review")
        prompt = self.launch.call_args.args[1]
        self.assertIn(f'from the owner (message {sent}): "check the save files"', prompt)
        self.assertIn("You may message only the lead", prompt)
        self.assertIn(".fleet-final-review.json", prompt)
        row = next(m for m in self.store.agent_messages(self.job) if m["id"] == sent)
        self.assertEqual((row["delivered_attempt"], row["delivered_by"]), (attempt["id"], "prompt"))

    def test_a_final_reviewer_that_fails_to_launch_leaves_its_message_unread(self):
        self.merged_one()
        sent = self.store.add_agent_message(self.job, 0, "final-review", "", "check the save files")["id"]
        self.launch.side_effect = RuntimeError("docker run failed")
        self.lead_says({"final_review": True})
        self.assertIsNone(self.live("final-review"))
        row = next(m for m in self.store.agent_messages(self.job) if m["id"] == sent)
        self.assertIsNone(row["delivered_attempt"])

    def test_lead_cannot_start_final_review_while_a_builder_is_working(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        builder = self.live("builder", "p1")
        self.store.add_checkpoint(self.job, "owner-message")
        self.tick()
        self.lead_says({"final_review": True})
        self.assertIsNone(self.live("final-review"))
        self.assertNotEqual(self.thread()["state"], "final-review")
        self.assertIsNone(self.store.attempt(builder["id"])["finished_at"])
        self.assertTrue(self.woke("rejected: final review needs every piece merged, stuck or cancelled: p1"))

    def test_final_review_budget_and_exhaustion_reason_are_visible(self):
        self.cfg._cfg = dataclasses.replace(self.cfg._cfg, team_limits=(("final_review_budget", 800_000),))
        self.merged_one()
        self.lead_says({"final_review": True})
        self.assertEqual(self.launch.call_args.kwargs["settings"]["broker_budget"], 800_000)
        self.store.add_events(self.job, [{"id": "final-budget", "type": "error", "error": "budget exhausted"}],
                              role="final-review")
        self.finish("final-review", status="ERROR")
        self.tick()
        self.assertTrue(self.woke("final-review-failed: the final reviewer ended ERROR: budget exhausted"))

    def test_final_review_waits_for_its_agent_capacity_and_retries(self):
        self.merged_one()
        for i in range(self.workers):
            other = self.store.create_direct("frontier", "o/r", f"other task {i}")
            self.store.set_state(other, "running", "")
        self.lead_says({"final_review": True})
        self.assertEqual(self.thread()["state"], "epic-final-pending")
        self.assertIsNone(self.live("final-review"))
        self.assertEqual(self.thread()["reason"],
                         f"waiting: frontier has {self.workers} jobs running (limit {self.workers})")
        self.store.set_state(other, "merged", "")
        self.tick()
        self.assertEqual(self.thread()["state"], "final-review")

    def test_local_final_review_waits_for_model_slot_and_retries_without_new_lead_run(self):
        self.merged_one()
        raw = json.loads((self.root / "fleet.json").read_text())
        raw["team"]["final_reviewer"] = "local"
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.store.set_team(self.job, raw["team"], ["o/r", "o/kit"])
        busy = [True]
        self.cap.local_wait.side_effect = lambda model, endpoint: (
            capacity.LOCAL_SLOT_WAIT if busy[0] else None)
        self.lead_says({"final_review": True})
        self.assertEqual(self.thread()["state"], "epic-final-pending")
        self.assertIn(capacity.LOCAL_SLOT_WAIT, self.thread()["reason"])
        self.assertEqual(self.thread()["final_rounds"], 0)
        self.assertIsNone(self.live("final-review"))
        lead_runs = self.thread()["lead_runs"]
        busy[0] = False
        self.tick()
        self.assertEqual(self.thread()["state"], "final-review")
        self.assertEqual(self.thread()["lead_runs"], lead_runs)
        self.assertIsNotNone(self.live("final-review"))
        self.assertIsNotNone(self.live("final-review"))

    def test_pending_final_review_keeps_settling_its_own_workers(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        path = self.root / "fleet.json"
        raw = json.loads(path.read_text())
        raw["agents"][-1]["max_concurrent"] = 1
        occupied = self.store.create_direct("frontier", "o/r", "reviewer busy")
        self.store.set_state(occupied, "running")
        path.write_text(json.dumps(raw))
        self.store.set_state(self.job, "epic-final-pending", "waiting for review")
        self.finish("builder", "p1")
        self.tick()
        self.assertIsNotNone(self.live("piece-review", "p1"))
        self.assertIsNone(self.live("final-review"))
        self.assertEqual(self.thread()["reason"], "waiting: frontier has 1 job running (limit 1)")
        self.store.set_state(occupied, "merged")
        self.review("p1", "approve")
        self.assertIsNotNone(self.live("final-review"))

    def test_unavailable_pending_final_reviewer_wakes_the_lead(self):
        self.store.set_state(self.job, "epic-final-pending", "waiting for review")
        self.cap.decide.side_effect = lambda contact: (None, "usage exhausted")
        self.tick()
        self.assertEqual(self.thread()["state"], "leading")
        self.assertTrue(any("final-review-failed" in c for c in self.store.checkpoints(self.job)))

    def test_piece_review_failure_keeps_pending_final_parked(self):
        raw = json.loads((self.root / "fleet.json").read_text())
        raw["team"]["final_reviewer"] = "codex"
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.store.set_team(self.job, raw["team"], ["o/r", "o/kit"])
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        self.finish("builder", "p1")
        self.tick()
        self.finish("piece-review", "p1", status="ERROR")
        self.tick()
        self.assertIsNotNone(self.live("piece-review", "p1"))
        self.store.set_state(self.job, "epic-final-pending", "waiting for review")
        self.finish("piece-review", "p1", status="ERROR")
        self.tick()
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("review failed twice", self.thread()["reason"])
        self.assertIsNone(self.live("final-review"))

    def test_approval_lets_the_lead_finish_the_job(self):
        self.merged_one()
        self.lead_says({"final_review": True})
        self.finish("final-review", files={".fleet-final-review.json": {"verdict": "approve"}})
        self.tick()
        self.assertTrue(self.woke("final-review-done"))
        self.tick()
        self.lead_says({"done": "Co-op is in."})
        self.assertEqual(self.thread()["state"], "merged")

    def test_lead_timeout_stops_worker_and_wakes_a_retry(self):
        self.tick()
        first = self.live("lead")
        started = datetime.fromisoformat(first["created_at"]).timestamp()
        self.eng.clock = lambda: started + self.cfg.limit("lead_timeout_seconds") + 1
        self.tick()
        self.assertEqual(self.store.attempt(first["id"])["status"], "TIMED_OUT")
        self.assertTrue(self.woke("rejected: the lead timed out after 1800 seconds"))

    def test_final_reviewer_timeout_wakes_the_lead_without_approval(self):
        self.merged_one()
        self.lead_says({"final_review": True})
        first = self.live("final-review")
        started = datetime.fromisoformat(first["created_at"]).timestamp()
        self.eng.clock = lambda: started + self.cfg.limit("final_review_timeout_seconds") + 1
        self.tick()
        self.assertEqual(self.store.attempt(first["id"])["status"], "TIMED_OUT")
        self.assertTrue(self.woke("final-review-failed: the final reviewer timed out after 900 seconds"))
        self.assertEqual([r for r in self.store.reviews(self.job) if r["kind"] == "final"], [])

    def test_parked_lead_timeout_stops_and_revokes_without_resuming_job(self):
        self.tick()
        attempt = self.live("lead")
        self.store.set_state(self.job, "needs-you", "waiting for owner")
        started = datetime.fromisoformat(attempt["created_at"]).timestamp()
        self.eng.clock = lambda: started + self.cfg.limit("lead_timeout_seconds") + 1
        with patch("fleet.launch.stop_and_revoke") as stop:
            self.eng.team.tick()
        stop.assert_called_once_with(attempt["container"])
        self.assertEqual(self.store.attempt(attempt["id"])["status"], "TIMED_OUT")
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("timed out", self.thread()["reason"])
        self.assertEqual(self.store.checkpoints(self.job), [])

    def test_parked_looping_lead_stops_even_after_its_deadline(self):
        self.tick()
        attempt = self.live("lead")
        self.store.update_attempt(attempt["id"], runtime="opencode-worker")
        self.store.set_state(self.job, "needs-you", "waiting for owner")
        started = datetime.fromisoformat(attempt["created_at"]).timestamp()
        self.eng.clock = lambda: started + self.cfg.limit("lead_timeout_seconds") + 1
        for n in range(16):
            self.store.add_events(self.job, [{"id": f"parked-grep-{n}", "type": "tool_call",
                                             "tool": "grep", "args": {"path": str(n % 2)},
                                             "callId": f"parked-call-{n}", "status": "completed",
                                             "output": "No files found"}], role="lead")
        with patch("fleet.launch.stop_and_revoke") as stop:
            self.eng.team.tick()
        stop.assert_called_once_with(attempt["container"])
        self.assertEqual(self.store.attempt(attempt["id"])["status"], "ERROR")
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("waiting for owner", self.thread()["reason"])
        self.assertIn("repeated identical tool results", self.thread()["reason"])
        self.assertEqual(self.store.checkpoints(self.job), [])

    def test_parked_quota_error_keeps_its_local_continuation(self):
        self.tick()
        first = self.live("lead")
        raw = json.loads((self.root / "fleet.json").read_text())
        next(a for a in raw["agents"] if a["id"] == "frontier")["engine"]["fallback_model"] = "fallback-model"
        (self.root / "fleet.json").write_text(json.dumps(raw))
        fleet_settings._cache.pop(self.root / "fleet.json", None)
        (Path(first["workspace"]) / "lead-progress.txt").write_text("partial plan")
        self.store.add_events(self.job, [{"id": "parked-quota", "type": "error",
                                          "error": "You've hit your usage limit"}], role="lead")
        self.store.add_events(self.job, [{"id": "mentioned-loop", "type": "token",
                                          "content": "lead repeated the same tool call and result 8 times"}], role="lead")
        self.cap.decide.side_effect = lambda contact: ("local", "usage full")
        self.status[first["id"]] = "ERROR"
        self.store.set_state(self.job, "needs-you", "waiting for owner")
        self.eng.team.tick()
        self.assertIsNone(self.store.attempt(first["id"])["finished_at"])
        self.assertEqual(self.thread()["reason"], "waiting for owner")

        self.store.add_checkpoint(self.job, "owner-message")
        self.eng.team.tick()
        self.assertEqual(self.store.attempt(first["id"])["status"], "quota-switch")

        def imported(source, dest, *args, **kwargs):
            shutil.copytree(source, dest, dirs_exist_ok=True,
                            ignore=lambda root, names: {".fleet-repos"} if Path(root) == Path(source) else set())
            return MagicMock(workspace=Path(dest))

        with patch("fleet.recovery.import_candidate", side_effect=imported):
            self.eng.team.tick()
        second = self.live("lead")
        self.assertEqual((second["provider"], second["continuation_of"]), ("local", first["id"]))
        self.assertEqual((Path(second["workspace"]) / "lead-progress.txt").read_text(), "partial plan")

    def test_parked_final_reviewer_timeout_stops_and_revokes(self):
        self.merged_one()
        self.lead_says({"final_review": True})
        attempt = self.live("final-review")
        self.store.set_state(self.job, "needs-you", "waiting for owner")
        started = datetime.fromisoformat(attempt["created_at"]).timestamp()
        self.eng.clock = lambda: started + self.cfg.limit("final_review_timeout_seconds") + 1
        with patch("fleet.launch.stop_and_revoke") as stop:
            self.eng.team.tick()
        stop.assert_called_once_with(attempt["container"])
        self.assertEqual(self.store.attempt(attempt["id"])["status"], "TIMED_OUT")
        self.assertEqual(self.thread()["state"], "needs-you")

    def test_parked_lead_timeout_survives_piece_processing_error(self):
        self.tick()
        attempt = self.live("lead")
        self.store.set_state(self.job, "needs-you", "waiting for owner")
        started = datetime.fromisoformat(attempt["created_at"]).timestamp()
        self.eng.clock = lambda: started + self.cfg.limit("lead_timeout_seconds") + 1
        with patch.object(self.eng.team, "_advance_pieces", side_effect=RuntimeError("Gitea down")), \
                patch("fleet.launch.stop_and_revoke") as stop:
            self.eng.team.tick()
        stop.assert_called_once_with(attempt["container"])
        self.assertEqual(self.store.attempt(attempt["id"])["status"], "TIMED_OUT")
        self.assertEqual(self.thread()["state"], "needs-you")
    def test_a_parked_piece_error_is_logged_once_not_every_tick(self):
        self.tick()
        self.store.set_state(self.job, "needs-you", "waiting for owner")
        err = io.StringIO()
        with patch.object(self.eng.team, "_advance_pieces", side_effect=RuntimeError("Gitea down")), \
                contextlib.redirect_stderr(err):
            for _ in range(3):
                self.eng.team.tick()
        self.assertEqual(err.getvalue().count("Gitea down"), 1, err.getvalue())
        self.eng.team.tick()  # the piece steps again
        with patch.object(self.eng.team, "_advance_pieces", side_effect=RuntimeError("Gitea down")), \
                contextlib.redirect_stderr(err):
            self.eng.team.tick()
        self.assertEqual(err.getvalue().count("Gitea down"), 2, err.getvalue())

    def test_final_review_quota_handoff_keeps_the_same_round_and_requires_a_verdict(self):
        self.merged_one()
        raw = json.loads((self.root / "fleet.json").read_text())
        next(a for a in raw["agents"] if a["id"] == "frontier")["engine"]["fallback_model"] = "fallback-model"
        (self.root / "fleet.json").write_text(json.dumps(raw))
        fleet_settings._cache.pop(self.root / "fleet.json", None)
        self.lead_says({"final_review": True})
        first = self.live("final-review")
        (Path(first["workspace"]) / "review-progress.txt").write_text("partial review")
        self.store.add_events(self.job, [{"id": "final-quota", "type": "error",
                                          "error": "You've hit your usage limit"}], role="final-review")
        self.cap.decide.side_effect = lambda c: (("local", "usage full") if c.id == "frontier"
                                                 else (c.provider or "local", ""))
        self.finish("final-review", status="ERROR")
        self.tick()
        self.assertEqual(self.store.attempt(first["id"])["status"], "quota-switch")
        self.assertEqual(self.thread()["final_rounds"], 1)

        def imported(source, dest, *args, **kwargs):
            # The real importer excludes the prior attempt's read-only repo fixtures.
            shutil.copytree(source, dest, dirs_exist_ok=True,
                            ignore=lambda root, names: {".fleet-repos"} if Path(root) == Path(source) else set())
            return MagicMock(workspace=Path(dest))

        with patch("fleet.recovery.import_candidate", side_effect=imported):
            self.tick()
        second = self.live("final-review")
        self.assertEqual((second["provider"], second["model"]), ("local", "fallback-model"))
        self.assertEqual(self.thread()["final_rounds"], 1)
        self.assertEqual((Path(second["workspace"]) / "review-progress.txt").read_text(), "partial review")
        self.assertEqual([r for r in self.store.reviews(self.job) if r["kind"] == "final"], [])
        # A crash after successor launch but before predecessor consumption leaves this marker stale.
        self.store.update_attempt(first["id"], status="quota-switch")
        self.finish("final-review", files={".fleet-final-review.json": {"verdict": "approve"}})
        self.tick()
        self.assertTrue(self.woke("final-review-done"))
        self.assertIsNone(self.eng.team._quota_prior(self.thread(), "final-review"))
        self.assertEqual(len(self.eng.team._attempts(self.thread(), "final-review")), 2)

    def test_unavailable_local_final_reviewer_needs_you_without_spending_a_new_round(self):
        self.merged_one()
        raw = json.loads((self.root / "fleet.json").read_text())
        next(a for a in raw["agents"] if a["id"] == "frontier")["engine"]["fallback_model"] = "fallback-model"
        (self.root / "fleet.json").write_text(json.dumps(raw))
        fleet_settings._cache.pop(self.root / "fleet.json", None)
        self.lead_says({"final_review": True})
        first = self.live("final-review")
        self.store.add_events(self.job, [{"id": "final-quota-failure", "type": "error",
                                          "error": "You've hit your usage limit"}], role="final-review")
        self.cap.decide.side_effect = lambda c: (("local", "usage full") if c.id == "frontier"
                                                 else (c.provider or "local", ""))
        self.finish("final-review", status="ERROR")
        self.tick()
        with patch("fleet.recovery.import_candidate", side_effect=RuntimeError("local model unavailable")):
            self.tick()
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("local fallback final review could not start", self.thread()["reason"])
        self.assertEqual(self.thread()["final_rounds"], 1)
        self.assertEqual(self.store.attempt(first["id"])["status"], "quota-switch")

    def test_gaps_go_to_the_lead_and_the_round_limit_needs_you(self):
        self.merged_one()
        for _ in range(2):
            self.lead_says({"final_review": True})
            self.finish("final-review", files={".fleet-final-review.json": {"verdict": "gaps", "gaps": ["no lobby"]}})
            self.tick()
            self.assertTrue(self.woke("final-review-done"))
            self.tick()
        self.assertEqual([r["notes"] for r in self.store.reviews(self.job) if r["kind"] == "final"],
                         [["no lobby"], ["no lobby"]])
        self.lead_says({"final_review": True})
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("the final review ran 2 times", self.thread()["reason"])

    def assert_final_review_failed(self, files=None, status="FINISHED", why=""):
        self.merged_one()
        self.lead_says({"final_review": True})
        self.finish("final-review", files=files, status=status)
        self.tick()
        self.assertIsNone(self.live("final-review"))
        self.assertTrue(self.woke(f"final-review-failed: {why}"), self.store.checkpoints(self.job))
        self.assertFalse(self.woke("final-review-done"))
        self.assertEqual([r for r in self.store.reviews(self.job) if r["kind"] == "final"], [])

    def test_a_final_reviewer_that_ends_unfinished_wakes_the_lead_without_a_review(self):
        self.assert_final_review_failed(status="ERROR", why="the final reviewer ended ERROR")

    def test_a_final_reviewer_without_a_verdict_wakes_the_lead_without_a_review(self):
        self.assert_final_review_failed(why="the reviewer wrote no .fleet-final-review.json")

    def test_a_final_reviewer_with_an_invalid_verdict_wakes_the_lead_without_a_review(self):
        self.assert_final_review_failed(files={".fleet-final-review.json": {"verdict": "maybe"}},
                                        why=".fleet-final-review.json needs a verdict of approve or gaps")

    def test_done_after_a_refused_final_review_leaves_the_job_needing_you(self):
        self.merged_one()
        self.lead_says({"final_review": True})
        self.finish("final-review", files={".fleet-final-review.json": {"verdict": "approve"}})
        self.tick()
        self.tick()
        self.store.set_state(self.job, self.thread()["state"], "", final_rounds=self.cfg.limit("final_rounds"))
        self.lead_says({"final_review": True}, {"done": "Co-op is in."})
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("final review", self.thread()["reason"])

    def test_a_finished_job_stops_its_workers_and_closes_open_pull_requests(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2")]})
        self.finish("builder", "p2")
        self.tick()
        self.review("p2", "approve")
        self.git.pull.return_value = {"state": "open", "merged": False}
        live = self.live("builder", "p1")
        attempt = self.finish("lead") if self.live("lead") else self.store.attempts(self.job)[0]
        # Even a direct _apply call cannot finish without a current approval.
        self.eng.team._apply(self.thread(), TEAM, self.cfg.settings(), attempt, [{"done": "all in"}])
        self.assertNotEqual(self.thread()["state"], "merged")
        self.assertIsNone(self.store.attempt(live["id"])["finished_at"])
        # The cleanup path itself still stops workers and closes open PRs.
        self.eng.team._wind_down(self.thread(), "the team job is done")
        self.assertIsNotNone(self.store.attempt(live["id"])["finished_at"])
        self.assertEqual(self.store.live_attempts(self.job), [])
        self.git.close_pull.assert_called_once()
        self.assertEqual(self.git.close_pull.call_args.args[:2], ("o/r", 1))

    def test_a_failed_job_stops_its_workers_and_closes_open_pull_requests_once(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2")]})
        self.finish("builder", "p2")
        self.tick()
        self.review("p2", "approve")
        self.git.pull.return_value = {"state": "open", "merged": False}
        live = self.live("builder", "p1")
        self.store.set_state(self.job, "failed", "gave up")
        self.eng.team.tick()
        self.assertIsNotNone(self.store.attempt(live["id"])["finished_at"])
        self.assertEqual(self.store.live_attempts(self.job), [])
        self.assertEqual(self.eng.running_count(), 0)
        self.git.close_pull.assert_called_once()
        self.assertEqual(self.git.close_pull.call_args.args[:2], ("o/r", 1))
        self.assertEqual({p["state"] for p in self.store.pieces(self.job)}, {"cancelled"})
        calls = self.git.pull.call_count
        self.eng.team.tick()
        self.assertEqual((self.git.pull.call_count, self.git.close_pull.call_count), (calls, 1))
        self.assertEqual(self.thread()["state"], "failed")

    def test_a_worker_that_fails_to_stop_still_lets_the_wind_down_close_pull_requests(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2")]})
        self.finish("builder", "p2")
        self.tick()
        self.review("p2", "approve")
        self.git.pull.return_value = {"state": "open", "merged": False}
        live = self.live("builder", "p1")
        self.store.set_state(self.job, "failed", "gave up")
        stop, calls = self.eng._stop_attempt, []

        def first_fails(attempt):
            calls.append(attempt["id"])
            if len(calls) == 1:
                raise RuntimeError("docker stop failed")
            stop(attempt)
        with patch.object(self.eng, "_stop_attempt", side_effect=first_fails), \
                contextlib.redirect_stderr(io.StringIO()):
            self.eng.team.tick()
            self.git.close_pull.assert_called_once()
            self.assertEqual({p["state"] for p in self.store.pieces(self.job)}, {"cancelled"})
            self.assertEqual([a["id"] for a in self.store.live_attempts(self.job)], calls[:1])
            self.eng.team.tick()  # the sweep retries the worker that did not stop
        self.assertEqual(self.store.live_attempts(self.job), [])
        self.assertIsNotNone(self.store.attempt(live["id"])["finished_at"])
        self.assertEqual(self.thread()["state"], "failed")

    def test_an_unavailable_final_reviewer_wakes_the_lead(self):
        self.merged_one()
        self.cap.decide.side_effect = lambda c: (None, "no capacity")
        self.lead_says({"final_review": True})
        self.assertIsNone(self.live("final-review"))
        self.assertTrue(self.woke("final-review-failed: the reviewer is unavailable (no capacity)"))

    def test_removed_builder_returns_unstarted_pieces_to_the_lead(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2", builder="codex", deps=["p1"])]})
        raw = json.loads((self.root / "fleet.json").read_text())
        next(a for a in raw["agents"] if a["id"] == "codex")["archived"] = True
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.tick()
        p2 = self.store.piece(self.job, "p2")
        self.assertIn("left the team", p2["note"])
        self.assertTrue(self.woke("builder-removed:codex:p2"))

    def test_a_builder_that_stops_taking_direct_tasks_returns_its_pieces_to_the_lead(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2", builder="codex", deps=["p1"])]})
        raw = json.loads((self.root / "fleet.json").read_text())
        next(a for a in raw["agents"] if a["id"] == "codex")["modes"] = ["tickets"]
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.tick()
        self.assertIn("left the team", self.store.piece(self.job, "p2")["note"])
        self.assertTrue(self.woke("builder-removed:codex:p2"))

    def test_a_removed_reviewer_needs_you_and_change_team_resumes(self):
        self.tick()
        raw = json.loads((self.root / "fleet.json").read_text())
        next(a for a in raw["agents"] if a["id"] == "claude")["archived"] = True
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.tick()
        self.assertEqual(self.thread()["state"], "needs-you")
        self.store.set_team(self.job, {**TEAM, "piece_reviewer": "local"}, ["o/r", "o/kit"])
        self.store.add_checkpoint(self.job, "team-changed")
        self.eng.team.tick()
        self.assertEqual(self.thread()["state"], "leading")

    def test_retry_resumes_a_job_that_needs_you(self):
        self.store.set_state(self.job, "needs-you", "limit", lead_runs=25)
        self.eng.retry(self.job)
        self.eng.team.tick()
        job = self.thread()
        self.assertEqual((job["state"], job["lead_runs"]), ("leading", 1))


if __name__ == "__main__":
    unittest.main()
