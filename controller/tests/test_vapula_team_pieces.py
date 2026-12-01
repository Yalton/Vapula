import dataclasses
import json
import os
import sqlite3
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from vapula import capacity, engine
from fleet import launch, opencode_worker
from vapula.store import now
from team_fixture import SETTINGS, TeamCase, _prepared, piece

ORIGINAL_WORKER_STATUS = engine.Engine.worker_status


class Planned(TeamCase):
    def plan(self, *new):
        self.tick()
        self.lead_says({"add_pieces": list(new)})

    def next_builder(self, pid, after):
        for _ in range(4):
            attempt = self.live("builder", pid)
            if attempt is not None and attempt["id"] != after["id"]:
                return attempt
            self.tick()
        self.fail(f"no new builder for {pid}")


class BuildTests(Planned):
    def test_local_builder_waits_without_attempt_or_failure_then_starts(self):
        busy = [True]
        self.cap.local_wait.side_effect = lambda model, endpoint: (
            capacity.LOCAL_SLOT_WAIT if busy[0] else None)
        self.plan(piece("p1"))
        self.assertIsNone(self.live("builder", "p1"))
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "pending")
        self.assertEqual(self.store.piece(self.job, "p1")["note"],
                         f"waiting: {capacity.LOCAL_SLOT_WAIT}")
        self.assertEqual(self.thread()["reason"], f"waiting for builders: {capacity.LOCAL_SLOT_WAIT}")
        self.assertEqual(len(self.eng.team._attempts(self.thread(), "builder", "p1")), 0)
        busy[0] = False
        self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "building")
        self.assertIsNotNone(self.live("builder", "p1"))

    def test_usage_gate_wait_is_visible_on_job_and_clears_when_builder_starts(self):
        self.tick()
        with patch.object(self.cap, "decide", return_value=(None, "claude weekly usage 85% (gate 70%)")):
            self.lead_says({"add_pieces": [piece(f"p{i}") for i in range(4)]})
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "pending")
        self.assertIn("gate 70%", self.store.piece(self.job, "p3")["note"])
        self.assertEqual(self.thread()["state"], "running")
        self.assertEqual(self.thread()["reason"],
                         "waiting for builders: claude weekly usage 85% (gate 70%)")
        self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "building")
        self.assertEqual(self.thread()["reason"], "")

    def test_a_ready_piece_without_a_note_does_not_clear_the_gate_wait(self):
        self.tick()
        with patch.object(self.cap, "decide", return_value=(None, "claude weekly usage ~85% (gate 70%)")):
            self.lead_says({"add_pieces": [piece("p0"), piece("p1")]})
            self.store.update_piece(self.job, "p1", note="")  # not tried yet, say a fresh piece
            self.eng.team._settle(self.thread())
        self.assertEqual(self.thread()["reason"], "waiting for builders: claude weekly usage ~85% (gate 70%)")

    def test_a_lead_without_an_engine_waits_for_you(self):
        with patch.object(self.eng.team, "_engine", return_value=None):
            self.tick()
        self.assertIsNone(self.live("lead"))
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("the lead cannot start", self.thread()["reason"])
        self.assertIn("no worker runs on a model without an agent", self.thread()["reason"])

    def test_builder_without_configured_engine_parks_job_before_launch(self):
        self.plan(piece("p1"))
        first = self.live("builder", "p1")
        self.store.update_attempt(first["id"], status="ERROR", finished_at=now())
        self.launch.reset_mock()
        with patch.object(self.eng.cfg, "engine_for", return_value=None):
            self.tick()
        self.assertIsNone(self.live("builder", "p1"))
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("agent local has no engine", self.thread()["reason"])
        self.launch.assert_not_called()

    def test_quota_handoff_without_local_engine_returns_reason_before_attempt(self):
        self.plan(piece("p1"))
        prior = {"id": 99, "provider": "claude", "model": "opus"}
        before = len(self.eng.team._attempts(self.thread(), "builder", "p1"))
        with patch.object(self.eng.team, "_quota_prior", return_value=prior), \
                patch.object(self.eng.cfg, "engine_for", side_effect=ValueError("no local fallback")):
            attempt, problem = self.eng.team._start(
                self.thread(), role="builder", piece_id="p1", agent="frontier", provider="claude",
                workdir=self.root / "ws/no-local", clone="https://g/o/r.git", source="integration",
                branch="team/test", prompt="build", settings=SETTINGS)
        self.assertIsNone(attempt)
        self.assertIn("agent frontier has no local engine", problem)
        self.assertEqual(len(self.eng.team._attempts(self.thread(), "builder", "p1")), before)

    def test_codex_builder_quota_handoff_parks_job_without_starting_local_worker(self):
        self.plan(piece("p1", builder="codex"))
        first = self.live("builder", "p1")
        self.store.update_attempt(first["id"], status="quota-resume", finished_at=now())
        self.launch.reset_mock()
        self.tick()
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("agent codex has no local engine", self.thread()["reason"])
        self.assertEqual(len(self.eng.team._attempts(self.thread(), "builder", "p1")), 1)
        self.launch.assert_not_called()

    def test_a_builder_works_on_its_own_branch_from_integration(self):
        self.plan(piece("p1"))
        attempt = self.live("builder", "p1")
        self.assertEqual(attempt["branch"], f"team/{self.job}-p1")
        p = self.store.piece(self.job, "p1")
        self.assertEqual((p["state"], p["branch"]), ("building", f"team/{self.job}-p1"))
        prompt = self.launch.call_args.args[1]
        self.assertIn("build p1", prompt)
        self.assertIn("p1 works", prompt)

    def test_the_builder_and_lead_prompts_name_the_checkouts_ci_commands(self):
        def prepare(workdir, *args, **kwargs):
            _prepared(workdir)
            ci = Path(workdir) / ".gitea/workflows/ci.yml"
            ci.parent.mkdir(parents=True, exist_ok=True)
            ci.write_text("steps:\n  - run: python -m pytest -q\n")
            return Path(workdir), f"sha-{Path(workdir).name}"

        with patch("fleet.recovery.prepare", side_effect=prepare):
            self.tick()
            self.assertIn("  python -m pytest -q", self.launch.call_args.args[1])  # the lead's
            self.lead_says({"add_pieces": [piece("p1")]})
        self.assertIn("The repository's CI runs these", self.launch.call_args.args[1])  # the builder's

    def test_declared_sibling_repo_is_prepared_for_builder_and_verifier(self):
        self.git.settings.side_effect = lambda repo: dict(SETTINGS, verify_repos=["o/kit"] if repo == "o/r" else [])
        self.plan(piece("p1"))
        build = self.live("builder", "p1")
        sibling = Path(build["workspace"]) / ".fleet-repos/o__kit"
        self.assertTrue(sibling.is_dir())
        self.assertIn(".fleet-repos/o__kit", self.launch.call_args.args[1])
        self.finish("builder", "p1")
        with patch.object(self.eng, "gate", wraps=self.eng.gate) as gate:
            self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "reviewing")
        self.assertEqual(gate.call_args.kwargs["verify_repos"],
                         [(".fleet-repos/o__kit", "https://g/o/kit.git", "integration")])

    def test_verification_repo_must_be_in_team_scope(self):
        self.git.settings.side_effect = lambda repo: dict(SETTINGS, verify_repos=["other/private"])
        self.plan(piece("p1"))
        self.assertIsNone(self.live("builder", "p1"))
        self.assertIn("outside this team job", self.thread()["reason"])

    def test_builder_rejects_reserved_symlink_before_sibling_clone_or_worker(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "sentinel").write_text("keep")
        primary = self.root / "ws/build"
        cloned = []

        def prepare(workdir, *_args, **_kwargs):
            cloned.append(Path(workdir))
            Path(workdir).mkdir(parents=True)
            (Path(workdir) / ".fleet-repos").symlink_to(outside, target_is_directory=True)
            return Path(workdir), "sha"

        with patch("fleet.recovery.prepare", side_effect=prepare):
            attempt, problem = self.eng.team._start(
                self.thread(), role="builder", piece_id="p1", agent="local", provider="local",
                workdir=primary, clone="https://g/o/r.git", source="integration", branch="team/test",
                prompt="build", settings=SETTINGS, extra_repos=[("o/kit", "integration")])
        self.assertIsNone(attempt)
        self.assertIn("already exists", problem)
        self.assertEqual(cloned, [primary])
        self.assertEqual((outside / "sentinel").read_text(), "keep")
        self.launch.assert_not_called()

    def failed_builder(self, pid, error="prompt timed out", status="ERROR"):
        """End *pid*'s live builder as OpenCode does when a turn fails, with *error* on its terminal event."""
        attempt = self.live("builder", pid)
        self.store.add_events(self.job, [{"id": f"end-{attempt['id']}", "type": "execution_complete",
                                          "timestamp": now(), "success": False, "cancelled": False,
                                          "error": error}], piece_id=pid, role="builder")
        self.finish("builder", pid, status=status)
        return attempt

    def test_a_failed_builder_records_the_runtime_error_as_its_detail(self):
        self.plan(piece("p1"))
        first = self.failed_builder("p1")
        self.tick()
        why = "the builder ended ERROR: prompt timed out"
        self.assertEqual(self.store.attempt(first["id"])["detail"], why)
        self.assertIn("prompt timed out", self.launch.call_args.args[1])  # the retry is told why

    def test_a_builder_retry_starts_from_the_files_the_stopped_attempt_left(self):
        self.plan(piece("p1"))
        first = self.failed_builder("p1")
        imported = []

        def import_candidate(worker_workdir, workdir, clean_url, branch, *, token, starting_sha):
            imported.append((worker_workdir, clean_url, starting_sha))
            _prepared(workdir)
            return MagicMock()

        with patch("fleet.recovery.import_candidate", side_effect=import_candidate):
            self.tick()
            retry = self.next_builder("p1", first)
        self.assertEqual(imported, [(first["workspace"], "https://g/o/r.git", first["starting_sha"])])
        self.assertEqual(retry["starting_sha"], first["starting_sha"])
        self.assertIn("An earlier attempt at this piece stopped before it finished", self.launch.call_args.args[1])

    def test_a_builder_retry_starts_clean_when_the_earlier_files_cannot_be_taken(self):
        self.plan(piece("p1"))
        first = self.failed_builder("p1")
        with patch("fleet.recovery.import_candidate", side_effect=RuntimeError("candidate symlink points outside")), \
                patch("sys.stderr"):
            self.tick()
            retry = self.next_builder("p1", first)
        self.assertEqual(retry["starting_sha"], f"sha-{self.job}-p1-build2")
        self.assertNotIn("An earlier attempt", self.launch.call_args.args[1])

    def test_a_retry_after_a_finished_build_does_not_carry_its_files(self):
        self.plan(piece("p1"))
        first = self.live("builder", "p1")
        self.store.update_attempt(first["id"], status="FINISHED", finished_at=now())
        self.store.update_piece(self.job, "p1", state="pending", failures=1)
        with patch("fleet.recovery.import_candidate") as import_candidate:
            self.tick()
            self.next_builder("p1", first)
        import_candidate.assert_not_called()

    def test_a_verified_build_is_committed_and_reviewed_read_only(self):
        self.plan(piece("p1"))
        self.finish("builder", "p1")
        with patch("vapula.team_engine.recovery.changed_files", return_value=["M app.py"]) as changed:
            self.tick()
        p = self.store.piece(self.job, "p1")
        self.assertEqual(p["state"], "reviewing")
        self.assertTrue(p["commit_sha"].startswith("commit-"))
        kwargs = self.launch.call_args.kwargs
        self.assertEqual((kwargs["read_only"], kwargs["writable"]), (True, (".fleet-review.json",)))
        self.assertEqual(self.live("piece-review", "p1")["provider"], "claude")
        # The reviewer cannot run git, so the prompt names the piece's files, read from the trusted checkout.
        changed.assert_called_once_with(p["checkout"], p["starting_sha"], p["commit_sha"])
        self.assertIn("\n- M app.py\n", self.launch.call_args.args[1])

    def test_finished_builder_survives_transient_repo_settings_failure(self):
        self.plan(piece("p1"))
        first = self.finish("builder", "p1")
        with patch.object(self.eng.team, "_repo_settings", side_effect=RuntimeError("Gitea 403")):
            self.tick()
        self.assertEqual(self.store.attempt(first["id"])["status"], "FINISHED")
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "building")
        self.assertEqual(len(self.eng.team._attempts(self.thread(), "builder", "p1")), 1)
        self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "reviewing")
        self.assertEqual(len(self.eng.team._attempts(self.thread(), "builder", "p1")), 1)

    def test_finished_rebuild_retries_gate_when_review_has_same_timestamp(self):
        self.plan(piece("p1"))
        self.finish("builder", "p1")
        self.tick()
        self.review("p1", "changes", ["fix this"])
        rebuild = self.live("builder", "p1")
        self.assertIsNotNone(rebuild)
        self.finish("builder", "p1")
        with patch.object(self.eng.team, "_repo_settings", side_effect=RuntimeError("Gitea 403")):
            self.tick()
        review_time = self.store.reviews(self.job)[-1]["created_at"]
        self.store.update_attempt(rebuild["id"], finished_at=review_time)
        self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "reviewing")
        self.assertEqual(len(self.eng.team._attempts(self.thread(), "builder", "p1")), 2)

    def test_a_build_waits_for_its_background_verify_without_relaunching(self):
        self.plan(piece("p1"))
        attempt = self.live("builder", "p1")
        self.gated[attempt["id"]] = engine.Gate(None, None, engine.VERIFYING, False, True)
        self.finish("builder", "p1")
        for _ in range(2):
            self.tick()
            p = self.store.piece(self.job, "p1")
            self.assertEqual((p["state"], p["note"], p["commit_sha"]), ("building", engine.VERIFYING, ""))
        self.assertEqual(len(self.eng.team._attempts(self.thread(), "builder", "p1")), 1)
        del self.gated[attempt["id"]]  # the verify passed
        self.tick()
        p = self.store.piece(self.job, "p1")
        self.assertEqual((p["state"], p["note"]), ("reviewing", ""))
        self.assertTrue(p["commit_sha"].startswith("commit-"))

    def test_a_failed_build_retries_once_then_sticks_and_wakes_the_lead(self):
        self.plan(piece("p1"))
        for _ in range(2):
            attempt = self.live("builder", "p1")
            self.gated[attempt["id"]] = engine.Gate(None, None, "verification failed: boom", False)
            self.finish("builder", "p1")
            self.tick()
        p = self.store.piece(self.job, "p1")
        self.assertEqual(p["state"], "stuck")
        self.assertTrue(self.woke("piece-stuck:p1"))

    def test_a_rebuild_that_waits_for_a_worker_keeps_the_failure_reason(self):
        self.plan(piece("p1"))
        attempt = self.live("builder", "p1")
        self.gated[attempt["id"]] = engine.Gate(None, None, "verification failed: boom", False)
        self.finish("builder", "p1")
        others = []
        for i in range(self.workers):
            others.append(self.store.create_direct("local", "o/r", f"other task {i}"))
            self.store.set_state(others[-1], "running", "")
        self.tick()
        p = self.store.piece(self.job, "p1")
        self.assertEqual(p["state"], "pending")
        self.assertEqual(p["note"], f"waiting: local has {self.workers} jobs running (limit {self.workers})")
        for other in others:
            self.store.set_state(other, "merged", "")
        self.tick()
        self.assertNotEqual(self.live("builder", "p1")["id"], attempt["id"])
        self.assertIn("verification failed: boom", self.launch.call_args.args[1])

    def test_builder_timeout_stops_worker_and_retries(self):
        self.plan(piece("p1"))
        first = self.live("builder", "p1")
        started = datetime.fromisoformat(first["created_at"]).timestamp()
        # Builders have no wall-clock limit unless config.json sets one (vap-53ck).
        self.cfg._cfg = dataclasses.replace(self.cfg._cfg, team_limits=(("builder_timeout_seconds", 3600),))
        self.eng.clock = lambda: started + 3601
        self.tick()
        self.assertEqual(self.store.attempt(first["id"])["status"], "TIMED_OUT")
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "building")
        self.assertNotEqual(self.live("builder", "p1")["id"], first["id"])

    def test_a_builder_has_no_wall_clock_limit_by_default(self):
        self.plan(piece("p1"))
        first = self.live("builder", "p1")
        started = datetime.fromisoformat(first["created_at"]).timestamp()
        self.eng.clock = lambda: started + 7 * 24 * 3600
        self.tick()
        self.assertEqual(self.store.attempt(first["id"])["status"], "")
        self.assertEqual(self.live("builder", "p1")["id"], first["id"])

    def test_pieces_wait_for_builder_capacity(self):
        self.store.create_direct("local", "o/r", "something else")  # not running: no slot used
        raw = json.loads((self.root / "fleet.json").read_text())
        raw["agents"][0]["max_concurrent"] = 2
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2"), piece("p3")]})
        states = [p["state"] for p in self.store.pieces(self.job)]
        self.assertEqual(states.count("building"), 2)
        waiting = next(p for p in self.store.pieces(self.job) if p["state"] == "pending")
        self.assertEqual(waiting["note"], "waiting: local has 2 jobs running (limit 2)")


    def test_worker_capacity_skips_a_busy_builder_and_starts_the_next(self):
        path = self.root / "fleet.json"
        raw = json.loads(path.read_text())
        raw["agents"][0]["max_concurrent"] = 1
        path.write_text(json.dumps(raw))
        occupied = self.store.create_direct("local", "o/r", "local direct job")
        self.store.set_state(occupied, "running")
        self.plan(piece("p1"), piece("p2", builder="codex"))

        self.assertEqual(self.store.piece(self.job, "p1")["note"], "waiting: local has 1 job running (limit 1)")
        self.assertEqual(self.live("builder", "p2")["agent"], "codex")
        self.assertIsNone(self.live("builder", "p1"))
        self.store.set_state(occupied, "merged")
        self.tick()
        self.assertEqual(self.live("builder", "p1")["agent"], "local")


