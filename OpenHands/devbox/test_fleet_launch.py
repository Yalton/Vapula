"""The launch contract shared by the scanner and the messenger."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import isolation, launch


class LaunchTests(unittest.TestCase):
    def test_frontier_must_be_resolved_first(self):
        with patch("fleet.broker_client.register") as register:
            with self.assertRaises(RuntimeError):
                launch.start("/w", "x", "frontier", settings={}, name="fleet-direct-0123456789abcdef")
        register.assert_not_called()

    def test_local_start_mints_no_grant_and_runs_opencode(self):
        worker = isolation.Worker("fleet-direct-0123456789abcdef", "http://e", "k", "c", isolation.OPENCODE)
        for tier in ("local", "nonsense"):
            with self.subTest(tier=tier), \
                 patch("fleet.opencode_worker.start", return_value=worker) as start, \
                 patch("fleet.broker_client.register") as register:
                got, token = launch.start("/w", "p", tier, settings={}, name=worker.container)
            register.assert_not_called()
            self.assertEqual((got, token), (worker, ""))
            start.assert_called_once_with("/w", "p", name=worker.container)

    def test_claude_start_runs_claude_code_with_its_grant(self):
        worker = isolation.Worker("fleet-direct-0123456789abcdef", "docker:logs", "none", "c",
                                  isolation.CLAUDE_CODE)
        settings = {"broker_budget": 10, "broker_deadline_seconds": 60}
        with patch("fleet.broker_client.register", return_value="tok") as register, \
             patch("fleet.claude_worker.start", return_value=worker) as start, \
             patch("fleet.opencode_worker.start") as opencode:
            got, token = launch.start("/w", "p", "claude", settings=settings, name=worker.container)
        register.assert_called_once_with(worker.container, "claude", 10, 60)
        start.assert_called_once_with("/w", "p", name=worker.container, token="tok")
        opencode.assert_not_called()
        self.assertEqual((got, token), (worker, "tok"))

    def test_read_only_launch_reaches_every_runtime_and_worker_launches_do_not(self):
        local = isolation.Worker("fleet-direct-0123456789abcdef", "http://e", "k", "c", isolation.OPENCODE)
        settings = {"broker_budget": 10, "broker_deadline_seconds": 60}
        limits = {"read_only": True, "writable": (".fleet-plan.json",)}
        with patch("fleet.opencode_worker.start", return_value=local) as opencode, \
             patch("fleet.claude_worker.start", return_value=local) as claude, \
             patch("fleet.broker_client.register", return_value="tok"):
            for tier in ("local", "codex", "claude"):
                launch.start("/w", "p", tier, settings=settings, name=local.container,
                             read_only=True, writable=[".fleet-plan.json"])
        self.assertEqual(opencode.call_args_list[0].kwargs, {"name": local.container, **limits})
        self.assertEqual(opencode.call_args_list[1].kwargs,
                         {"name": local.container, "provider": "codex", "token": "tok", **limits})
        self.assertEqual(claude.call_args.kwargs, {"name": local.container, "token": "tok", **limits})

    def test_writable_files_need_read_only_and_plain_names(self):
        with patch("fleet.opencode_worker.start") as start:
            with self.assertRaises(ValueError):
                launch.start("/w", "p", "local", settings={}, name="fleet-direct-0123456789abcdef",
                             writable=(".fleet-plan.json",))
            for bad in ("sub/plan.json", "*", "../x", "..", "/etc/passwd", "a b", ""):
                with self.subTest(name=bad), self.assertRaises(ValueError):
                    launch.start("/w", "p", "local", settings={}, name="fleet-direct-0123456789abcdef",
                                 read_only=True, writable=(bad,))
        start.assert_not_called()

    def test_failed_start_revokes_and_redacts_token(self):
        settings = {"broker_budget": 10, "broker_deadline_seconds": 60}
        with patch("fleet.broker_client.register", return_value="secret-tok"), \
             patch("fleet.broker_client.revoke") as revoke, \
             patch("fleet.opencode_worker.start", side_effect=RuntimeError("argv secret-tok")):
            with self.assertRaises(RuntimeError) as caught:
                launch.start("/w", "p", "codex", settings=settings, name="fleet-direct-0123456789abcdef")
        revoke.assert_called_once_with("fleet-direct-0123456789abcdef")
        self.assertNotIn("secret-tok", str(caught.exception))

    def test_stop_and_revoke_revokes_even_when_stop_fails(self):
        with patch("fleet.isolation.stop_worker", side_effect=RuntimeError("stuck")), \
             patch("fleet.broker_client.revoke", return_value={"requests": 1}) as revoke:
            with self.assertRaises(launch.StopFailed) as caught:
                launch.stop_and_revoke("fleet-direct-0123456789abcdef")
        revoke.assert_called_once()
        self.assertIsInstance(caught.exception, RuntimeError)
        self.assertEqual(caught.exception.spent, {"requests": 1})
        self.assertEqual(str(caught.exception), "stuck")

    def test_stop_and_revoke_uses_the_given_stop(self):
        stop = patch("fleet.broker_client.revoke", return_value={})
        with stop, patch("fleet.isolation.stop_worker") as default:
            from unittest.mock import Mock
            custom = Mock()
            self.assertIsNone(launch.stop_and_revoke("c", stop=custom))
        custom.assert_called_once_with("c")
        default.assert_not_called()

    def test_direct_names_are_invisible_to_the_scanner_listing(self):
        name = isolation.new_direct_name()
        self.assertRegex(name, r"^fleet-direct-[0-9a-f]{16}$")
        with patch("fleet.isolation._run") as run:
            run.return_value.stdout = ""
            isolation.running_workers()
        self.assertIn("name=^fleet-worker-", run.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
