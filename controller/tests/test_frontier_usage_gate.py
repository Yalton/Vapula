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
# Every launch runs an agent's engine, as on ctrlhost: the scan starts with the sample settings' agents.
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
        self.assertEqual(register.call_args.args[1:], ("claude", 1000, 7200))  # the agent's 120-minute time limit (vap-4vqk.7)
        self.assertEqual(start.call_args.kwargs["token"], "grant-token")


def _with_antigravity_agent():
    raw = settings_fixture.sample()
    raw["agents"].append({"id": "argon", "name": "Argon", "handle": "argon", "avatar": "",
                          "engine": {"runtime": "antigravity", "provider": "antigravity", "model": "gemini-4-argon"},
                          "modes": ["direct", "tickets"], "archived": False})
    return scan.fleet_settings.validate(raw)


class AntigravityScannerTests(unittest.TestCase):
    """Antigravity reaches tickets only through a pinned agent, under its quota and cap (vap-ysdr)."""

    FREE = {"claude": {"five_hour": 1.0, "seven_day": 1.0}, "codex": {"seven_day": 1.0},
            "antigravity": {"quota": 10.0}}

    def setUp(self):
        patcher = patch.object(scan, "FLEET_SETTINGS", _with_antigravity_agent())
        patcher.start()
        self.addCleanup(patcher.stop)
        self.bead = {"id": "b", "labels": ["agent:argon", "tier:frontier"]}

    def test_a_pinned_bead_runs_on_antigravity_within_its_quota_and_cap(self):
        with patch("fleet.antigravity.running", return_value=0):
            self.assertEqual(scan.launch_tier(self.bead, "frontier", self.FREE), "antigravity")
        with patch("fleet.antigravity.running", return_value=1):
            self.assertIsNone(scan.launch_tier(self.bead, "frontier", self.FREE))
        with patch("fleet.antigravity.running", side_effect=RuntimeError("docker down")), \
                patch("builtins.print"):
            self.assertIsNone(scan.launch_tier(self.bead, "frontier", self.FREE))
        over = {**self.FREE, "antigravity": {"quota": 95.0}}
        with patch("fleet.antigravity.running", return_value=0):
            self.assertIsNone(scan.launch_tier(self.bead, "frontier", over))
            self.assertIsNone(scan.launch_tier(self.bead, "frontier", {**self.FREE, "antigravity": None}))
        self.assertEqual(scan.usage_wait_providers(self.bead), ("antigravity",))

    def test_auto_picks_antigravity_when_other_frontiers_are_full(self):
        full = {"claude": {"five_hour": 99.0, "seven_day": 99.0}, "codex": {"seven_day": 99.0},
                "antigravity": {"quota": 0.0}}
        self.assertEqual(scan.launch_tier({"id": "b", "labels": ["tier:frontier"]}, "frontier", full), "antigravity")
        self.assertEqual(scan.usage_wait_providers({"id": "b", "labels": []}), ("claude", "codex", "antigravity"))
        self.assertEqual(scan.ticket_provider("antigravity"), "frontier")
        self.assertEqual(scan.current_tier({"labels": ["tier:antigravity"]}), "frontier")

    def test_auto_smart_local_fallback_respects_frontier_required_labels(self):
        all_full = {"claude": {"five_hour": 99.0, "seven_day": 99.0}, "codex": {"seven_day": 99.0},
                    "antigravity": {"quota": 99.0}}
        # size:l / frontier_only must wait for frontier reset (returns None).
        self.assertIsNone(scan.launch_tier({"id": "b1", "labels": ["tier:frontier", "size:l"]}, "frontier", all_full))
        self.assertIsNone(scan.launch_tier({"id": "b2", "labels": ["tier:frontier", "frontier_only"]}, "frontier", all_full))
        # Normal S/M unpinned Auto bead falls back to local ($0) when a local ticket agent is configured.
        self.assertEqual(scan.launch_tier({"id": "b3", "labels": ["tier:frontier"]}, "frontier", all_full), "local")

    def test_its_review_tier_is_antigravity(self):
        worker = scan.isolation.Worker("fleet-worker-0123456789abcdef", "docker:logs", "none", "s",
                                       scan.isolation.ANTIGRAVITY)
        self.assertEqual(scan.publication_review_tier({"metadata": {"worker_tier": "frontier"}}, worker, False),
                         "antigravity")
        self.assertEqual(scan.run_provider({"metadata": {"worker_tier": "frontier"}}, worker), "antigravity")


    def test_a_review_of_antigravity_work_runs_on_antigravity_with_the_pin(self):
        # vap-cfs7: Antigravity reviews its own work, under the builder's agent pin.
        import tempfile
        metadata = {"repo": "o/r", "review_tier": "antigravity", "review_workspace": "/t", "review_commit": "c",
                    "review_branch": "b", "review_round": 0}
        bead = {"id": "b", "labels": ["agent:argon", "tier:frontier"], "metadata": metadata}
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(scan, "_head", return_value="c"), \
                patch.object(scan.recovery, "prepare"), \
                patch.object(scan, "Path", side_effect=lambda value: Path(tmp) / Path(value).name), \
                patch.object(scan, "project_settings", return_value={}), \
                patch.object(scan, "set_phase"), \
                patch.object(scan.beads, "set_metadata"), \
                patch.object(scan, "wait_for_ticket_agent", return_value=False), \
                patch.object(scan, "start_isolated") as start:
            used = {"claude": {"five_hour": 1.0, "seven_day": 1.0}, "antigravity": {"quota": 0.0}}
            self.assertEqual(scan._start_publication_worker(bead, "t", "review", "p", 1, used), 1)
        self.assertEqual(start.call_args.args[2], "antigravity")
        self.assertIn("agent:argon", start.call_args.kwargs["bead"]["labels"])
    def test_a_quota_limit_drops_the_brokers_usage_and_capacity_retries(self):
        worker = scan.isolation.Worker("fleet-worker-0123456789abcdef", "docker:logs", "none", "s",
                                       scan.isolation.ANTIGRAVITY)
        quota = [{"type": "error", "error": "AGY_ERROR: individual quota reached"}]
        busy = [{"type": "error", "error": "AGY_ERROR: MODEL_CAPACITY_EXHAUSTED"}]
        for events, limited, forgotten in ((quota, True, True), (busy, True, False)):
            with patch.object(scan.worker_events, "fetch_events", return_value=events), \
                    patch.object(scan.broker_client, "forget_usage") as forget:
                self.assertIs(scan.worker_usage_limited(worker), limited)
            self.assertEqual(forget.called, forgotten)
        claude = scan.isolation.Worker("fleet-worker-0123456789abcdef", "docker:logs", "none", "s",
                                       scan.isolation.CLAUDE_CODE)
        with patch.object(scan.worker_events, "fetch_events", return_value=busy):
            self.assertFalse(scan.worker_usage_limited(claude))

    def test_a_full_provider_cap_reopens_the_bead_without_an_alert(self):
        bead = {"id": "b", "metadata": {"repo": "o/r", "issue": 1}}
        with patch.object(scan.beads, "reopen") as reopen, \
                patch.object(scan.beads, "set_metadata") as stored, \
                patch.object(scan.view_registry, "record_alert") as alert, \
                patch.object(scan.server_beads, "note") as note, patch("sys.stdout"):
            scan.provider_busy(bead, "1 Antigravity worker(s) already running")
        reopen.assert_called_once_with("b")
        stored.assert_not_called()
        alert.assert_not_called()
        note.assert_not_called()
        self.assertTrue(issubclass(scan.launch.ProviderBusy, RuntimeError))

    def test_provider_usage_reports_antigravity_only_when_signed_in(self):
        ok = {"state": "ok", "window": {"five_hour": 1.0, "seven_day": 2.0}, "detail": ""}
        cases = (({"state": "off", "window": None, "detail": "not signed in"}, None, []),
                 ({"state": "ok", "window": {"quota": 40.0}, "detail": ""}, {"quota": 40.0}, []),
                 ({"state": "needs-login", "window": None, "detail": "expired"}, None,
                  ["broker: antigravity needs login (run: scripts/antigravity-login.sh login)"]))
        for report, window, extra in cases:
            lines = []
            with self.subTest(state=report["state"]), \
                    patch.object(scan.broker_client, "status",
                                 return_value={"claude": ok, "codex": ok, "antigravity": report}), \
                    patch("builtins.print", side_effect=lambda *parts, **kw: lines.append(" ".join(map(str, parts)))):
                used = scan.provider_usage()
            self.assertEqual(used.get("antigravity"), window)
            self.assertEqual(lines[:-1], extra)
            self.assertEqual("antigravity" in lines[-1], report["state"] != "off")
