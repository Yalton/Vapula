"""vap-emhw.2: a scan starts as soon as a fleet worker container exits."""

from __future__ import annotations

import io
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vapula import container_exits, scan_trigger  # noqa: E402


class FakeEvents:
    def __init__(self, lines, code=0):
        self.stdout = io.StringIO("".join(f"{line}\n" for line in lines))
        self.code = code
        self.args = None

    def __call__(self, args, **kwargs):
        self.args = args
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def wait(self):
        return self.code


class ContainerExitTests(unittest.TestCase):
    def test_only_worker_exits_ask_for_a_scan(self):
        events = FakeEvents(["fleet-worker-0123456789abcdef", "fleet-direct-0123456789abcdef",
                             "fleet-search-mcp-1", "verifier-abc", "", "fleet-worker-fedcba9876543210"])
        trigger = MagicMock()
        self.assertEqual(container_exits.watch_once(trigger, popen=events), 0)
        self.assertEqual([c.args[0] for c in trigger.request.call_args_list],
                         ["worker fleet-worker-0123456789abcdef exited",
                          "worker fleet-worker-fedcba9876543210 exited"])
        # A light pass is enough to move the finished bead on (vap-emhw.3).
        self.assertTrue(all(c.kwargs == {"full": False} for c in trigger.request.call_args_list))
        self.assertEqual(events.args[1:], container_exits.COMMAND)
        self.assertIn("event=die", events.args)

    def test_a_burst_of_exits_during_a_scan_runs_exactly_one_more_scan(self):
        # The watcher asks once per exit; ScanTrigger coalesces them.
        started = []
        trigger = scan_trigger.ScanTrigger(start_thread=started.append,
                                           full_request=lambda: self.fail("a worker exit asked for a full sweep"))
        events = FakeEvents([f"fleet-worker-{n:016x}" for n in range(5)])
        with patch("sys.stderr", io.StringIO()):
            container_exits.watch_once(trigger, popen=events)
        self.assertEqual(len(started), 1)  # one serving thread; later requests only set "again"
        self.assertTrue(trigger._again)

    def test_docker_that_cannot_be_watched_is_retried_not_fatal(self):
        trigger = MagicMock()
        with patch("sys.stderr", io.StringIO()) as err:
            container_exits.watch(trigger, popen=MagicMock(side_effect=FileNotFoundError("docker")),
                                  sleep=lambda s: None, forever=False)
        self.assertIn("cannot watch worker exits", err.getvalue())
        trigger.request.assert_not_called()

    def test_an_ended_stream_is_said_and_watched_again(self):
        with patch("sys.stderr", io.StringIO()) as err:
            container_exits.watch(MagicMock(), popen=FakeEvents([], code=1), sleep=lambda s: None,
                                  forever=False)
        self.assertIn("docker events ended (1)", err.getvalue())


if __name__ == "__main__":
    unittest.main()
