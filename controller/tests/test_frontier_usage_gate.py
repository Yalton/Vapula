"""Focused scanner integration checks for the direct usage gate."""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
SPEC = importlib.util.spec_from_file_location("frontier_scan", ROOT / "agent-fleet-scan.py")
scan = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(scan)

import settings_fixture  # noqa: E402
# Every launch runs an agent's engine, as on devhost: the scan starts with the sample settings' agents.
scan.FLEET_SETTINGS = scan.fleet_settings.validate(settings_fixture.sample())


class ScannerUsageGateTests(unittest.TestCase):
    def test_provider_usage_asks_the_broker_and_prints_summary(self):
        snapshot = {"claude": {"five_hour": 12.0, "seven_day": 41.0}, "codex": None}
        status = {"claude": {"state": "ok", "window": snapshot["claude"], "detail": ""},
                  "codex": {"state": "ok", "window": None, "detail": ""}}
        lines = []
        with patch.object(scan.broker_client, "status", return_value=status) as broker, patch("builtins.print", side_effect=lambda *parts, **kwargs: lines.append(" ".join(map(str, parts)))):
            self.assertEqual(scan.provider_usage(), snapshot)
        broker.assert_called_once_with()
        self.assertEqual(lines, ["usage: claude 5h 12% / 7d 41%; codex unknown"])

    def test_frontier_is_terminal_and_provider_selection_is_internal(self):
        self.assertIsNone(scan.next_tier("frontier", ["local", "frontier"]))
        self.assertEqual(scan.next_tier("typo", ["local", "frontier"]), "local")
        self.assertEqual(scan.usage.choose_provider({"claude": {"five_hour": 1, "seven_day": 1}, "codex": None}), "claude")

    def test_ensure_tier_labels_only_creates_missing_labels(self):
        created = []
        def gitea(path, token, method="GET", payload=None):
            if method == "GET": return [{"name": "tier:frontier"}]
            created.append(payload); return {}
        with patch.object(scan, "gitea", side_effect=gitea):
            self.assertEqual(scan.ensure_tier_labels("o/r", "token"), 3)
        self.assertEqual({item["name"] for item in created},
                         {"tier:local", "agent-stuck", "agent-blocked"})

    def test_ensure_tier_labels_never_creates_the_retired_small_label_or_deletes_it(self):
        calls = []
        def gitea(path, token, method="GET", payload=None):
            calls.append((method, payload))
            return [{"name": "tier:local-small"}, {"name": "tier:frontier"}] if method == "GET" else {}
        with patch.object(scan, "gitea", side_effect=gitea), patch("builtins.print"):
            scan.ensure_tier_labels("o/r", "token")
        self.assertEqual({method for method, _ in calls}, {"GET", "POST"})
        self.assertNotIn("tier:local-small", {(payload or {}).get("name") for _, payload in calls})

    def test_frontier_ci_fix_launches_the_resolved_provider_with_a_broker_grant(self):
        pull = {"number": 7, "head": {"ref": "fix/issue-7", "sha": "abc"}, "base": {"ref": "integration"}}
        status = {"statuses": []}
        settings = {"broker_budget": 1000, "broker_deadline_seconds": 60}
        with patch.object(scan, "prepare_worker_workspace", return_value=(None, "abc")), \
                patch.object(scan, "project_settings", return_value=settings), \
                patch.object(scan.broker_client, "register", return_value="grant-token") as register, \
                patch("fleet.claude_worker.start", return_value="worker") as start:
            scan.spawn_ci_fix("o/r", pull, status, "bot", "token", False, tier="frontier", attempt=1,
                              used={"claude": {"five_hour": 1, "seven_day": 1}, "codex": {"five_hour": 1, "seven_day": 50}})
        self.assertEqual(register.call_args.args[1:], ("claude", 1000, 60))
        self.assertEqual(start.call_args.kwargs["token"], "grant-token")