class TeamMessageTests(Planned):
    """Messages waiting for a worker's address go into its prompt (spec: Delivery, case 1)."""

    def waiting_piece(self, pid="p2"):
        """Plan *pid* while no local builder is free, so it has not started."""
        self.tick()
        decide = self.cap.decide.side_effect
        self.cap.decide.side_effect = lambda c: (None, "busy") if c.tier == "local" else decide(c)
        self.lead_says({"add_pieces": [piece(pid)]})
        self.assertIsNone(self.live("builder", pid))
        return decide

    def row(self, message_id):
        return next(m for m in self.store.agent_messages(self.job) if m["id"] == message_id)

    def worked(self, attempt):
        """Give *attempt* an event of its worker's own: it had a turn."""
        self.store.add_events(self.job, [{"id": f"work-{attempt['id']}", "type": "token", "timestamp": now(),
                                          "content": "working on it"}],
                              piece_id=attempt["piece_id"], role=attempt["role"])

    def test_a_builder_that_dies_without_a_turn_hands_its_messages_on_as_unread(self):
        decide = self.waiting_piece()
        sent = self.store.add_agent_message(self.job, 0, "builder", "p2", "You can proceed")["id"]
        self.cap.decide.side_effect = decide
        self.tick()
        dead = self.live("builder", "p2")
        self.assertEqual(self.row(sent)["delivered_attempt"], dead["id"])
        # It started, then ended with nothing but an error: it never read its prompt.
        self.store.add_events(self.job, [{"id": f"err-{dead['id']}", "type": "error", "timestamp": now(),
                                          "text": "container exited"}], piece_id="p2", role="builder")
        self.finish("builder", "p2", status="ERROR")
        self.tick()
        retry = self.next_builder("p2", dead)
        prompt = self.launch.call_args.args[1]
        self.assertIn(f'- from the owner (message {sent}): "You can proceed"', prompt)
        self.assertNotIn("earlier, already seen", prompt)
        self.assertEqual((self.row(sent)["delivered_attempt"], self.row(sent)["delivered_by"]),
                         (retry["id"], "prompt"))

    def test_a_claude_code_builder_failing_at_start_hands_its_messages_on(self):
        # What fleet.claude_worker maps an is_error result to: an error, then a step_finish. A controller
        # notice (a "noted" tool_call) is not the worker's either.
        decide = self.waiting_piece()
        sent = self.store.add_agent_message(self.job, 0, "builder", "p2", "You can proceed")["id"]
        self.cap.decide.side_effect = decide
        self.tick()
        dead = self.live("builder", "p2")
        self.store.add_events(self.job, [
            {"id": f"note-{dead['id']}", "type": "tool_call", "tool": "fleet: note", "status": "noted",
             "timestamp": now()},
            {"id": f"err-{dead['id']}", "type": "error", "error": "budget exhausted", "timestamp": now()},
            {"id": f"fin-{dead['id']}", "type": "step_finish", "stepId": "result", "tokens": {}, "cost": 0,
             "timestamp": now()},
            {"id": f"start-{dead['id']}", "type": "step_start", "stepId": "s", "timestamp": now()},
        ], piece_id="p2", role="builder")
        self.assertFalse(self.eng.team._had_turn(self.store.attempt(dead["id"])))
        self.finish("builder", "p2", status="ERROR")
        self.tick()
        retry = self.next_builder("p2", dead)
        self.assertIn(f'- from the owner (message {sent}): "You can proceed"', self.launch.call_args.args[1])
        self.assertEqual(self.row(sent)["delivered_attempt"], retry["id"])

    def test_only_an_attempts_own_events_count_as_its_turn(self):
        decide = self.waiting_piece()
        self.cap.decide.side_effect = decide
        self.tick()
        first = self.live("builder", "p2")
        self.finish("builder", "p2", status="ERROR")
        self.tick()
        second = self.next_builder("p2", first)
        self.store.add_events(self.job, [{"id": "tok", "type": "token", "content": "hi", "timestamp": now()}],
                              piece_id="p2", role="builder")  # after the second started: the second's
        self.assertFalse(self.eng.team._had_turn(self.store.attempt(first["id"])))
        self.assertTrue(self.eng.team._had_turn(self.store.attempt(second["id"])))

    def test_a_builder_that_had_a_turn_keeps_its_messages(self):
        decide = self.waiting_piece()
        sent = self.store.add_agent_message(self.job, 0, "builder", "p2", "You can proceed")["id"]
        self.cap.decide.side_effect = decide
        self.tick()
        ran = self.live("builder", "p2")
        self.worked(ran)
        self.finish("builder", "p2", status="ERROR")
        self.tick()
        self.next_builder("p2", ran)
        self.assertIn(f"earlier, already seen by a previous attempt: from the owner (message {sent})",
                      self.launch.call_args.args[1])
        self.assertEqual(self.row(sent)["delivered_attempt"], ran["id"])

    def test_a_failure_to_mark_delivery_still_records_the_started_worker(self):
        decide = self.waiting_piece()
        sent = self.store.add_agent_message(self.job, 0, "builder", "p2", "You can proceed")["id"]
        self.cap.decide.side_effect = decide
        with patch.object(self.store, "mark_agent_delivered",
                          side_effect=sqlite3.OperationalError("database is locked")):
            self.tick()
        attempt = self.live("builder", "p2")
        self.assertIsNotNone(attempt)
        self.assertEqual((attempt["stage"], attempt["endpoint"]), ("launched", "http://e"))  # record_worker ran
        self.assertEqual(self.store.piece(self.job, "p2")["state"], "building")
        self.assertIsNone(self.row(sent)["delivered_attempt"])
        self.tick()
        self.assertEqual(len(self.eng.team._attempts(self.thread(), "builder", "p2")), 1)  # no second builder

    def test_an_owner_message_to_a_builder_not_started_is_in_its_first_prompt_and_delivered(self):
        decide = self.waiting_piece()
        sent = self.store.add_agent_message(self.job, 0, "builder", "p2", "You can proceed")["id"]
        self.cap.decide.side_effect = decide
        self.tick()
        attempt = self.live("builder", "p2")
        prompt = self.launch.call_args.args[1]
        self.assertIn("Messages from your team", prompt)
        self.assertIn(f'from the owner (message {sent}): "You can proceed"', prompt)
        self.assertIn("The owner's messages may change your direction", prompt)
        row = self.row(sent)
        self.assertEqual((row["delivered_attempt"], row["delivered_by"]), (attempt["id"], "prompt"))

    def test_a_launch_failure_leaves_the_message_unread_for_the_next_attempt(self):
        decide = self.waiting_piece()
        sent = self.store.add_agent_message(self.job, 0, "builder", "p2", "You can proceed")["id"]
        self.cap.decide.side_effect = decide
        started = self.launch.side_effect
        self.launch.side_effect = RuntimeError("docker run failed")
        self.tick()
        self.assertIsNone(self.live("builder", "p2"))
        self.assertIsNone(self.row(sent)["delivered_attempt"])
        self.launch.side_effect = started
        for _ in range(3):
            if self.live("builder", "p2"):
                break
            self.tick()
        attempt = self.live("builder", "p2")
        self.assertIsNotNone(attempt)
        self.assertIn('"You can proceed"', self.launch.call_args.args[1])
        self.assertEqual(self.row(sent)["delivered_attempt"], attempt["id"])

    def test_a_rebuild_sees_the_earlier_attempts_messages_marked_earlier(self):
        decide = self.waiting_piece("p1")
        first = self.store.add_agent_message(self.job, 0, "builder", "p1", "use the lobby API")["id"]
        self.cap.decide.side_effect = decide
        self.tick()
        self.worked(self.live("builder", "p1"))
        built = self.finish("builder", "p1")
        self.tick()
        later = self.store.add_agent_message(self.job, 0, "builder", "p1", "and keep it small")["id"]
        self.review("p1", "changes", ["add a test"])
        rebuild = self.live("builder", "p1")
        self.assertNotEqual(rebuild["id"], built["id"])
        prompt = self.launch.call_args.args[1]
        self.assertIn(f'earlier, already seen by a previous attempt: from the owner (message {first}): '
                      '"use the lobby API"', prompt)
        self.assertIn(f'- from the owner (message {later}): "and keep it small"', prompt)
        self.assertEqual(self.row(first)["delivered_attempt"], built["id"])  # not taken again
        self.assertEqual(self.row(later)["delivered_attempt"], rebuild["id"])

    def test_team_tools_are_described_only_when_the_team_endpoint_is_configured(self):
        with patch.dict(os.environ, {"FLEET_TEAM_MCP_URL": ""}):
            self.plan(piece("p1"))
            self.assertNotIn("send_to_agent", self.launch.call_args.args[1])
            self.finish("builder", "p1")
            self.tick()
        self.assertNotIn("send_to_agent", self.launch.call_args.args[1])  # the reviewer's
        with patch.dict(os.environ, {"FLEET_TEAM_MCP_URL": "http://172.17.0.1:8801/team-mcp"}):
            self.review("p1", "changes", ["add a test"])
        self.assertIsNotNone(self.live("builder", "p1"))
        prompt = self.launch.call_args.args[1]
        for needle in ("send_to_agent", "read_inbox", "list_team", "never a\nreviewer", "whenever you are blocked"):
            self.assertIn(needle, prompt)

    def test_a_message_for_the_piece_reviewer_is_in_its_prompt(self):
        self.plan(piece("p1"))
        sent = self.store.add_agent_message(self.job, 0, "piece-review", "p1", "check the lobby")["id"]
        self.finish("builder", "p1")
        with patch.dict(os.environ, {"FLEET_TEAM_MCP_URL": "http://172.17.0.1:8801/team-mcp"}):
            self.tick()
        review = self.live("piece-review", "p1")
        prompt = self.launch.call_args.args[1]
        self.assertIn(f'from the owner (message {sent}): "check the lobby"', prompt)
        self.assertIn("You may message only the lead", prompt)
        self.assertIn("cannot run commands", prompt)
        self.assertIn(".fleet-review.json", prompt)
        self.assertEqual((self.row(sent)["delivered_attempt"], self.row(sent)["delivered_by"]),
                         (review["id"], "prompt"))

    def test_the_piece_reviewer_sees_messages_its_builder_finished_without_reading(self):
        self.plan(piece("p1"))
        builder = self.live("builder", "p1")
        # Sent while the builder ran; it finished before reading it (no push, no read_inbox).
        sent = self.store.add_agent_message(self.job, 0, "builder", "p1", "keep the old API", urgent=True)["id"]
        self.finish("builder", "p1")
        self.tick()
        review = self.live("piece-review", "p1")
        self.assertNotEqual(review["id"], builder["id"])
        prompt = self.launch.call_args.args[1]
        self.assertIn("Messages sent to the builder but not answered", prompt)
        self.assertIn(f'- from the owner (message {sent}, urgent): "keep the old API"', prompt)
        # Shown, not delivered: a rebuild of the piece still gets it in its own prompt.
        self.assertEqual(self.row(sent)["delivered_attempt"], None)
        self.review("p1", "changes", ["keep the old API"])
        rebuild = self.live("builder", "p1")
        self.assertIn(f'- from the owner (message {sent}, urgent): "keep the old API"', self.launch.call_args.args[1])
        self.assertEqual(self.row(sent)["delivered_attempt"], rebuild["id"])

    def test_a_piece_reviewer_prompt_without_unread_builder_messages_has_no_such_section(self):
        self.plan(piece("p1"))
        self.finish("builder", "p1")
        self.tick()
        self.assertNotIn("sent to the builder but not answered", self.launch.call_args.args[1])


