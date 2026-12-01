"""The launch contract shared by the scanner and Vapula."""

from __future__ import annotations

import json
import sys
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from settings_fixture import tier_engine, tier_models
from fleet import isolation, launch
from fleet.settings import ResolvedEngine


class LaunchTests(unittest.TestCase):
    def test_frontier_must_be_resolved_first(self):
        with patch("fleet.broker_client.register") as register:
            with self.assertRaises(RuntimeError):
                launch.start("/w", "x", "frontier", settings={}, name="fleet-direct-0123456789abcdef")
        register.assert_not_called()

    def test_a_launch_without_an_agent_engine_is_refused_before_anything_runs(self):
        with patch("fleet.broker_client.register") as register, patch("fleet.opencode_worker.start") as opencode, \
                patch("fleet.claude_worker.start") as claude:
            for tier in ("local", "codex", "claude"):
                with self.subTest(tier=tier), self.assertRaisesRegex(launch.MissingAgentEngine, "without an agent"):
                    launch.start("/w", "p", tier, settings={}, name="fleet-direct-0123456789abcdef")
        register.assert_not_called()
        opencode.assert_not_called()
        claude.assert_not_called()

    def test_local_start_mints_no_grant_and_runs_opencode(self):
        worker = isolation.Worker("fleet-direct-0123456789abcdef", "http://e", "k", "c", isolation.OPENCODE)
        for tier in ("local", "nonsense"):
            with self.subTest(tier=tier), \
                 patch("fleet.opencode_worker.start", return_value=worker) as start, \
                 patch("fleet.broker_client.register") as register:
                got, token = launch.start("/w", "p", tier, settings={}, name=worker.container, engine=tier_engine(tier))
            register.assert_not_called()
            self.assertEqual((got, token), (worker, ""))
            start.assert_called_once_with("/w", "p", name=worker.container, **tier_models(tier))

    def test_claude_start_runs_claude_code_with_its_grant(self):
        worker = isolation.Worker("fleet-direct-0123456789abcdef", "docker:logs", "none", "c",
                                  isolation.CLAUDE_CODE)
        settings = {"broker_budget": 10, "broker_deadline_seconds": 60}
        with patch("fleet.broker_client.register", return_value="tok") as register, \
             patch("fleet.claude_worker.start", return_value=worker) as start, \
             patch("fleet.opencode_worker.start") as opencode:
            got, token = launch.start("/w", "p", "claude", settings=settings, name=worker.container, engine=tier_engine("claude"))
        register.assert_called_once_with(worker.container, "claude", 10, 60)
        start.assert_called_once_with("/w", "p", name=worker.container, token="tok", **tier_models("claude"))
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
                             read_only=True, writable=[".fleet-plan.json"], engine=tier_engine(tier))
        self.assertEqual(opencode.call_args_list[0].kwargs, {"name": local.container, **tier_models("local"), **limits})
        self.assertEqual(opencode.call_args_list[1].kwargs,
                         {"name": local.container, "provider": "codex", "token": "tok", **tier_models("codex"), **limits})
        self.assertEqual(claude.call_args.kwargs, {"name": local.container, "token": "tok", **tier_models("claude"),
                                                   **limits})

    def test_writable_files_need_read_only_and_plain_names(self):
        with patch("fleet.opencode_worker.start") as start:
            with self.assertRaises(ValueError):
                launch.start("/w", "p", "local", settings={}, name="fleet-direct-0123456789abcdef",
                             writable=(".fleet-plan.json",), engine=tier_engine("local"))
            for bad in ("sub/plan.json", "*", "../x", "..", "/etc/passwd", "a b", ""):
                with self.subTest(name=bad), self.assertRaises(ValueError):
                    launch.start("/w", "p", "local", settings={}, name="fleet-direct-0123456789abcdef",
                                 read_only=True, writable=(bad,), engine=tier_engine("local"))
        start.assert_not_called()

    def test_failed_start_revokes_and_redacts_token(self):
        settings = {"broker_budget": 10, "broker_deadline_seconds": 60}
        with patch("fleet.broker_client.register", return_value="secret-tok"), \
             patch("fleet.broker_client.revoke") as revoke, \
             patch("fleet.opencode_worker.start", side_effect=RuntimeError("argv secret-tok")):
            with self.assertRaises(RuntimeError) as caught:
                launch.start("/w", "p", "codex", settings=settings, name="fleet-direct-0123456789abcdef", engine=tier_engine("codex"))
        revoke.assert_called_once_with("fleet-direct-0123456789abcdef")
        self.assertNotIn("secret-tok", str(caught.exception))

    def test_a_team_token_reaches_every_runtime_and_other_launches_get_none(self):
        local = isolation.Worker("fleet-direct-0123456789abcdef", "http://e", "k", "c", isolation.OPENCODE)
        settings = {"broker_budget": 10, "broker_deadline_seconds": 60}
        with patch("fleet.opencode_worker.start", return_value=local) as opencode, \
             patch("fleet.claude_worker.start", return_value=local) as claude, \
             patch("fleet.broker_client.register", return_value="tok"):
            for tier in ("local", "codex", "claude"):
                launch.start("/w", "p", tier, settings=settings, name=local.container, team_token="team-secret", engine=tier_engine(tier))
            launch.start("/w", "p", "claude", settings=settings, name=local.container, engine=tier_engine("claude"))
        self.assertEqual([c.kwargs["team_token"] for c in opencode.call_args_list], ["team-secret"] * 2)
        self.assertEqual(claude.call_args_list[0].kwargs["team_token"], "team-secret")
        self.assertNotIn("team_token", claude.call_args_list[1].kwargs)

    def test_a_failed_start_redacts_the_team_token(self):
        settings = {"broker_budget": 10, "broker_deadline_seconds": 60}
        for tier in ("local", "codex"):
            with self.subTest(tier=tier), \
                 patch("fleet.broker_client.register", return_value="grant-tok"), \
                 patch("fleet.broker_client.revoke"), \
                 patch("fleet.opencode_worker.start", side_effect=RuntimeError("argv team-secret grant-tok")):
                with self.assertRaises(RuntimeError) as caught:
                    launch.start("/w", "p", tier, settings=settings, name="fleet-direct-0123456789abcdef",
                                 team_token="team-secret", engine=tier_engine(tier))
            self.assertNotIn("team-secret", str(caught.exception))
            if tier == "codex":  # a local worker has no grant to leak
                self.assertNotIn("grant-tok", str(caught.exception))

    def test_the_config_builders_accept_a_team_token(self):
        from fleet import claude_worker, opencode_worker
        with_token = opencode_worker.config("codex", "tok", team_token="team-secret")
        self.assertEqual(with_token, opencode_worker.config("codex", "tok"))
        self.assertNotIn("team-secret", with_token[0])
        args, env = claude_worker.launch_args("fleet-direct-0123456789abcdef", Path("/w"), "p", "tok", "s",
                                              team_token="team-secret")
        self.assertNotIn("team-secret", " ".join(args) + json.dumps(env))

    def test_stop_and_revoke_revokes_even_when_stop_fails(self):
        with patch("fleet.isolation.stop_worker", side_effect=RuntimeError("stuck")), \
             patch("fleet.broker_client.revoke", return_value={"requests": 1}) as revoke:
            with self.assertRaises(launch.StopFailed) as caught:
                launch.stop_and_revoke("fleet-direct-0123456789abcdef")
        revoke.assert_called_once()
        self.assertIsInstance(caught.exception, RuntimeError)
        self.assertEqual(caught.exception.spent, {"requests": 1})
        self.assertEqual(str(caught.exception), "stuck")

    def test_docker_timeout_still_revokes_grant_and_keeps_cleanup_pending(self):
        with patch("fleet.isolation.stop_worker", side_effect=subprocess.TimeoutExpired("docker rm", 20)), \
             patch("fleet.broker_client.revoke", return_value={"requests": 1}) as revoke:
            with self.assertRaises(launch.StopFailed):
                launch.stop_and_revoke("fleet-direct-0123456789abcdef")
        revoke.assert_called_once_with("fleet-direct-0123456789abcdef")

    def test_stop_and_revoke_uses_the_given_stop(self):
        stop = patch("fleet.broker_client.revoke", return_value={})
        with stop, patch("fleet.isolation.stop_worker") as default:
            from unittest.mock import Mock
            custom = Mock()
            self.assertIsNone(launch.stop_and_revoke("c", stop=custom))
        custom.assert_called_once_with("c")
        default.assert_not_called()

    def test_strict_stop_reports_failed_revocation_after_worker_stops(self):
        with patch("fleet.broker_client.revoke", side_effect=RuntimeError("broker down")), \
             patch("fleet.isolation.stop_worker") as stopped:
            with self.assertRaisesRegex(RuntimeError, "could not revoke"):
                launch.stop_and_revoke("c", require_revoke=True)
        stopped.assert_called_once_with("c")

    def test_direct_names_are_invisible_to_the_scanner_listing(self):
        name = isolation.new_direct_name()
        self.assertRegex(name, r"^fleet-direct-[0-9a-f]{16}$")
        with patch("fleet.isolation._run") as run:
            run.return_value.stdout = ""
            isolation.running_workers()
        self.assertIn("name=^fleet-worker-", run.call_args.args[0])



    def test_an_engine_passes_its_model_and_local_endpoint(self):
        worker = isolation.Worker("fleet-direct-0123456789abcdef", "http://e", "k", "c", isolation.OPENCODE)
        engine = ResolvedEngine("opencode", "local", "test-coder-model:30b", "http://hosta:11434/v1")
        with patch("fleet.opencode_worker.start", return_value=worker) as start:
            launch.start("/w", "p", "local", settings={}, name=worker.container, engine=engine)
        start.assert_called_once_with("/w", "p", name=worker.container, model="test-coder-model:30b",
                                      base_url="http://hosta:11434/v1")

    def test_the_retired_small_tier_launches_on_the_local_engine_without_a_grant(self):
        worker = isolation.Worker("fleet-worker-0123456789abcdef", "http://e", "k", "c", isolation.OPENCODE)
        engine = ResolvedEngine("opencode", "local", "test-alt-model", "http://192.168.1.174:8080/v1")
        with patch("fleet.broker_client.register") as register, \
             patch("fleet.opencode_worker.start", return_value=worker) as start:
            self.assertEqual(launch.start("/w", "p", "local-small", settings={}, name=worker.container,
                                          engine=engine), (worker, ""))
        register.assert_not_called()
        start.assert_called_once_with("/w", "p", name=worker.container, model="test-alt-model",
                                      base_url="http://192.168.1.174:8080/v1")

    def test_a_local_launch_refuses_a_frontier_engine(self):
        codex = ResolvedEngine("opencode", "codex", "gpt-5.6-terra")
        with patch("fleet.opencode_worker.start") as start, self.assertRaises(ValueError):
            launch.start("/w", "p", "local", settings={}, name="fleet-worker-0123456789abcdef", engine=codex)
        start.assert_not_called()

    def test_a_frontier_engine_passes_only_its_model(self):
        settings = {"broker_budget": 10, "broker_deadline_seconds": 60}
        claude = isolation.Worker("fleet-direct-0123456789abcdef", "docker:logs", "none", "c",
                                  isolation.CLAUDE_CODE)
        with patch("fleet.broker_client.register", return_value="tok"), \
             patch("fleet.claude_worker.start", return_value=claude) as start:
            launch.start("/w", "p", "claude", settings=settings, name=claude.container,
                         engine=ResolvedEngine("claude-code", "claude", "sonnet"))
        start.assert_called_once_with("/w", "p", name=claude.container, token="tok", model="sonnet")
        codex = isolation.Worker(claude.container, "http://e", "k", "c", isolation.OPENCODE)
        with patch("fleet.broker_client.register", return_value="tok"), \
             patch("fleet.opencode_worker.start", return_value=codex) as start:
            launch.start("/w", "p", "codex", settings=settings, name=codex.container,
                         engine=ResolvedEngine("opencode", "codex", "gpt-6"))
        start.assert_called_once_with("/w", "p", name=codex.container, provider="codex", token="tok",
                                      model="gpt-6")

    def test_an_engine_for_another_provider_is_refused_before_a_grant(self):
        with patch("fleet.broker_client.register") as register, \
             patch("fleet.claude_worker.start") as start, self.assertRaises(ValueError):
            launch.start("/w", "p", "claude", settings={"broker_budget": 1, "broker_deadline_seconds": 1},
                         name="fleet-direct-0123456789abcdef",
                         engine=ResolvedEngine("opencode", "codex", "gpt-6"))
        register.assert_not_called()
        start.assert_not_called()

    def test_launched_model_names_the_engine_and_never_a_default(self):
        for tier in ("local", "claude", "codex"):
            with self.subTest(tier=tier), self.assertRaisesRegex(launch.MissingAgentEngine, "without an agent"):
                launch.launched_model(tier, None)
        self.assertEqual(launch.launched_model("local", ResolvedEngine("opencode", "local", "m", "http://h/v1")),
                         "m")
        with self.assertRaisesRegex(RuntimeError, "must be resolved to a provider"):
            launch.launched_model("frontier", tier_engine("claude"))


if __name__ == "__main__":
    unittest.main()
