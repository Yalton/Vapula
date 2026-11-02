"""Release ends a paused or stalled job onto a plain branch; hand off continues it on another agent."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import recovery
from fleet.isolation import Worker
from vapula import engine
from vapula.config import Contact
from settings_fixture import EngineConfig
from test_vapula_engine_beads import CALC, CORE, BeadFixture, TEST_CALC, git
from vapula.store import Store, now

CODEX = Contact("codex", "Codex", "frontier", "codex", ("direct",))
CLAUDE = Contact("claude", "Claude", "frontier", "claude", ("direct",))
LOCAL = Contact("local", "Local", "local", None, ("direct",))
TICKETS = Contact("scanner", "Scanner", "local", None, ("tickets",))
RETIRED = Contact("retired", "Retired", "frontier", "claude", ("direct",), archived=True)
CFG = EngineConfig((CODEX, CLAUDE, LOCAL, TICKETS, RETIRED), ("o/r",), "x:y", 1)
SETTINGS = {"integration_branch": "integration", "verify_command": "make test",
            "broker_budget": 10, "broker_deadline_seconds": 60}
NOW = 1_800_000_000.0
RESET = NOW + 3 * 3600
NAME = "fleet-direct-0123456789abcdef"
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
           "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "maintenance.auto", "GIT_CONFIG_VALUE_0": "false"}


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds")


def branches(bare):
    return {line.split()[1]: line.split()[0]
            for line in git(bare, "for-each-ref", "--format=%(objectname) %(refname)").splitlines()}


class ReleaseTests(unittest.TestCase):
    """A direct (unbeaded) job released from its WIP ref or its local workspace, against a real bare remote."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        env = patch.dict(os.environ, GIT_ENV)
        env.start()
        self.addCleanup(env.stop)
        self.bare = self.root / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "integration", str(self.bare)], check=True)
        seed = self.root / "seed"
        subprocess.run(["git", "init", "-q", "-b", "integration", str(seed)], check=True)
        (seed / "app.py").write_text("print('v1')\n")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "initial")
        git(seed, "push", "-q", str(self.bare), "integration")
        self.base = git(seed, "rev-parse", "HEAD")
        self.store = Store(self.root / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = SETTINGS
        self.git.clone_url.return_value = str(self.bare)
        self.cap = MagicMock()
        self.cap.decide.return_value = (None, "codex at 7d 100% (gate 70%)")
        self.cap.blocked_until.return_value = RESET
        self.eng = engine.Engine(self.store, CFG, self.git, self.cap,
                                 workspace_root=self.root / "ws", token="T", clock=lambda: NOW)
        (self.root / "ws").mkdir()

    def worked(self, state="stalled", text="print('v2')\n"):
        """A codex thread whose finished attempt left *text* in app.py of its local workspace."""
        tid = self.store.create_direct("codex", "o/r", "build it")
        workspace = self.root / "ws" / f"o-r-{tid}-1"
        recovery.prepare(workspace, str(self.bare), f"direct/{tid}", token="T", source=self.base)
        (workspace / "app.py").write_text(text)
        aid = self.store.new_attempt(tid, f"direct/{tid}", str(workspace), "codex")
        self.store.update_attempt(aid, container=NAME, starting_sha=self.base, status="ERROR", finished_at=now())
        self.store.set_state(tid, state, "worker failed")
        return tid, aid

    def paused(self):
        """A codex thread paused at its usage limit, its work pushed to the WIP ref on the bare remote."""
        tid, aid = self.worked(state="running")
        self.eng._pause_for_usage(self.store.thread(tid), self.store.attempt(aid))
        self.assertEqual(self.store.thread(tid)["state"], "usage-wait")
        self.assertTrue(self.store.attempt(aid)["wip_sha"])
        return tid, aid

    def test_release_pushes_the_wip_commit_to_a_plain_branch_and_ends_the_job(self):
        tid, aid = self.paused()
        wip = self.store.attempt(aid)["wip_sha"]
        _remove = engine._remove_tree
        _remove(Path(self.store.attempt(aid)["workspace"]))  # only the WIP ref holds the work now
        branch = self.eng.release(tid)
        self.assertEqual(branch, f"vapula/released/{tid}-{wip[:8]}")
        refs = branches(self.bare)
        self.assertEqual(refs[f"refs/heads/{branch}"], wip)
        self.assertNotIn(recovery.wip_ref(tid, aid), refs)  # the WIP ref is gone
        self.assertNotIn(f"refs/heads/direct/{tid}", refs)
        self.assertEqual(git(self.bare, "show", f"{branch}:app.py"), "print('v2')")
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["released_branch"], thread["resume_at"]),
                         ("stopped", branch, ""))
        self.assertIn(branch, thread["reason"])
        attempt = self.store.attempt(aid)
        self.assertEqual((attempt["wip_sha"], attempt["status"]), ("", "released"))
        self.assertIsNone(self.store.continuation_source(tid, 0))  # nothing resumes the released work
        self.assertFalse([c for c in self.git.mock_calls if "pull" in c[0]])  # no PR, no merge
        self.assertFalse((self.root / "ws" / f"{tid}-release").exists())

    def test_release_commits_unpublished_local_work(self):
        tid, aid = self.worked()
        branch = self.eng.release(tid)
        self.assertTrue(branch.startswith(f"vapula/released/{tid}-"))
        self.assertEqual(git(self.bare, "show", f"{branch}:app.py"), "print('v2')")
        self.assertEqual(git(self.bare, "rev-parse", f"{branch}^"), self.base)
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["released_branch"]), ("stopped", branch))

    def test_a_retry_after_release_starts_afresh_instead_of_carrying_the_released_work(self):
        tid, aid = self.worked()
        self.eng.release(tid)
        self.store.request_retry(tid, engine.RETRY_REQUESTED)
        thread = self.store.thread(tid)
        self.assertIsNone(self.eng._carry_over(thread, 0, self.root / "ws" / "next", str(self.bare), f"direct/{tid}"))

    def test_a_released_chat_refuses_messages_and_retries(self):
        tid, _ = self.worked()
        branch = self.eng.release(tid)
        with self.assertRaisesRegex(PermissionError, f"released to {branch}"):
            self.eng.post_message(tid, "keep going")
        self.assertEqual(self.store.messages(tid), [])
        with self.assertRaisesRegex(ValueError, f"released to {branch}"):
            self.eng.retry(tid)
        self.assertFalse(self.store.request_retry(tid, engine.RETRY_REQUESTED))

    def test_a_message_that_raced_the_release_never_restarts_it(self):
        tid, _ = self.worked(state="stopped")
        self.eng.release(tid)
        self.store.add_message(tid, "sent while releasing")  # past the post_message check
        self.eng._start_follow_ups()
        self.assertEqual(self.store.thread(tid)["state"], "stopped")

    def test_release_finds_older_work_behind_a_later_empty_attempt(self):
        tid, first = self.worked()
        empty = self.root / "ws" / f"o-r-{tid}-1-again"
        recovery.prepare(empty, str(self.bare), f"direct/{tid}", token="T", source=self.base)
        later = self.store.new_attempt(tid, f"direct/{tid}", str(empty), "codex")
        self.store.update_attempt(later, starting_sha=self.base, status="ERROR", finished_at=now())
        branch = self.eng.release(tid)
        self.assertEqual(git(self.bare, "show", f"{branch}:app.py"), "print('v2')")
        self.assertEqual(self.store.attempt(first)["status"], "released")

    def test_release_rechecks_the_chat_after_pushing(self):
        tid, _ = self.worked()
        real_push = recovery.push

        def push(*args, **kwargs):
            real_push(*args, **kwargs)
            self.store.set_state(tid, "queued", "retry requested")  # the chat moved on meanwhile

        with patch("fleet.recovery.push", side_effect=push):
            with self.assertRaisesRegex(ValueError, "changed while"):
                self.eng.release(tid)
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["released_branch"]), ("queued", ""))

    def test_release_pushes_without_holding_the_engine_lock(self):
        tid, _ = self.worked()
        held = []
        real_push = recovery.push

        def push(*args, **kwargs):
            acquired = self.eng.lock._is_owned()
            held.append(acquired)
            real_push(*args, **kwargs)

        with patch("fleet.recovery.push", side_effect=push):
            self.eng.release(tid)
        self.assertEqual(held, [False])

    def test_release_of_a_stopped_job_keeps_later_messages_from_restarting_it(self):
        tid, _ = self.worked(state="stopped")
        self.store.add_message(tid, "an old note")
        self.eng.release(tid)
        self.assertEqual(self.store.thread(tid)["stop_message_id"], self.store.latest_message_id(tid))

    def test_nothing_to_release_is_refused(self):
        tid, aid = self.worked(text="print('v1')\n")  # the worker changed nothing
        with self.assertRaisesRegex(ValueError, "no unpublished work"):
            self.eng.release(tid)
        self.assertEqual(self.store.thread(tid)["state"], "stalled")
        self.assertEqual(self.store.thread(tid)["released_branch"], "")

    def test_release_is_refused_while_the_job_runs_or_after_it_merged(self):
        for state in ("running", "queued", "merged", "failed"):
            with self.subTest(state=state):
                tid, _ = self.worked(state=state)
                with self.assertRaisesRegex(ValueError, "paused, stalled or stopped"):
                    self.eng.release(tid)
        with self.assertRaises(KeyError):
            self.eng.release("d-missing")

    def test_release_is_refused_while_a_worker_is_still_running(self):
        tid, aid = self.worked()
        self.store.update_attempt(aid, finished_at=None)
        with self.assertRaisesRegex(ValueError, "worker is still running"):
            self.eng.release(tid)

    def test_released_job_is_not_released_twice(self):
        tid, _ = self.worked()
        self.eng.release(tid)
        with self.assertRaisesRegex(ValueError, "already released"):
            self.eng.release(tid)

    def test_a_failed_push_leaves_the_job_as_it_was(self):
        tid, aid = self.paused()
        with patch("fleet.recovery.push", side_effect=subprocess.CalledProcessError(1, "git push")):
            with self.assertRaises(subprocess.CalledProcessError):
                self.eng.release(tid)
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["released_branch"]), ("usage-wait", ""))
        self.assertTrue(self.store.attempt(aid)["wip_sha"])
        self.assertIn(recovery.wip_ref(tid, aid), branches(self.bare))