class ReviewTests(Planned):
    def built(self, pid="p1"):
        self.plan(piece(pid))
        self.finish("builder", pid)
        self.tick()

    def test_reviewer_final_chat_json_is_accepted_without_file(self):
        self.built()
        attempt = self.finish("piece-review", "p1")
        self.store.add_events(self.job, [{"id": "review-chat-json", "type": "token",
                                          "content": '{"verdict":"approve"}', "timestamp": now()}],
                              piece_id="p1", role="piece-review")
        self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "awaiting-ci")
        self.assertEqual(self.store.reviews(self.job)[-1]["verdict"], "approve")

    def test_completed_reviewer_waits_for_cleanup_without_losing_approval(self):
        self.built()
        first = self.finish("piece-review", "p1", {".fleet-review.json": {"verdict": "approve", "notes": []}})
        with patch("fleet.launch.stop_and_revoke", side_effect=[launch.StopFailed("docker timed out"), None]), \
                patch.object(engine.Engine, "worker_status", ORIGINAL_WORKER_STATUS), \
                patch.object(engine.Engine, "_worker_outcome", lambda eng, worker: self.status.get(first["id"])):
            self.tick()
            self.assertEqual(self.store.attempt(first["id"])["status"], "FINISHED")
            self.assertIsNone(self.store.attempt(first["id"])["finished_at"])
            self.status[first["id"]] = "ERROR"  # Docker can no longer report the finished worker.
            self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "awaiting-ci")
        self.assertEqual(len([r for r in self.store.reviews(self.job) if r["kind"] == "piece"]), 1)
        self.assertEqual(len(self.eng.team._attempts(self.thread(), "piece-review", "p1")), 1)

    def test_reviewer_defers_when_other_jobs_fill_its_worker_capacity(self):
        self.plan(piece("p1"))
        for i in range(self.workers):
            other = self.store.create_direct("claude", "o/r", f"other task {i}")
            self.store.set_state(other, "running", "")
        self.finish("builder", "p1")
        self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "reviewing")
        self.assertIsNone(self.live("piece-review", "p1"))
        self.assertEqual(self.store.piece(self.job, "p1")["note"],
                         f"waiting: claude has {self.workers} jobs running (limit {self.workers})")
        self.store.set_state(other, "merged", "")
        self.tick()
        self.assertIsNotNone(self.live("piece-review", "p1"))

    def test_reviewer_respects_a_reduced_job_parallel_limit(self):
        self.plan(piece("p1"), piece("p2"))
        team = self.store.team(self.thread())
        self.store.set_team(self.job, {**team, "max_parallel": 1}, ["o/r", "o/kit"])
        self.finish("builder", "p1")
        self.tick()
        self.assertIsNone(self.live("piece-review", "p1"))
        self.assertIsNotNone(self.live("builder", "p2"))
        self.finish("builder", "p2")
        self.tick()
        self.assertIsNone(self.live("piece-review", "p1"))
        self.assertIsNotNone(self.live("piece-review", "p2"))
        self.review("p2", "approve")
        self.tick()
        self.assertIsNotNone(self.live("piece-review", "p1"))

    def test_reviewer_notes_a_model_shared_with_any_builder_in_quota_lineage(self):
        self.built()
        first_builder = self.eng.team._attempts(self.thread(), "builder", "p1")[0]
        self.store.update_attempt(first_builder["id"], model="opus")
        second_builder = self.store.new_attempt(self.job, first_builder["branch"], first_builder["workspace"],
                                                "local", role="builder", piece_id="p1",
                                                model="test-small-model",
                                                continuation_of=first_builder["id"])
        self.store.update_attempt(second_builder, status="FINISHED", finished_at=now())
        previous_review = self.live("piece-review", "p1")
        self.store.update_attempt(previous_review["id"], status="interrupted", finished_at=now())
        self.eng.team._start_review(self.thread(), self.store.piece(self.job, "p1"),
                                    self.store.team(self.thread()), self.cfg.settings())
        reviewer = self.live("piece-review", "p1")
        # vap-28n9: the chosen reviewer (Claude on opus) reviews; opus built part of the piece, so it is noted.
        self.assertEqual((reviewer["agent"], reviewer["provider"], reviewer["model"]), ("claude", "claude", "opus"))
        self.assertIn(reviewer["model"], self.eng.team._builder_models(self.thread(), "p1"))
        self.assertIn("the builder's own model", self.store.attempt(reviewer["id"])["detail"])

    def test_approval_opens_a_pull_request_into_integration(self):
        self.built()
        self.review("p1", "approve")
        p = self.store.piece(self.job, "p1")
        self.assertEqual((p["state"], p["pr_number"]), ("awaiting-ci", 1))
        kwargs = self.git.open_pull.call_args.kwargs
        self.assertEqual((kwargs["head"], kwargs["base"]), (f"team/{self.job}-p1", "integration"))
        self.assertTrue(kwargs["body"].startswith("**Risk: high**"))
        self.git.set_risk_label.assert_called_with("o/r", 1, "high")
        noted = self.store.fleet_pull("o/r", 1)  # vap-ec0r.6
        self.assertEqual((noted["source"], noted["work_ref"], noted["risk"], noted["fleet_sha"]),
                         ("vapula-team", f"{self.job} p1", "high", p["commit_sha"]))
        builder = self.eng.team._attempts(self.thread(), "builder", "p1")[-1]
        self.assertEqual((noted["model"], noted["agent"]), (builder["model"], builder["agent"]))

    def test_a_track_record_failure_never_stops_publishing(self):
        self.built()
        with patch.object(self.store, "note_fleet_pull", side_effect=sqlite3.OperationalError("locked")), \
                patch("builtins.print") as printed:
            self.review("p1", "approve")
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "awaiting-ci")
        self.assertTrue(any("track record" in str(c.args[0]) for c in printed.call_args_list))

    def test_changes_go_back_to_a_builder_with_the_notes_then_stick_after_two_rounds(self):
        self.built()
        self.review("p1", "changes", ["add a test"])
        p = self.store.piece(self.job, "p1")
        self.assertEqual((p["state"], p["review_rounds"]), ("building", 1))
        self.assertIn("add a test", self.launch.call_args.args[1])
        self.finish("builder", "p1")
        self.tick()
        self.review("p1", "changes", ["still no test"])
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "stuck")

    def done_already(self, pid="p1"):
        attempt = self.live("builder", pid)
        unchanged = MagicMock(changed=False, workspace=Path(attempt["workspace"]))
        self.gated[attempt["id"]] = engine.Gate(unchanged, None, engine.NO_CHANGE, True)
        self.finish("builder", pid, {".fleet-bead.json": {"done_already": True, "why": "it is already there"}})
        self.tick()

    def test_done_already_on_a_first_build_merges_the_piece(self):
        self.plan(piece("p1"))
        self.done_already()
        p = self.store.piece(self.job, "p1")
        self.assertEqual((p["state"], p["note"]), ("merged", "it is already there"))

    def test_done_already_after_changes_goes_back_to_review_on_the_same_commit(self):
        self.built()
        sha = self.store.piece(self.job, "p1")["commit_sha"]
        self.review("p1", "changes", ["add a test"])
        self.done_already()
        p = self.store.piece(self.job, "p1")
        self.assertEqual((p["state"], p["commit_sha"], p["review_rounds"]), ("reviewing", sha, 1))
        self.assertIn("it is already there", p["note"])
        self.assertIsNotNone(self.live("piece-review", "p1"))
        self.git.open_pull.assert_not_called()
        self.review("p1", "changes", ["still no test"])  # the round limit still applies
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "stuck")

    def test_two_failed_reviews_park_without_opening_a_pull_request(self):
        raw = json.loads((self.root / "fleet.json").read_text())
        raw["team"]["final_reviewer"] = "codex"
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.store.set_team(self.job, raw["team"], ["o/r", "o/kit"])
        self.built()
        for _ in range(2):
            self.finish("piece-review", "p1", status="ERROR")
            self.tick()
        p = self.store.piece(self.job, "p1")
        self.assertEqual((self.thread()["state"], p["state"]), ("needs-you", "reviewing"))
        self.assertIn("review failed twice", self.thread()["reason"])
        self.assertEqual([r for r in self.store.reviews(self.job) if r["kind"] == "piece"], [])
        self.git.open_pull.assert_not_called()

    def test_a_failed_reviewer_is_replaced_by_the_final_reviewer_in_the_same_tick(self):
        raw = json.loads((self.root / "fleet.json").read_text())
        raw["team"]["final_reviewer"] = "codex"
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.store.set_team(self.job, raw["team"], ["o/r", "o/kit"])
        self.built()
        first = self.finish("piece-review", "p1", status="ERROR")
        self.tick()
        second = self.live("piece-review", "p1")
        self.assertNotEqual(second["id"], first["id"])
        self.assertEqual((first["provider"], second["provider"]), ("claude", "codex"))
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "reviewing")

    def test_an_approval_after_a_failed_reviewer_clears_the_failure_count(self):
        raw = json.loads((self.root / "fleet.json").read_text())
        raw["team"]["final_reviewer"] = "codex"
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.store.set_team(self.job, raw["team"], ["o/r", "o/kit"])
        self.built()
        self.finish("piece-review", "p1", status="ERROR")
        self.tick()
        self.review("p1", "approve")
        p = self.store.piece(self.job, "p1")
        self.assertEqual((p["state"], p["failures"]), ("awaiting-ci", 0))
        piece_review = [r for r in self.store.reviews(self.job) if r["kind"] == "piece"][-1]
        self.assertEqual((piece_review["agent"], piece_review["model"]), ("codex", "gpt-5.6-terra"))

    def test_fallback_reviewer_attribution_survives_controller_restart(self):
        raw = json.loads((self.root / "fleet.json").read_text())
        raw["team"]["final_reviewer"] = "codex"
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.store.set_team(self.job, raw["team"], ["o/r", "o/kit"])
        self.built()
        self.finish("piece-review", "p1", status="ERROR")
        self.tick()
        fallback = self.live("piece-review", "p1")
        self.eng = engine.Engine(self.store, self.cfg, self.git, self.cap,
                                 workspace_root=self.root / "ws", token="T")
        self.eng.recover()
        self.assertEqual(self.live("piece-review", "p1")["id"], fallback["id"])
        self.review("p1", "changes", ["fix the test"])
        piece_review = [r for r in self.store.reviews(self.job) if r["kind"] == "piece"][-1]
        self.assertEqual((piece_review["agent"], piece_review["verdict"]), ("codex", "changes"))

    def test_owner_retry_resets_review_failure_pair(self):
        raw = json.loads((self.root / "fleet.json").read_text())
        raw["team"]["final_reviewer"] = "codex"
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.store.set_team(self.job, raw["team"], ["o/r", "o/kit"])
        self.built()
        for _ in range(2):
            self.finish("piece-review", "p1", status="ERROR")
            self.tick()
        self.assertEqual(self.thread()["state"], "needs-you")
        self.eng.retry(self.job)
        self.eng.team.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["failures"], 0)
        self.assertEqual(self.live("piece-review", "p1")["agent"], "claude")

    def test_unrelated_owner_wake_keeps_a_live_fallback_attempt(self):
        raw = json.loads((self.root / "fleet.json").read_text())
        raw["team"]["final_reviewer"] = "codex"
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.store.set_team(self.job, raw["team"], ["o/r", "o/kit"])
        self.built()
        self.finish("piece-review", "p1", status="ERROR")
        self.tick()
        fallback = self.live("piece-review", "p1")
        self.store.set_state(self.job, "needs-you", "other decision")
        self.store.add_checkpoint(self.job, "owner-message")
        self.eng.team.tick()
        self.assertEqual(self.live("piece-review", "p1")["id"], fallback["id"])
        self.assertEqual(self.store.piece(self.job, "p1")["failures"], 1)

    def build_on_codex(self):
        # A frontier builder: a failed reviewer has no builder's local model to fall back to.
        self.plan(piece("p1", builder="codex"))
        self.finish("builder", "p1")
        self.tick()

    def test_changing_primary_reviewer_recovers_without_reusing_failed_fallback(self):
        self.build_on_codex()
        self.finish("piece-review", "p1", status="ERROR")
        self.tick()  # no other reviewer to replace it; parked
        self.assertEqual(self.thread()["state"], "needs-you")
        raw = json.loads((self.root / "fleet.json").read_text())
        raw["team"]["piece_reviewer"] = "codex"
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.store.set_team(self.job, raw["team"], ["o/r", "o/kit"])
        self.store.add_checkpoint(self.job, "team-changed")
        self.eng.team.tick()
        # vap-28n9: the owner's new reviewer reviews, even on the builder's own model.
        reviewer = self.live("piece-review", "p1")
        self.assertEqual(reviewer["agent"], "codex")
        self.assertNotIn("instead of", self.store.piece(self.job, "p1")["note"])
        self.assertIn("the builder's own model", self.store.piece(self.job, "p1")["note"])

    def test_no_replacement_reviewer_parks_after_first_failure(self):
        self.build_on_codex()  # the default final reviewer resolves to the same Claude model
        self.finish("piece-review", "p1", status="ERROR")
        self.tick()
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("no other reviewer is available", self.thread()["reason"])
        self.git.open_pull.assert_not_called()

    def test_fallback_never_uses_the_builders_agent(self):
        raw = json.loads((self.root / "fleet.json").read_text())
        raw["team"]["final_reviewer"] = "codex"
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.store.set_team(self.job, raw["team"], ["o/r", "o/kit"])
        self.plan(piece("p1", builder="codex"))
        self.finish("builder", "p1")
        self.tick()
        self.finish("piece-review", "p1", status="ERROR")
        self.tick()
        self.assertEqual(self.thread()["state"], "needs-you")
        self.git.open_pull.assert_not_called()

    def test_piece_reviewer_timeout_stops_worker_and_uses_failure_path(self):
        raw = json.loads((self.root / "fleet.json").read_text())
        raw["team"]["final_reviewer"] = "codex"
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.store.set_team(self.job, raw["team"], ["o/r", "o/kit"])
        self.built()
        first = self.live("piece-review", "p1")
        started = datetime.fromisoformat(first["created_at"]).timestamp()
        self.eng.clock = lambda: started + self.cfg.limit("piece_review_timeout_seconds") + 1
        self.tick()
        self.assertEqual(self.store.attempt(first["id"])["status"], "TIMED_OUT")
        self.assertEqual(self.live("piece-review", "p1")["provider"], "codex")
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "reviewing")

    def test_idle_piece_reviewer_times_out_before_wall_clock_limit(self):
        self.local_reviewer(final_reviewer="local")
        self.built()
        first = self.live("piece-review", "p1")
        started = datetime.fromisoformat(first["created_at"]).timestamp()
        idle = self.cfg.limit("piece_review_idle_timeout_seconds")
        self.eng.clock = lambda: started
        self.assertIsNone(self.eng.team._worker_status(first))
        self.eng.clock = lambda: started + idle - 1
        self.assertIsNone(self.eng.team._worker_status(first))
        self.eng.clock = lambda: started + idle + 1
        self.tick()
        self.assertEqual(self.store.attempt(first["id"])["status"], "TIMED_OUT")
        self.assertIn("without activity", self.store.attempt(first["id"])["detail"])
        self.assertIsNotNone(self.live("piece-review", "p1"))

    def test_piece_review_activity_resets_idle_deadline(self):
        self.built()
        first = self.live("piece-review", "p1")
        started = datetime.fromisoformat(first["created_at"]).timestamp()
        idle = self.cfg.limit("piece_review_idle_timeout_seconds")
        info = {"time": {"created": int(started * 1000)}}
        self.eng.clock = lambda: started
        self.assertIsNone(self.eng.team._worker_status(first))
        for offset, part in ((idle - 20, "part-1"), (2 * idle - 100, "part-2")):
            self.eng.clock = lambda offset=offset: started + offset
            event = opencode_worker._stamped([(part, {"type": "text", "text": part})], "assistant-1", info)
            self.assertEqual(self.store.add_events(self.job, event, piece_id="p1", role="piece-review"), 1)
            self.assertIsNone(self.eng.team._worker_status(first))
        # Polling the same adapter event again is not progress, even if the source is still alive.
        self.assertEqual(self.store.add_events(self.job, event, piece_id="p1", role="piece-review"), 0)
        self.eng.clock = lambda: started + 2 * idle
        self.assertIsNone(self.eng.team._worker_status(first))
        self.eng.clock = lambda: started + 2 * idle + 201
        self.assertEqual(self.eng.team._worker_status(first), "TIMED_OUT")

    def test_follow_up_round_reviewer_activity_from_poller_resets_idle_deadline(self):
        # The event poller tags team events series 0 / bead_seq 0, while a follow-up
        # round's attempts carry series = followups. Activity must still count.
        self.built()
        first = self.live("piece-review", "p1")
        with closing(self.store._connect()) as db, db:
            db.execute("UPDATE attempts SET series = 2, bead_seq = 3 WHERE id = ?", (first["id"],))
        first = self.store.attempt(first["id"])
        started = datetime.fromisoformat(first["created_at"]).timestamp()
        idle = self.cfg.limit("piece_review_idle_timeout_seconds")
        self.eng.clock = lambda: started
        self.assertIsNone(self.eng.team._worker_status(first))
        for n, offset in enumerate((idle - 20, 2 * idle - 100)):
            self.eng.clock = lambda offset=offset: started + offset
            event = [{"id": f"poll-{n}", "timestamp": now(), "kind": "MessageEvent",
                      "source": "agent", "llm_message": {"role": "assistant",
                                                         "content": [{"type": "text", "text": "x"}]}}]
            self.assertEqual(self.store.add_events(self.job, event, bead_seq=0, series=0,
                                                   piece_id="p1", role="piece-review"), 1)
            self.assertIsNone(self.eng.team._worker_status(first))

    def test_running_tool_keeps_piece_reviewer_alive_past_idle_limit(self):
        # A reviewer running a long test suite emits one running tool_call and nothing
        # until it ends; that is not idleness. The wall-clock limit still bounds it.
        self.built()
        first = self.live("piece-review", "p1")
        started = datetime.fromisoformat(first["created_at"]).timestamp()
        idle = self.cfg.limit("piece_review_idle_timeout_seconds")
        wall = self.cfg.limit("piece_review_timeout_seconds")

        def tool(event_id, status):
            return [{"id": event_id, "timestamp": now(), "type": "tool_call", "tool": "bash",
                     "callId": "c1", "status": status}]

        self.eng.clock = lambda: started
        self.assertEqual(self.store.add_events(self.job, tool("t1", "running"),
                                               piece_id="p1", role="piece-review"), 1)
        self.assertIsNone(self.eng.team._worker_status(first))
        self.eng.clock = lambda: started + idle + 50
        self.assertIsNone(self.eng.team._worker_status(first))
        self.eng.clock = lambda: started + idle + 60
        self.assertEqual(self.store.add_events(self.job, tool("t2", "completed"),
                                               piece_id="p1", role="piece-review"), 1)
        self.assertIsNone(self.eng.team._worker_status(first))
        self.eng.clock = lambda: started + 2 * idle + 61
        self.assertEqual(self.eng.team._worker_status(first), "TIMED_OUT")
        self.assertLess(2 * idle + 61, wall)

    def test_a_streaming_opencode_reviewer_is_not_idle(self):
        # A long reasoning turn streams to OpenCode but stores no events; the session's own
        # activity keeps the reviewer alive. The wall-clock limit still bounds it.
        self.built()
        first = self.live("piece-review", "p1")
        with closing(self.store._connect()) as db, db:
            db.execute("UPDATE attempts SET runtime = 'opencode' WHERE id = ?", (first["id"],))
        first = self.store.attempt(first["id"])
        started = datetime.fromisoformat(first["created_at"]).timestamp()
        idle = self.cfg.limit("piece_review_idle_timeout_seconds")
        runtime = MagicMock()
        self.eng.opencode_runtime = runtime
        self.eng.clock = lambda: started
        runtime.seconds_since_activity.return_value = None
        self.assertIsNone(self.eng.team._worker_status(first))
        runtime.seconds_since_activity.return_value = 5  # streaming
        self.eng.clock = lambda: started + idle - 10
        self.assertIsNone(self.eng.team._worker_status(first))
        self.eng.clock = lambda: started + idle + 30
        self.assertIsNone(self.eng.team._worker_status(first))
        runtime.seconds_since_activity.return_value = 600  # stopped streaming
        self.eng.clock = lambda: started + 2 * idle + 29  # idle counts from the last streamed activity
        self.assertIsNone(self.eng.team._worker_status(first))
        self.eng.clock = lambda: started + 2 * idle + 31
        self.assertEqual(self.eng.team._worker_status(first), "TIMED_OUT")

    def test_finished_review_drops_its_idle_observation(self):
        self.built()
        first = self.live("piece-review", "p1")
        self.assertIsNone(self.eng.team._worker_status(first))
        self.assertIn(first["id"], self.eng.team._review_progress)
        self.review("p1", "approve")
        self.assertNotIn(first["id"], self.eng.team._review_progress)

    def test_a_reviewer_on_the_builders_model_reviews_as_chosen_with_a_note(self):
        raw = json.loads((self.root / "fleet.json").read_text())
        raw["team"]["piece_reviewer"] = "local"
        alternate = dict(raw["agents"][0])
        alternate.update(id="alternate", name="Alternate", handle="alternate")
        alternate["engine"] = dict(alternate["engine"], model="alternate-model")
        alternate["modes"] = ["direct"]
        raw["agents"].append(alternate)
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.store.set_team(self.job, raw["team"], ["o/r", "o/kit"])
        self.built()
        reviewer = self.live("piece-review", "p1")
        # vap-28n9: the owner's chosen reviewer is never swapped for another agent, even
        # when one on a different model exists; the shared model is only noted.
        self.assertEqual((reviewer["agent"], reviewer["model"]), ("local", "test-local-model"))
        note = self.store.piece(self.job, "p1")["note"]
        self.assertNotIn("instead of", note)
        self.assertIn("reviewed by Forge (@forge) on test-local-model, the builder's own model", note)
        self.review("p1", "approve")
        self.assertEqual([(r["agent"], r["model"]) for r in self.store.reviews(self.job)],
                         [("local", "test-local-model")])

    def local_reviewer(self, agents=(), final_reviewer=None, change=None, reviewer="local"):
        raw = json.loads((self.root / "fleet.json").read_text())
        raw["team"]["piece_reviewer"] = reviewer
        raw["team"]["final_reviewer"] = final_reviewer or raw["team"]["final_reviewer"]
        for agent_id, model in agents:
            extra = dict(raw["agents"][0])
            extra.update(id=agent_id, name=agent_id, handle=agent_id)
            extra["engine"] = dict(extra["engine"], model=model)
            extra["modes"] = ["direct"]
            extra.update((change or {}).get(agent_id, {}))
            raw["agents"].append(extra)
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.store.set_team(self.job, raw["team"], ["o/r", "o/kit"])
        return self.cfg.engine_for("local", "local").model

    def test_with_no_other_model_the_builders_model_reviews_and_says_so(self):
        model = self.local_reviewer()
        self.built()
        reviewer = self.live("piece-review", "p1")
        self.assertEqual((reviewer["provider"], reviewer["model"]), ("local", model))
        p = self.store.piece(self.job, "p1")
        self.assertEqual(p["state"], "reviewing")
        self.assertIn(f"reviewed by Forge (@forge) on {model}, the builder's own model", p["note"])
        self.assertIn("the builder's own model", self.store.attempt(reviewer["id"])["detail"])
        said = [row for row in self.store.events(self.job) if row["event"].get("id", "").startswith("same-model")]
        self.assertEqual([(row["piece_id"], row["role"]) for row in said], [("p1", "piece-review")])
        self.assertEqual((said[0]["event"]["type"], said[0]["event"]["status"]), ("tool_call", "noted"))
        self.assertIn(model, said[0]["event"]["output"])
        self.assertFalse(self.store.repeated_tool_result(reviewer, threshold=1))
        self.review("p1", "approve")
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "awaiting-ci")

    def change_agent(self, agent_id, **fields):
        raw = json.loads((self.root / "fleet.json").read_text())
        next(a for a in raw["agents"] if a["id"] == agent_id).update(fields)
        (self.root / "fleet.json").write_text(json.dumps(raw))

    def resume_review_after_quota(self):
        """The live review ran out of quota; start its local continuation and return it (None if none)."""
        review = self.live("piece-review", "p1")
        Path(review["workspace"]).mkdir(parents=True, exist_ok=True)
        self.store.update_attempt(review["id"], status="quota-resume", finished_at=now())
        with patch("vapula.team_engine.recovery.import_candidate"):
            self.eng.team._start_review(self.thread(), self.store.piece(self.job, "p1"),
                                        self.store.team(self.thread()), self.cfg.settings())
        return self.live("piece-review", "p1")

    def test_an_archived_quota_reviewer_hands_its_review_to_another_agent(self):
        self.local_reviewer(agents=[("alternate", "alternate-model"), ("spare", "spare-model")],
                            reviewer="alternate")
        self.built()
        self.assertEqual(self.live("piece-review", "p1")["agent"], "alternate")
        self.change_agent("alternate", archived=True)
        resumed = self.resume_review_after_quota()
        self.assertEqual((resumed["agent"], resumed["model"]), ("spare", "spare-model"))
        self.assertIn("continuing review as spare (@spare)", self.store.piece(self.job, "p1")["note"])

    def test_an_archived_quota_reviewer_with_no_other_agent_waits_for_you(self):
        self.local_reviewer(agents=[("alternate", "alternate-model")], reviewer="alternate")
        self.built()
        self.change_agent("alternate", archived=True)
        self.assertIsNone(self.resume_review_after_quota())
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("cannot continue its review locally", self.thread()["reason"])

    def test_a_quota_resume_on_the_builders_model_keeps_the_chosen_reviewer(self):
        # vap-28n9: another agent on another model exists, but the chosen reviewer resumes.
        model = self.local_reviewer(agents=[("alternate", "alternate-model")])
        self.built()
        resumed = self.resume_review_after_quota()
        self.assertEqual((resumed["agent"], resumed["model"]), ("local", model))
        self.assertIn("the builder's own model", self.store.attempt(resumed["id"])["detail"])

    def test_a_quota_resume_on_the_builders_model_with_no_other_agent_says_so(self):
        model = self.local_reviewer()
        self.built()
        resumed = self.resume_review_after_quota()
        self.assertEqual((resumed["agent"], resumed["model"]), ("local", model))
        self.assertIn("the builder's own model", self.store.attempt(resumed["id"])["detail"])

    def test_a_frontier_quota_reviewer_with_no_local_engine_does_not_raise(self):
        self.built()  # Clio (claude-code) reviews; it has no local engine to continue on
        resumed = self.resume_review_after_quota()
        # Forge built the piece on its model, so no agent can continue the review on another model.
        self.assertIsNone(resumed)
        self.assertEqual(self.thread()["state"], "needs-you")

    def test_a_failed_reviewer_never_retries_on_a_builder_that_left_direct_tasks(self):
        self.local_reviewer(agents=[("alternate", "alternate-model")])
        raw = json.loads((self.root / "fleet.json").read_text())
        raw["team"].update(piece_reviewer="alternate", final_reviewer="alternate")
        self.store.set_team(self.job, raw["team"], ["o/r", "o/kit"])
        self.built()
        self.change_agent("local", modes=["tickets"])
        self.finish("piece-review", "p1", status="ERROR")
        self.tick()
        self.assertIsNone(self.live("piece-review", "p1"))
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("no other reviewer is available", self.thread()["reason"])

    def test_a_reviewer_with_no_engine_waits_for_you_instead_of_a_default_model(self):
        self.plan(piece("p1"))
        self.finish("builder", "p1")
        with patch.object(self.eng.team, "_engine", return_value=None):
            self.tick()
        self.assertIsNone(self.live("piece-review", "p1"))
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("no review runs on a model without an agent", self.thread()["reason"])

    def test_a_reviewer_whose_agent_goes_at_launch_waits_for_you_without_a_retry(self):
        self.plan(piece("p1"))
        self.finish("builder", "p1")
        resolve, calls = self.eng.team._engine, []

        def engine(agent, provider):  # chosen, then gone by the time the worker starts
            calls.append(agent)
            return resolve(agent, provider) if len(calls) == 1 else None

        with patch.object(self.eng.team, "_engine", side_effect=engine):
            self.tick()
        self.assertIsNone(self.live("piece-review", "p1"))
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("review cannot start", self.thread()["reason"])
        self.assertIn("no review runs on a model without an agent", self.store.piece(self.job, "p1")["note"])
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "reviewing")

    def test_a_review_start_with_no_engine_records_no_attempt(self):
        self.built()
        before = len(self.eng.team._attempts(self.thread(), "piece-review", "p1"))
        with patch.object(self.eng.cfg, "engine_for", return_value=None):
            attempt, problem = self.eng.team._start(
                self.thread(), role="piece-review", piece_id="p1", agent="gone", provider="local",
                workdir=self.root / "ws/none", clone="https://g/o/r.git", source="integration",
                branch="team/test", prompt="review", settings=SETTINGS, read_only=True)
        self.assertIsNone(attempt)
        self.assertIn("no review runs on a model without an agent", problem)
        self.assertEqual(len(self.eng.team._attempts(self.thread(), "piece-review", "p1")), before)

    def test_an_archived_agent_never_substitutes(self):
        model = self.local_reviewer(agents=[("gone", "gone-model")], change={"gone": {"archived": True}})
        self.built()
        reviewer = self.live("piece-review", "p1")
        self.assertEqual((reviewer["agent"], reviewer["model"]), ("local", model))
        self.assertIn("the builder's own model", self.store.attempt(reviewer["id"])["detail"])

    def test_a_retry_after_a_failed_reviewer_may_use_the_builders_model(self):
        model = self.local_reviewer(final_reviewer="local")  # an all-local team, like ctrlhost's
        self.built()
        self.store.update_attempt(self.live("piece-review", "p1")["id"], model="opus")  # it failed on another model
        self.finish("piece-review", "p1", status="ERROR")
        self.tick()
        retry = self.live("piece-review", "p1")
        self.assertEqual((retry["agent"], retry["provider"], retry["model"]), ("local", "local", model))
        self.assertIn("the builder's own model", self.store.attempt(retry["id"])["detail"])

    def test_a_failed_only_reviewer_retries_once_on_the_builders_local_model(self):
        model = self.local_reviewer(agents=[("alternate", "alternate-model")])
        raw = json.loads((self.root / "fleet.json").read_text())
        raw["team"].update(piece_reviewer="alternate", final_reviewer="alternate")
        self.store.set_team(self.job, raw["team"], ["o/r", "o/kit"])
        self.built()
        first = self.live("piece-review", "p1")
        self.assertEqual(first["model"], "alternate-model")
        self.finish("piece-review", "p1", status="ERROR")
        self.tick()
        retry = self.live("piece-review", "p1")
        # The builder's own agent reviews, under its own name: no model runs without an agent.
        self.assertEqual((retry["agent"], retry["provider"], retry["model"]), ("local", "local", model))
        self.assertIn("retrying review with Forge (@forge)", self.store.piece(self.job, "p1")["note"])
        self.assertIn("the builder's own model", self.store.attempt(retry["id"])["detail"])
        self.finish("piece-review", "p1", status="ERROR")
        self.tick()
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("review failed twice", self.thread()["reason"])

    def test_a_failed_same_model_reviewer_with_no_other_parks(self):
        self.local_reviewer(final_reviewer="local")
        self.built()
        self.finish("piece-review", "p1", status="ERROR")
        self.tick()
        self.assertIsNone(self.live("piece-review", "p1"))
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("no other reviewer is available", self.thread()["reason"])

    def test_timed_out_same_model_reviewer_retries_once_then_needs_you(self):
        self.local_reviewer(final_reviewer="local")
        self.built()
        first = self.live("piece-review", "p1")
        self.finish("piece-review", "p1", status="TIMED_OUT")
        self.tick()
        retry = self.live("piece-review", "p1")
        self.assertIsNotNone(retry)
        self.assertNotEqual(retry["id"], first["id"])
        self.assertEqual(self.thread()["state"], "running")
        self.assertIn("retrying timed-out review", self.store.piece(self.job, "p1")["note"])
        self.finish("piece-review", "p1", status="TIMED_OUT")
        self.tick()
        self.assertIsNone(self.live("piece-review", "p1"))
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("timed out", self.thread()["reason"])
        self.git.open_pull.assert_not_called()

    def test_timed_out_same_model_review_can_approve_on_retry(self):
        self.local_reviewer(final_reviewer="local")
        self.built()
        self.finish("piece-review", "p1", status="TIMED_OUT")
        self.tick()
        self.review("p1", "approve")
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "awaiting-ci")
        self.assertEqual(self.thread()["state"], "running")

    def test_same_model_review_is_recorded_before_the_worker_spawns(self):
        model = self.local_reviewer()
        seen = {}

        def spawn(attempt_id, *args, **kwargs):
            if self.store.attempt(attempt_id)["role"] != "piece-review" or seen:
                return MagicMock()
            seen["detail"] = self.store.attempt(attempt_id)["detail"]
            seen["note"] = self.store.piece(self.job, "p1")["note"]
            seen["events"] = [r for r in self.store.events(self.job)
                              if r["event"].get("id", "").startswith("same-model")]
            raise RuntimeError("docker timed out")

        self.plan(piece("p1"))
        self.finish("builder", "p1")
        with patch.object(self.eng, "spawn", side_effect=spawn):
            self.tick()
        self.assertIn(model, seen["detail"])
        self.assertIn("the builder's own model", seen["note"])
        self.assertEqual(len(seen["events"]), 1)



