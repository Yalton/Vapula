"""Regression tests for the independent Gitea watchdog alert lifecycle."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))


SPEC = importlib.util.spec_from_file_location(
    "agent_fleet_watchdog", Path(__file__).with_name("agent-fleet-watchdog.py"))
assert SPEC and SPEC.loader
watchdog = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(watchdog)


class OpsIssueTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        env = patch.dict(os.environ, {"FLEET_STATE_DIR": self.tempdir.name})
        env.start()
        self.addCleanup(env.stop)
        self.issue = None
        self.creates = 0
        self.comments = 0
        self.updates = 0

    def api(self, method, path, _token, payload=None):
        if method == "GET" and "issues?state=all" in path:
            return [self.issue] if self.issue else []
        if method == "GET" and path.endswith("/issues/1"):
            return self.issue
        if method == "POST" and path.endswith("/issues"):
            self.creates += 1
            self.issue = {"number": 1, "state": "open", **payload}
            return self.issue
        if method == "PATCH" and path.endswith("/issues/1"):
            self.updates += 1
            self.issue.update(payload)
            return self.issue
        if method == "POST" and path.endswith("/issues/1/comments"):
            self.comments += 1
            return {"id": self.comments}
        raise AssertionError((method, path))

    def test_one_issue_updates_on_change_and_does_not_spam_unchanged_state(self):
        with patch.object(watchdog, "gitea", side_effect=self.api):
            self.assertIn("created", watchdog.publish("o/ops", "token", ["scanner stale"]))
            self.assertIn("unchanged", watchdog.publish("o/ops", "token", ["scanner stale"]))
            self.assertIn("updated", watchdog.publish("o/ops", "token", []))
            self.assertIn("unchanged", watchdog.publish("o/ops", "token", []))
        self.assertEqual((self.creates, self.updates, self.comments), (1, 1, 1))
        self.assertIn("HEALTHY", self.issue["body"])

    def test_incomplete_issue_search_fails_closed_instead_of_duplicating_alert(self):
        row = {"number": 1, "body": "unrelated"}
        with patch.object(watchdog, "gitea", return_value=[row] * 50) as api:
            with self.assertRaisesRegex(RuntimeError, "pagination repeated"):
                watchdog.publish("o/ops", "token", ["scanner stale"])
        self.assertFalse(any(call.args[0] == "POST" for call in api.call_args_list))

    def test_gitea_outage_leaves_local_fleet_alert(self):
        token_file = Path(self.tempdir.name) / "token"
        token_file.write_text("test-token")
        with patch.dict(os.environ, {"FLEET_OPS_REPO": "o/ops",
                                  "FLEET_GITEA_TOKEN_FILE": str(token_file),
                                  "FLEET_VIEW_REGISTRY": str(Path(self.tempdir.name) / "registry.json")}), \
             patch.object(watchdog.sys, "argv", ["watchdog"]), \
             patch.object(watchdog, "detect", return_value=["scanner stale"]), \
             patch.object(watchdog, "keep_claims", return_value=[]), \
             patch.object(watchdog, "publish", side_effect=TimeoutError("unavailable")):
            with self.assertRaises(TimeoutError):
                watchdog.main()
            self.assertIn("1 problem(s)", watchdog.view_registry.alerts()[-1]["text"])

    def test_detect_names_stalled_roots_and_blocked_descendants(self):
        now = 2_000_000_000
        heartbeat = Path(self.tempdir.name) / "last-successful-scan"
        heartbeat.write_text("healthy")
        os.utime(heartbeat, (now, now))
        rows = [
            {"id": "root", "status": "open", "external_ref": "o/r#1",
             "metadata": {"phase": "stuck"}},
            {"id": "child", "status": "open", "external_ref": "o/r#2",
             "metadata": {"phase": "queued"},
             "dependencies": [{"type": "blocks", "depends_on_id": "root"}]},
            {"id": "stale", "status": "in_progress", "external_ref": "o/r#3",
             "metadata": {"phase": "running", "phase_started_at": "2020-01-01T00:00:00Z"}},
        ]
        with patch.object(watchdog, "systemd_property", side_effect=["active", "success"]), \
             patch.object(watchdog, "bead_rows", side_effect=[rows, []]):
            problems = watchdog.detect(now=now)
        self.assertIn("o/r#1: stuck (needs intervention)", problems)
        self.assertIn("o/r#2: blocked by stalled root", problems)
        self.assertTrue(any("o/r#3: running unchanged" in item for item in problems))


def mirror(bead_id, status="in_progress", source="vap-1", database="vap"):
    metadata = {"repo": "o/r"}
    if source:
        metadata.update(source_bead=source, source_database=database)
    return {"id": bead_id, "status": status, "metadata": metadata}


class KeepClaimsTests(unittest.TestCase):
    """vap-ek2: bd 1.3.0 claims carry a fixed 5-minute lease and a reclaim
    reverts stale ones, so the watchdog (every 5 min) keeps fleet leases fresh."""

    def keep(self, rows, heartbeats=None, reachable=True):
        heartbeat = MagicMock(side_effect=heartbeats or (lambda database, bead_id: True))
        with patch.object(watchdog, "bead_rows", return_value=rows), \
             patch.object(watchdog.server_beads, "reachable", return_value=reachable), \
             patch.object(watchdog.server_beads, "heartbeat", heartbeat):
            problems = watchdog.keep_claims()
        return problems, [call.args for call in heartbeat.call_args_list]

    def test_heartbeats_every_open_bead_mirror_and_nothing_else(self):
        rows = [mirror("m1"), mirror("m2", status="open", source="vap-2"),
                mirror("done", status="closed", source="vap-3"),
                mirror("issue", source=None)]
        problems, calls = self.keep(rows)
        self.assertEqual(problems, [])
        self.assertEqual(calls, [("vap", "vap-1"), ("vap", "vap-2")])

    def test_no_bead_mirrors_means_no_server_contact(self):
        with patch.object(watchdog.server_beads, "reachable") as reachable:
            problems, calls = self.keep([mirror("issue", source=None)])
        self.assertEqual((problems, calls), ([], []))
        reachable.assert_not_called()

    def test_a_lost_claim_is_reported(self):
        problems, _ = self.keep([mirror("m1")], heartbeats=lambda database, bead_id: False)
        self.assertEqual(problems, ["o/r vap-1: fleet no longer holds its beads server claim"])

    def test_one_failing_heartbeat_does_not_stop_the_others(self):
        def flaky(database, bead_id):
            if bead_id == "vap-1":
                raise subprocess.TimeoutExpired("bd", 60)
            return True
        problems, calls = self.keep([mirror("m1"), mirror("m2", source="vap-2")], heartbeats=flaky)
        self.assertEqual(calls, [("vap", "vap-1"), ("vap", "vap-2")])
        self.assertEqual(problems, ["o/r vap-1: beads server heartbeat failed (TimeoutExpired)"])

    def test_an_unreachable_server_is_reported_once(self):
        problems, calls = self.keep([mirror("m1"), mirror("m2", source="vap-2")], reachable=False)
        self.assertEqual(calls, [])
        self.assertEqual(len(problems), 1)
        self.assertIn("2 fleet bead claim(s)", problems[0])

    def test_an_unreadable_queue_is_left_to_detect(self):
        with patch.object(watchdog, "bead_rows", side_effect=OSError("gone")):
            self.assertEqual(watchdog.keep_claims(), [])

    def test_main_keeps_claims_before_publishing_and_reports_lost_ones(self):
        order = []
        with patch.dict(os.environ, {"FLEET_OPS_REPO": "o/ops",
                                     "FLEET_GITEA_TOKEN_FILE": os.devnull}), \
             patch.object(watchdog.sys, "argv", ["watchdog"]), \
             patch.object(watchdog, "detect", return_value=["scanner stale"]), \
             patch.object(watchdog, "keep_claims",
                          side_effect=lambda: order.append("keep") or ["lost claim"]), \
             patch.object(watchdog, "publish",
                          side_effect=lambda repo, token, problems: order.append(problems) or "ok"):
            watchdog.main()
        self.assertEqual(order, ["keep", ["lost claim", "scanner stale"]])

    def test_dry_run_writes_no_heartbeat(self):
        with patch.object(watchdog.sys, "argv", ["watchdog", "--dry-run"]), \
             patch.object(watchdog, "detect", return_value=[]), \
             patch.object(watchdog, "keep_claims") as keep:
            watchdog.main()
        keep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
