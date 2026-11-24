"""Project verification runs off the engine thread, and a restart verifies again."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet.recovery import Candidate, Verification
from fleet import isolation
from vapula import engine
from vapula.config import Config, Contact
from settings_fixture import EngineConfig
from vapula.store import Store
from test_vapula_engine_beads import CALC, TEST_CALC, BeadFixture, run_unittests
from test_vapula_engine_beads import CFG as CFG_BEADS

CFG = EngineConfig((Contact("local", "Local", "local", None, ("direct",)),), ("o/r",), "x:y", 2)
SETTINGS = {"integration_branch": "integration", "verify_command": "make test"}
WAIT = 10


class Gated:
    """A verifier that runs only when released, recording each call."""

    def __init__(self, passed=True):
        self.release, self.started, self.calls, self.passed = threading.Event(), threading.Event(), [], passed

    def __call__(self, candidate, command, **kwargs):
        self.calls.append((candidate, command, kwargs))
        self.started.set()
        if not self.release.wait(WAIT):
            raise AssertionError("the verifier was never released")
        return Verification(self.passed, "log")


class VerificationsTests(unittest.TestCase):
    def test_real_networkless_checks_run_concurrently_and_timeout_cleans_up(self):
        image = "python:3.12-slim"
        try:
            present = subprocess.run([isolation.DOCKER, "image", "inspect", image],
                                     capture_output=True, check=False).returncode == 0
        except (OSError, subprocess.SubprocessError):
            present = False
        if not present:
            self.skipTest("local Python verifier image unavailable")
        with tempfile.TemporaryDirectory() as directory, patch.object(isolation, "IMAGE", image):
            root = Path(directory)
            for name in ("fast", "slow"):
                (root / name).mkdir()
            runs = engine.Verifications(background=True)
            for name, command, timeout in (("fast", "echo passed", 10),
                                           ("slow", "echo partial && sleep 2", 0.5)):
                runs.start(str(root / name), 1, None,
                           lambda name=name, command=command, timeout=timeout:
                           isolation.verify(root / name, command, timeout_seconds=timeout))
            deadline = time.monotonic() + 20
            while any(runs.busy(str(root / name)) for name in ("fast", "slow")):
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)
            fast = runs.poll(str(root / "fast"), 1)[1]
            slow = runs.poll(str(root / "slow"), 1)[1]
            self.assertTrue(fast[0], fast[1])
            self.assertIn("passed", fast[1])
            self.assertFalse(slow[0])
            self.assertIn("timed out", slow[1])
            leftovers = subprocess.run([isolation.DOCKER, "ps", "-a", "--filter",
                                        "name=^fleet-verifier-", "--format", "{{.Names}}"],
                                       text=True, capture_output=True, check=True).stdout.splitlines()
            self.assertEqual(leftovers, [])

    def test_inline_runs_finish_before_start_returns(self):
        runs = engine.Verifications()
        runs.start("/w-controller", 7, "payload", lambda: Verification(True, ""))
        self.assertFalse(runs.busy("/w-controller"))
        self.assertEqual(runs.poll("/w-controller", 7), ("payload", Verification(True, "")))
        self.assertIsNone(runs.poll("/w-controller", 7))  # taken once

    def test_background_run_is_running_until_its_check_returns_then_wakes(self):
        woken, release = threading.Event(), threading.Event()
        runs = engine.Verifications(background=True, wake=woken.set)
        runs.start("/w-controller", 7, "payload", lambda: release.wait(WAIT) and Verification(True, ""))
        self.assertIs(runs.poll("/w-controller", 7), engine.Verifications.RUNNING)
        self.assertTrue(runs.busy("/w-controller"))
        with self.assertRaises(RuntimeError):
            runs.start("/w-controller", 8, "other", lambda: None)  # never two runs on one checkout
        release.set()
        self.assertTrue(woken.wait(WAIT))
        self.assertEqual(runs.poll("/w-controller", 7), ("payload", Verification(True, "")))

    def test_only_a_few_verifiers_run_at_once(self):
        runs = engine.Verifications(background=True)
        release, started = threading.Event(), []

        def check(i):
            started.append(i)
            release.wait(WAIT)
            return Verification(True, "")

        for i in range(engine.Verifications.PARALLEL + 1):
            runs.start(f"/w{i}-controller", i, None, lambda i=i: check(i))
        deadline = time.monotonic() + WAIT
        while len(started) < engine.Verifications.PARALLEL and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.1)
        self.assertEqual(len(started), engine.Verifications.PARALLEL)  # the last one waits its turn
        self.assertIs(runs.poll(f"/w{engine.Verifications.PARALLEL}-controller", engine.Verifications.PARALLEL),
                      engine.Verifications.RUNNING)
        release.set()
        while any(runs.busy(f"/w{i}-controller") for i in range(engine.Verifications.PARALLEL + 1)):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        self.assertEqual(sorted(started), list(range(engine.Verifications.PARALLEL + 1)))

    def test_a_result_for_another_attempt_is_dropped(self):
        runs = engine.Verifications()
        runs.start("/w-controller", 7, "payload", lambda: Verification(True, ""))
        self.assertIsNone(runs.poll("/w-controller", 8))
        self.assertIsNone(runs.poll("/w-controller", 7))

    def test_an_abandoned_run_waiting_for_a_slot_never_checks(self):
        runs = engine.Verifications(background=True)
        release, started, finished = threading.Event(), [], threading.Event()

        def hold(i):
            started.append(i)
            release.wait(WAIT)
            return Verification(True, "")

        for i in range(engine.Verifications.PARALLEL):
            runs.start(f"/w{i}-controller", i, None, lambda i=i: hold(i))
        deadline = time.monotonic() + WAIT
        while len(started) < engine.Verifications.PARALLEL and time.monotonic() < deadline:
            time.sleep(0.01)
        queued = []
        runs.start("/q-controller", 9, "payload", lambda: queued.append(1) or Verification(True, ""))
        self.assertTrue(runs.busy("/q-controller"))
        runs.abandon("/q-controller")
        self.assertFalse(runs.busy("/q-controller"))  # a stopped chat may be deleted now
        self.assertIs(runs.poll("/q-controller", 9), engine.Verifications.RUNNING)  # never imported over
        release.set()
        while runs.poll("/q-controller", 9) is engine.Verifications.RUNNING:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        self.assertEqual(queued, [])  # it took a slot and gave it back without checking
        self.assertIsNone(runs.poll("/q-controller", 9))

    def test_an_abandoned_running_check_is_discarded(self):
        runs = engine.Verifications()
        runs.start("/w-controller", 7, "payload", lambda: Verification(True, ""))
        runs.abandon("/w-controller")
        self.assertIsNone(runs.poll("/w-controller", 7))

    def test_a_raising_check_raises_on_the_polling_thread(self):
        runs = engine.Verifications()
        runs.start("/w-controller", 7, None, lambda: (_ for _ in ()).throw(OSError("copy failed")))
        with self.assertRaisesRegex(OSError, "copy failed"):
            runs.poll("/w-controller", 7)
        self.assertIsNone(runs.poll("/w-controller", 7))


class DirectBackgroundTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        self.store = Store(self.root / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = SETTINGS
        self.git.clone_url.return_value = "https://g/o/r.git"
        self.git.open_pull.return_value = {"number": 9, "html_url": "https://g/o/r/pulls/9"}
        self.wake = threading.Event()
        self.eng = self.engine()
        self.tid = self.store.create_direct("local", "o/r", "add flag")
        self.aid = self.store.new_attempt(self.tid, f"direct/{self.tid}", str(self.root / "w"), "local")
        self.trusted = self.root / "w-controller"
        self.trusted.mkdir()
        subprocess.run(["git", "init", "-q", str(self.trusted)], check=True)
        subprocess.run(["git", "-C", str(self.trusted), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-q", "--allow-empty", "-m", "init"], check=True)
        sha0 = subprocess.run(["git", "-C", str(self.trusted), "rev-parse", "HEAD"],
                              capture_output=True, text=True, check=True).stdout.strip()
        (self.trusted / "change.txt").write_text("new\n")
        subprocess.run(["git", "-C", str(self.trusted), "add", "-A"], check=True)
        self.store.update_attempt(self.aid, container="fleet-direct-a", endpoint="http://e", key="k",
                                  conversation="c", starting_sha=sha0, stage="launched",
                                  runtime="opencode-worker", status="FINISHED", finished_at="2026-10-12T00:00:00")
        self.store.set_state(self.tid, "publishing")
        candidate = Candidate(self.trusted, "head", True, "")
        for target, kwargs in (("fleet.recovery.import_candidate", {"return_value": candidate}),
                               ("fleet.recovery.publication_rejected", {"return_value": False}),
                               ("fleet.recovery.commit", {"return_value": "c0ffee"}),
                               ("fleet.recovery.push", {}),
                               ("fleet.isolation.reclaim_candidate", {}),
                               ("fleet.isolation.container_state", {"return_value": None}),
                               ("fleet.launch.stop_and_revoke", {})):
            patcher = patch(target, **kwargs)
            setattr(self, target.rsplit(".", 1)[1], patcher.start())
            self.addCleanup(patcher.stop)

    def engine(self):
        return engine.Engine(self.store, CFG, self.git, MagicMock(), workspace_root=self.root, token="T",
                             wake=self.wake, background_verify=True)

    def thread(self):
        return self.store.thread(self.tid)

    def start_verifying(self, verifier):
        with patch("fleet.recovery.verify", side_effect=verifier):
            self.eng.step(self.thread())
            self.assertTrue(verifier.started.wait(WAIT))
        thread = self.thread()
        self.assertEqual((thread["state"], thread["reason"]), ("publishing", engine.VERIFYING))

    def test_a_long_verify_never_holds_the_engine_thread(self):
        verifier = Gated()
        self.start_verifying(verifier)
        # Ticks go on while it runs, and never import over the checkout being verified.
        with patch("fleet.recovery.verify", side_effect=AssertionError("verified twice")):
            done = threading.Event()
            threading.Thread(target=lambda: (self.eng.tick(), done.set()), daemon=True).start()
            self.assertTrue(done.wait(WAIT), "the tick waited for the verifier")
        self.assertEqual(self.import_candidate.call_count, 1)
        self.assertEqual(self.thread()["state"], "publishing")
        self.commit.assert_not_called()
        verifier.release.set()
        self.assertTrue(self.wake.wait(WAIT))  # the finished verify wakes the engine
        self.eng.step(self.thread())
        thread = self.thread()
        self.assertEqual((thread["state"], thread["pr_number"]), ("awaiting-ci", 9))
        self.assertEqual(self.import_candidate.call_count, 1)  # the verified checkout is the one committed
        self.commit.assert_called_once()
        self.push.assert_called_once()
        self.git.open_pull.assert_called_once()
        self.assertEqual(len(verifier.calls), 1)

    def test_a_failed_background_verify_fails_the_attempt(self):
        verifier = Gated(passed=False)
        self.start_verifying(verifier)
        verifier.release.set()
        self.assertTrue(self.wake.wait(WAIT))
        self.eng.step(self.thread())
        thread = self.thread()
        self.assertEqual((thread["state"], thread["retries_used"]), ("queued", 1))
        self.assertIn("verification failed", thread["reason"])
        self.commit.assert_not_called()

    def test_restart_during_a_verify_verifies_again_and_publishes_once(self):
        verifier = Gated()
        self.start_verifying(verifier)
        # Vapula restarts: the new process has no memory of the running verify.
        restarted = self.engine()
        restarted.recover()
        again = Gated()
        again.release.set()
        with patch("fleet.recovery.verify", side_effect=again):
            restarted.step(self.thread())
            self.assertTrue(self.wake.wait(WAIT))
            if self.thread()["state"] == "publishing":  # unless the verify won the race to its own poll
                restarted.step(self.thread())
        thread = self.thread()
        self.assertEqual((thread["state"], thread["pr_number"]), ("awaiting-ci", 9))
        self.assertEqual(self.import_candidate.call_count, 2)  # imported afresh after the restart
        self.assertEqual(len(again.calls), 1)
        verifier.release.set()  # the old process's verifier ends with nothing to publish
        self.commit.assert_called_once()
        self.push.assert_called_once()
        self.git.open_pull.assert_called_once()

    def test_a_stopped_chat_drops_its_verify_and_can_be_deleted_at_once(self):
        verifier = Gated()
        self.start_verifying(verifier)
        self.eng.stop(self.tid)
        self.assertFalse(self.eng.verifications.busy(self.trusted))
        self.eng.delete(self.tid)  # the abandoned run no longer holds the chat
        self.assertIsNone(self.store.thread(self.tid))
        verifier.release.set()
        self.assertTrue(self.wake.wait(WAIT))
        self.eng.tick()
        self.commit.assert_not_called()
        self.push.assert_not_called()

    def test_a_stopped_chat_keeps_its_verify_result_out_of_publication(self):
        verifier = Gated()
        self.start_verifying(verifier)
        self.eng.stop(self.tid)
        verifier.release.set()
        self.assertTrue(self.wake.wait(WAIT))
        self.eng.tick()
        self.assertEqual(self.thread()["state"], "stopped")
        self.assertIsNone(self.eng.verifications.poll(self.trusted, self.aid))  # the result was dropped
        self.commit.assert_not_called()
        self.eng.delete(self.tid)
        self.assertIsNone(self.store.thread(self.tid))


class BeadBackgroundTests(BeadFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.wake = threading.Event()
        self.eng = engine.Engine(self.store, CFG_BEADS, self.git, self.cap, workspace_root=self.root,
                                 token="T", mirror=self.mirror, beads=True, wake=self.wake,
                                 background_verify=True)

    def test_a_bead_is_committed_once_its_background_verify_passes(self):
        released = threading.Event()
        self.verify.side_effect = lambda *a, **k: released.wait(WAIT) and run_unittests(*a, **k)
        attempt = self.run_bead({"calc.py": CALC, "tests/test_calc.py": TEST_CALC})
        thread = self.thread()
        self.assertEqual((thread["state"], thread["reason"], thread["bead_seq"]),
                         ("publishing", engine.VERIFYING, 1))
        self.step()  # still verifying: nothing re-imported or committed
        self.assertEqual(self.import_candidate.call_count, 1)
        self.assertEqual(self.subjects(), ["initial"])
        released.set()
        self.assertTrue(self.wake.wait(WAIT))
        self.step()
        thread = self.thread()
        self.assertEqual((thread["state"], thread["bead_seq"]), ("queued", 2))
        self.assertEqual(self.subjects(), [f"Core (fleet {self.tid}, bead 1/2)", "initial"])
        self.assertEqual(self.store.attempt(attempt["id"])["commit_sha"],
                         self.store.plan(self.tid, 0)[0]["commit_sha"])


if __name__ == "__main__":
    unittest.main()