class NeedsYouTests(Planned):
    workers = 1

    def test_a_job_that_needs_you_finishes_its_workers_and_frees_their_slots(self):
        self.plan(piece("p1"))
        self.store.set_state(self.job, "needs-you", "the lead used all 25 runs")
        self.assertEqual(self.eng.running_count(), 1)
        self.finish("builder", "p1")
        self.eng.team.tick()
        job = self.thread()
        self.assertEqual((job["state"], job["reason"]), ("needs-you", "the lead used all 25 runs"))
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "reviewing")
        self.assertEqual(self.store.live_attempts(self.job), [])  # no reviewer starts while it waits
        self.assertEqual(self.store.checkpoints(self.job), [])  # and nothing wakes it but the owner
        self.assertEqual(self.eng.running_count(), 0)
        chat = self.store.create_direct("local", "o/r", "something else")
        self.eng.step(self.store.thread(chat))
        self.assertNotIn("limit", self.store.thread(chat)["reason"])
        self.assertIsNotNone(self.store.current_attempt(chat))

    def test_the_poller_still_reads_the_workers_of_a_job_that_needs_you(self):
        from vapula.__main__ import team_workers
        self.plan(piece("p1"))
        self.store.set_state(self.job, "needs-you", "parked")
        self.assertEqual([(job, pid, role) for job, _, _, pid, role in team_workers(self.store, self.eng)],
                         [(self.job, "p1", "builder")])

    def test_a_job_that_needs_you_starts_no_rebuild_after_changes(self):
        self.plan(piece("p1"))
        self.finish("builder", "p1")
        self.tick()
        self.store.set_state(self.job, "needs-you", "parked")
        self.finish("piece-review", "p1", {".fleet-review.json": {"verdict": "changes", "notes": ["x"]}})
        self.eng.team.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "building")
        self.assertEqual(self.store.live_attempts(self.job), [])
        self.store.add_checkpoint(self.job, "owner-message")
        self.eng.team.tick()  # resumed: the rebuild starts
        self.assertIsNotNone(self.live("builder", "p1"))


if __name__ == "__main__":
    unittest.main()
