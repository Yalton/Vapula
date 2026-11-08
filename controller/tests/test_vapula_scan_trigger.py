"""vapula/scan_trigger.py: the owner's change starts a fleet scan now (vap-4l0m)."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from vapula import scan_trigger  # noqa: E402

SERVICE, TIMER = scan_trigger.SERVICE, scan_trigger.TIMER


class FakeSystemd:
    """`systemctl --user` for one timer and one oneshot service. A started scan reads as
    activating for *runs* polls, then inactive; *busy* polls of an already running scan first."""

    def __init__(self, timer="active", busy=0, runs=2):
        self.timer, self.busy, self.runs = timer, busy, runs
        self.left = busy
        self.starts = 0
        self.on_poll = None

    def __call__(self, argv, **kwargs):
        verb, unit = argv[2], argv[-1]
        if verb == "start":
            self.starts += 1
            self.left = self.runs
            return SimpleNamespace(returncode=0, stdout="")
        if unit == TIMER:
            return SimpleNamespace(returncode=0, stdout=self.timer + "\n")
        if self.on_poll:
            self.on_poll()
        if self.left > 0:
            self.left -= 1
            return SimpleNamespace(returncode=0, stdout="activating\n")
        return SimpleNamespace(returncode=3, stdout="inactive\n")


class ScanTriggerTests(unittest.TestCase):
    def trigger(self, systemd, *, run_now=True):
        self.pending = []
        clock = iter(range(0, 10**6, 1))
        # Never the host's real state directory.
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.request_file = Path(state.name) / "agent-fleet" / scan_trigger.FULL_SWEEP_REQUEST
        return scan_trigger.ScanTrigger(
            run=systemd, sleep=lambda _s: None, clock=lambda: next(clock),
            start_thread=(lambda work: work()) if run_now else self.pending.append,
            full_request=lambda: self.request_file)

    def test_an_owner_change_asks_for_a_full_sweep_and_a_worker_exit_does_not(self):
        # vap-emhw.3: the scan it starts sweeps every repository only when asked to.
        trigger = self.trigger(FakeSystemd())
        with patch("builtins.print"):
            trigger.request("worker fleet-worker-1 exited", full=False)
            self.assertFalse(self.request_file.exists())
            trigger.request("hand-off")
        self.assertTrue(self.request_file.exists())

    def test_the_request_file_is_the_scanners(self):
        with patch.dict("os.environ", {"FLEET_STATE_DIR": "/s"}):
            self.assertEqual(scan_trigger.full_sweep_request_path(), Path("/s/full-sweep-requested"))

    def test_a_request_starts_one_scan_and_waits_for_it(self):
        systemd = FakeSystemd()
        trigger = self.trigger(systemd)
        with patch("builtins.print"):
            self.assertEqual(trigger.request("hand-off"), "starting")
        self.assertEqual(systemd.starts, 1)
        self.assertEqual(trigger.status(), "")

    def test_requests_while_one_is_served_make_exactly_one_more_scan(self):
        systemd = FakeSystemd(runs=3)
        trigger = self.trigger(systemd, run_now=False)
        with patch("builtins.print"):
            trigger.request("hand-off")
            # Repeated clicks while the first scan runs coalesce into one follow-up.
            asked = []
            systemd.on_poll = lambda: asked.append(trigger.request("click")) if len(asked) < 3 else None
            self.pending.pop()()
        self.assertEqual(systemd.starts, 2)
        self.assertEqual(asked, ["starting"] * 3)
        self.assertEqual(trigger.status(), "")

    def test_a_running_scan_is_waited_for_then_one_follows(self):
        systemd = FakeSystemd(busy=2)
        trigger = self.trigger(systemd, run_now=False)
        seen = []
        with patch("builtins.print"):
            trigger.request("pin")
            systemd.on_poll = lambda: seen.append(trigger.status())
            self.pending.pop()()
        self.assertIn("queued", seen)
        self.assertEqual(systemd.starts, 1)  # after the running one ended, never joining it

    def test_a_stopped_timer_starts_nothing(self):
        # A deploy in progress, or the operator paused the fleet.
        systemd = FakeSystemd(timer="inactive")
        trigger = self.trigger(systemd)
        with patch("builtins.print") as said:
            trigger.request("hand-off")
        self.assertEqual(systemd.starts, 0)
        self.assertIn("not active", " ".join(str(c.args[0]) for c in said.call_args_list))
        self.assertEqual(trigger.status(), "")

    def test_a_deploy_beginning_while_queued_starts_nothing(self):
        systemd = FakeSystemd(busy=1)

        def deploy_begins():
            systemd.timer = "inactive"
        systemd.on_poll = deploy_begins
        trigger = self.trigger(systemd)
        with patch("builtins.print"):
            trigger.request("hand-off")
        self.assertEqual(systemd.starts, 0)

    def test_no_systemctl_leaves_the_scan_to_the_timer(self):
        def missing(argv, **kwargs):
            raise FileNotFoundError("systemctl")
        trigger = self.trigger(missing)
        with patch("builtins.print"):
            trigger.request("hand-off")
        self.assertEqual(trigger.status(), "")
        # And the next request is served again, not left busy.
        systemd = FakeSystemd()
        trigger._run = systemd
        with patch("builtins.print"):
            trigger.request("again")
        self.assertEqual(systemd.starts, 1)

    def test_a_failed_start_frees_the_trigger(self):
        def refuse(argv, **kwargs):
            if argv[2] == "start":
                raise subprocess.CalledProcessError(1, argv)
            return SimpleNamespace(returncode=0, stdout="active\n" if argv[-1] == TIMER else "inactive\n")
        trigger = self.trigger(refuse)
        with patch("builtins.print"):
            trigger.request("hand-off")
        self.assertEqual(trigger.status(), "")
        self.assertFalse(trigger._busy)

    def test_the_commands_are_the_user_units(self):
        calls = []
        systemd = FakeSystemd()

        def record(argv, **kwargs):
            calls.append(argv)
            return systemd(argv, **kwargs)
        with patch("builtins.print"):
            self.trigger(record).request("hand-off")
        self.assertIn(["systemctl", "--user", "is-active", TIMER], calls)
        self.assertIn(["systemctl", "--user", "start", "--no-block", SERVICE], calls)


if __name__ == "__main__":
    unittest.main()
