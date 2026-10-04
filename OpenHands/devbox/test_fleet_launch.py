"""The launch contract shared by the scanner and the messenger."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import isolation, launch


class LaunchTests(unittest.TestCase):
    def test_local_payload_uses_opencode_on_the_local_model(self):
        payload = launch.worker_payload("do it", "local", None, 100)
        settings = payload["agent_settings"]
        self.assertEqual((settings["agent_kind"], settings["acp_server"]), ("acp", "opencode"))
        self.assertEqual(settings["acp_command"], ["opencode", "acp"])
        self.assertEqual(settings["acp_model"], launch.OPENCODE_MODEL)
        self.assertEqual(payload["initial_message"]["content"][0]["text"], "do it")

    def test_frontier_must_be_resolved_first(self):
        with self.assertRaises(RuntimeError):
            launch.worker_payload("x", "frontier", None, 10)

    def test_local_start_mints_no_grant(self):
        worker = isolation.Worker("fleet-direct-0123456789abcdef", "http://e", "k", "c")
        with patch("fleet.isolation.start_worker", return_value=worker) as start, \
             patch("fleet.broker_client.register") as register:
            got, token = launch.start("/w", "p", "local", used=None, max_iterations=5,
                                      settings={}, name=worker.container)
        register.assert_not_called()
        self.assertEqual((got, token), (worker, ""))
        self.assertEqual(start.call_args.kwargs["name"], worker.container)

    def test_claude_start_passes_broker_env_and_returns_token(self):
        worker = isolation.Worker("fleet-direct-0123456789abcdef", "http://e", "k", "c")
        settings = {"broker_budget": 10, "broker_deadline_seconds": 60}
        with patch("fleet.broker_client.register", return_value="tok") as register, \
             patch("fleet.isolation.start_worker", return_value=worker) as start:
            got, token = launch.start("/w", "p", "claude", used={}, max_iterations=5,
                                      settings=settings, name=worker.container)
        register.assert_called_once_with(worker.container, "claude", 10, 60)
        self.assertEqual(start.call_args.kwargs["env"]["ANTHROPIC_AUTH_TOKEN"], "tok")
        self.assertEqual(token, "tok")

    def test_failed_start_revokes_and_redacts_token(self):
        settings = {"broker_budget": 10, "broker_deadline_seconds": 60}
        with patch("fleet.broker_client.register", return_value="secret-tok"), \
             patch("fleet.broker_client.revoke") as revoke, \
             patch("fleet.isolation.start_worker", side_effect=RuntimeError("argv secret-tok")):
            with self.assertRaises(RuntimeError) as caught:
                launch.start("/w", "p", "codex", used={}, max_iterations=5,
                             settings=settings, name="fleet-direct-0123456789abcdef")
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