class BeadedReleaseTests(BeadFixture, unittest.TestCase):
    """A beaded job's verified beads live only in the local thread repository; release must carry them."""

    def setUp(self):
        super().setUp()
        self.bare = self.root / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(self.bare)], check=True)
        git(self.repo, "push", "-q", str(self.bare), f"HEAD:refs/heads/{self.branch}")
        self.git.clone_url.return_value = str(self.bare)

    def test_release_mid_bead_carries_the_verified_beads_and_the_partial_bead(self):
        self.run_bead({"calc.py": CALC, "tests/test_calc.py": TEST_CALC})
        core = git(self.repo, "rev-parse", "HEAD")
        self.step()  # queued -> running bead 2
        second = self.store.current_attempt(self.tid)
        (Path(second["workspace"]) / "cli.py").write_text("partial\n")
        self.store.update_attempt(second["id"], status="ERROR", finished_at=now())
        self.store.set_state(self.tid, "stalled", "worker failed")
        branch = self.eng.release(self.tid)
        self.assertEqual(git(self.bare, "rev-parse", f"{branch}^"), core)
        self.assertEqual(git(self.bare, "show", f"{branch}:cli.py"), "partial")
        self.assertEqual(git(self.bare, "show", f"{branch}:calc.py"), CALC.strip())

    def test_release_between_beads_pushes_the_thread_repository(self):
        self.run_bead({"calc.py": CALC, "tests/test_calc.py": TEST_CALC})
        core = git(self.repo, "rev-parse", "HEAD")
        self.store.set_state(self.tid, "stopped", "Stopped by owner")
        branch = self.eng.release(self.tid)
        self.assertEqual(branch, f"vapula/released/{self.tid}-{core[:8]}")
        self.assertEqual(git(self.bare, "rev-parse", f"refs/heads/{branch}"), core)


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = SETTINGS
        self.git.clone_url.return_value = "https://g/o/r.git"
        self.cap = MagicMock()
        self.cap.decide.return_value = ("claude", "")
        self.cap.blocked_until.return_value = None
        self.eng = engine.Engine(self.store, CFG, self.git, self.cap,
                                 workspace_root=Path(self.dir.name), token="T", clock=lambda: NOW)

    def launch(self, tid, imported=None):
        worker = Worker(NAME, "http://e", "k", "conv")
        with patch("fleet.recovery.prepare", return_value=(Path("/w"), "sha0")) as prep, \
             patch("fleet.recovery.import_candidate", return_value=imported) as imp, \
             patch("fleet.isolation.running_containers", return_value=set()), \
             patch("fleet.isolation.new_direct_name", return_value=NAME), \
             patch("fleet.launch.start", return_value=(worker, "")) as start:
            self.eng.step(self.store.thread(tid))
        return prep, imp, start

    def paused(self):
        """A codex thread waiting for its usage reset, its paused workspace on disk."""
        tid = self.store.create_direct("codex", "o/r", "build it")
        workspace = Path(self.dir.name) / f"o-r-{tid}-1"
        workspace.mkdir()
        aid = self.store.new_attempt(tid, f"direct/{tid}", str(workspace), "codex")
        self.store.update_attempt(aid, container=NAME, starting_sha="sha0", status="usage-wait",
                                  wip_sha="wipsha", finished_at=now())
        self.store.set_state(tid, "usage-wait", "codex hit its usage limit", resume_at=iso(RESET), usage_pauses=1)
        return tid, aid

    def test_handoff_from_usage_wait_continues_on_the_new_agent(self):
        tid, aid = self.paused()
        self.eng.handoff(tid, "claude")
        thread = self.store.thread(tid)
        self.assertEqual((thread["contact"], thread["state"], thread["resume_at"], thread["usage_pauses"]),
                         ("claude", "queued", "", 0))
        events = self.store.events(tid)
        self.assertTrue(any("Codex" in str(e) and "Claude" in str(e) for e in events), events)
        _, imp, start = self.launch(tid)
        self.assertEqual(self.cap.decide.call_args.args[0].id, "claude")  # the new agent's usage gate
        current = self.store.current_attempt(tid)
        self.assertEqual((current["agent"], current["provider"], current["continuation_of"]),
                         ("claude", "claude", aid))
        self.assertEqual(imp.call_args.args[0], self.store.attempt(aid)["workspace"])  # its saved work
        self.assertIn("Continue where you left off", start.call_args.args[1])
        self.assertEqual(self.store.attempt(aid)["status"], "continued")
        self.assertEqual(self.store.thread(tid)["state"], "running")

    def test_handoff_to_a_gated_agent_waits_for_its_usage(self):
        tid, _ = self.paused()
        self.cap.decide.return_value = (None, "claude at 7d 95% (gate 70%)")
        self.cap.blocked_until.return_value = RESET
        self.eng.handoff(tid, "claude")
        self.launch(tid)
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["contact"], thread["resume_at"]),
                         ("usage-wait", "claude", iso(RESET)))

    def test_handoff_to_a_local_agent_runs_locally(self):
        tid, aid = self.paused()
        self.cap.decide.return_value = ("local", "")
        self.eng.handoff(tid, "local")
        self.launch(tid)
        current = self.store.current_attempt(tid)
        self.assertEqual((current["agent"], current["provider"], current["continuation_of"]),
                         ("local", "local", aid))

    def test_handoff_from_stalled_carries_the_unpublished_work_over(self):
        tid = self.store.create_direct("codex", "o/r", "build it")
        workspace = Path(self.dir.name) / f"o-r-{tid}-1"
        workspace.mkdir()
        aid = self.store.new_attempt(tid, f"direct/{tid}", str(workspace), "codex")
        self.store.update_attempt(aid, starting_sha="sha0", status="ERROR", finished_at=now())
        self.store.set_state(tid, "stalled", "worker failed", retries_used=2)
        self.eng.handoff(tid, "claude")
        thread = self.store.thread(tid)
        self.assertEqual((thread["contact"], thread["state"], thread["retries_used"]), ("claude", "queued", 0))
        _, imp, start = self.launch(tid, imported=MagicMock(changed=True))
        self.assertEqual(imp.call_args.args[0], str(workspace))
        self.assertIn(engine.CARRIED_WORK.strip()[:40], start.call_args.args[1])
        self.assertEqual(self.store.current_attempt(tid)["agent"], "claude")

    def test_handoff_is_refused_for_a_bad_agent_or_state(self):
        tid, _ = self.paused()
        for contact, problem in (("nobody", "no agent"), ("codex", "already"), ("scanner", "direct"),
                                 ("retired", "archived")):
            with self.subTest(contact=contact), self.assertRaisesRegex(ValueError, problem):
                self.eng.handoff(tid, contact)
        self.assertEqual(self.store.thread(tid)["contact"], "codex")
        self.store.set_state(tid, "running")
        with self.assertRaisesRegex(ValueError, "paused, stalled or stopped"):
            self.eng.handoff(tid, "claude")

    def test_handoff_keeps_the_jobs_usage_gate_override(self):
        tid, _ = self.paused()
        self.store.set_past_gate(tid, "on")
        self.eng.handoff(tid, "claude")
        self.assertEqual(self.store.thread(tid)["past_gate"], "on")

    def test_handoff_with_an_open_pull_request_is_refused(self):
        tid = self.store.create_direct("codex", "o/r", "build it")
        self.store.set_state(tid, "stalled", "CI failed on pull request #5", pr_number=5)
        with self.assertRaisesRegex(ValueError, "pull request #5"):
            self.eng.handoff(tid, "claude")
        thread = self.store.thread(tid)
        self.assertEqual((thread["contact"], thread["state"], thread["pr_number"]), ("codex", "stalled", 5))
        self.git.close_pull.assert_not_called()

    def test_a_released_job_cannot_be_handed_off(self):
        tid, _ = self.paused()
        self.store.set_state(tid, "stopped", "Released", released_branch="vapula/released/x")
        with self.assertRaisesRegex(ValueError, "already released"):
            self.eng.handoff(tid, "claude")


if __name__ == "__main__":
    unittest.main()
