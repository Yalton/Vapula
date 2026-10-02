"""Regression tests for the independent Gitea watchdog alert lifecycle."""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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


if __name__ == "__main__":
    unittest.main()
