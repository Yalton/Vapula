"""Regression tests for the independent Gitea watchdog alert lifecycle."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))


SPEC = importlib.util.spec_from_file_location(
    "agent_fleet_watchdog", Path(__file__).resolve().parents[1] / "agent-fleet-watchdog.py")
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

    def test_a_state_change_comment_lost_after_the_patch_is_posted_on_retry(self):
        """vap-csl3: the PATCH landed, the comment POST timed out, and the
        retry saw the new body, called the issue unchanged, and never posted."""
        failures = [TimeoutError("timed out")]

        def flaky(method, path, token, payload=None):
            if method == "POST" and path.endswith("/comments") and failures:
                raise failures.pop()
            return self.api(method, path, token, payload)

        with patch.object(watchdog, "gitea", side_effect=flaky):
            watchdog.publish("o/ops", "token", ["scanner stale"])
            self.assertIn("updated", watchdog.publish_with_retry(
                "o/ops", "token", [], sleep=MagicMock()))
            self.assertIn("unchanged", watchdog.publish("o/ops", "token", []))
        self.assertEqual((self.updates, self.comments), (1, 1))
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
             patch.object(watchdog, "publish", side_effect=TimeoutError("unavailable")) as publish, \
             patch.object(watchdog.time, "sleep") as sleep:
            with self.assertRaises(TimeoutError):
                watchdog.main()
            self.assertEqual(publish.call_count, 3)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [20, 40])
            self.assertIn("1 problem(s)", watchdog.view_registry.alerts()[-1]["text"])

    def test_repeated_gitea_outage_collapses_into_one_counted_alert(self):
        """vap-76pc: a 40-minute outage alerted every five minutes, one row per run."""
        token_file = Path(self.tempdir.name) / "token"
        token_file.write_text("test-token")
        unreachable = watchdog.urllib.error.URLError(OSError(113, "No route to host"))
        with patch.dict(os.environ, {"FLEET_OPS_REPO": "o/ops",
                                  "FLEET_GITEA_TOKEN_FILE": str(token_file),
                                  "FLEET_VIEW_REGISTRY": str(Path(self.tempdir.name) / "registry.json")}), \
             patch.object(watchdog.sys, "argv", ["watchdog"]), \
             patch.object(watchdog, "detect", return_value=[]), \
             patch.object(watchdog, "keep_claims", return_value=["beads server unreachable"]), \
             patch.object(watchdog, "publish", side_effect=unreachable), \
             patch.object(watchdog.time, "sleep"):
            for _ in range(3):
                with self.assertRaises(watchdog.urllib.error.URLError):
                    watchdog.main()
            alerts = watchdog.view_registry.alerts()
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["count"], 3)
        self.assertEqual(alerts[0]["text"], "Watchdog could not publish to Gitea "
                         "(URLError: [Errno 113] No route to host); 1 problem(s) detected")

    def test_publish_failure_reason_names_only_network_detail(self):
        denied = watchdog.urllib.error.HTTPError("u", 401, "Unauthorized", {}, None)
        self.addCleanup(denied.close)
        self.assertEqual(watchdog.failure_reason(denied), "HTTPError 401")
        self.assertEqual(watchdog.failure_reason(TimeoutError("read timed out")), "TimeoutError: timed out")
        self.assertEqual(watchdog.failure_reason(ValueError("FLEET_OPS_REPO must be set")), "ValueError")

    def test_dropped_or_truncated_connections_count_as_unreachable(self):
        for exc in (ConnectionResetError(104, "Connection reset by peer"),
                    watchdog.http.client.IncompleteRead(b"partial", 100),
                    watchdog.http.client.RemoteDisconnected("closed"),
                    OSError(101, "Network is unreachable"),
                    watchdog.urllib.error.URLError(TimeoutError("timed out")),
                    TimeoutError("read timed out")):
            with self.subTest(exc=type(exc).__name__):
                self.assertTrue(watchdog.unreachable(exc))

    def test_an_http_status_or_a_bug_is_never_retried(self):
        denied = watchdog.urllib.error.HTTPError("u", 502, "Bad Gateway", {}, None)
        self.addCleanup(denied.close)
        for exc in (denied, ValueError("FLEET_OPS_REPO must be set"), RuntimeError("pagination")):
            with self.subTest(exc=type(exc).__name__):
                self.assertFalse(watchdog.unreachable(exc))
        sleep = MagicMock()
        with patch.object(watchdog, "publish", side_effect=denied) as publish:
            with self.assertRaises(watchdog.urllib.error.HTTPError):
                watchdog.publish_with_retry("o/ops", "token", ["x"], sleep=sleep)
        self.assertEqual(publish.call_count, 1)
        sleep.assert_not_called()

    def test_a_reset_connection_is_retried(self):
        sleep = MagicMock()
        with patch.object(watchdog, "publish",
                          side_effect=[ConnectionResetError(104, "reset"), "ok"]) as publish:
            self.assertEqual(watchdog.publish_with_retry("o/ops", "token", ["x"], sleep=sleep), "ok")
        self.assertEqual(publish.call_count, 2)

    def test_publish_retries_an_unreachable_gitea_before_failing(self):
        """vap-ww40: the first run after a reboot timed out before the network was up."""
        timed_out = watchdog.urllib.error.URLError(TimeoutError("timed out"))
        sleep = MagicMock()
        with patch.object(watchdog, "publish", side_effect=[timed_out, timed_out, "ok"]) as publish:
            self.assertEqual(watchdog.publish_with_retry("o/ops", "token", ["x"], sleep=sleep), "ok")
        self.assertEqual(publish.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [20, 40])

    def test_publish_retry_stops_at_the_first_success(self):
        sleep = MagicMock()
        with patch.object(watchdog, "publish", side_effect=[TimeoutError(), "ok"]) as publish:
            self.assertEqual(watchdog.publish_with_retry("o/ops", "token", [], sleep=sleep), "ok")
        self.assertEqual(publish.call_count, 2)
        self.assertEqual(sleep.call_count, 1)

    def test_publish_does_not_retry_an_answer_from_gitea(self):
        denied = watchdog.urllib.error.HTTPError("u", 401, "Unauthorized", {}, None)
        self.addCleanup(denied.close)
        for failure in (denied, ValueError("FLEET_OPS_REPO must be set")):
            with self.subTest(type(failure).__name__):
                sleep = MagicMock()
                with patch.object(watchdog, "publish", side_effect=failure) as publish:
                    with self.assertRaises(type(failure)):
                        watchdog.publish_with_retry("o/ops", "token", [], sleep=sleep)
                self.assertEqual(publish.call_count, 1)
                sleep.assert_not_called()

    def test_publish_retries_fit_inside_the_timer_interval(self):
        # Three attempts that each time out on their first 20-second request.
        attempts = len(watchdog.PUBLISH_RETRY_DELAYS) + 1
        self.assertLess(sum(watchdog.PUBLISH_RETRY_DELAYS) + 20 * attempts, 5 * 60)

    def scan_age_problems(self, age, env=None):
        now = 2_000_000_000
        heartbeat = Path(self.tempdir.name) / "last-successful-scan"
        heartbeat.write_text("healthy")
        os.utime(heartbeat, (now - age, now - age))
        with patch.dict(os.environ, env or {}), \
             patch.object(watchdog, "systemd_property", side_effect=["active", "success"]), \
             patch.object(watchdog, "bead_rows", side_effect=[[], []]):
            return [p for p in watchdog.detect(now=now) if "successful scanner run" in p]

    def test_scan_stale_limit_allows_the_longest_project_verify(self):
        """One scan may run its deadline, two 3600 s project checks, and margins."""
        self.assertEqual(watchdog.project.VERIFY_TIMEOUT_RANGE[1], 3600)
        longest = watchdog.longest_scan_seconds()
        self.assertEqual(longest, 600 + 2 * 3600 + 2 * 300)
        limit = watchdog.scan_stale_seconds()
        self.assertEqual(limit, longest + 2 * watchdog.SCAN_INTERVAL_SECONDS)
        self.assertEqual(limit, 10200)
        self.assertGreater(limit, watchdog.DEFAULT_SCAN_STALE_SECONDS)
        # Past the old fixed 45 minutes, inside a worst-case scan plus a scan gap: no alert.
        self.assertEqual(self.scan_age_problems(longest + watchdog.SCAN_INTERVAL_SECONDS), [])
        self.assertEqual(self.scan_age_problems(limit + 1),
                         [f"No successful scanner run for over {limit // 60} minutes"])

    def live_job(self, deadline_at):
        marker = Path(self.tempdir.name) / watchdog.LIVE_JOB_FILE
        marker.write_text(json.dumps({"started_at": deadline_at - 13000,
                                      "deadline_at": deadline_at, "kind": "proof",
                                      "id": "fleet-9"}))
        self.addCleanup(marker.unlink, missing_ok=True)

    def test_a_scanner_hung_outside_a_live_job_is_stale_at_10200_seconds(self):
        stale = ["No successful scanner run for over 170 minutes"]
        self.assertEqual(self.scan_age_problems(10200), [])
        self.assertEqual(self.scan_age_problems(10201), stale)

    def test_a_live_job_bounds_staleness_by_its_deadline(self):
        now = 2_000_000_000
        self.live_job(now + 3600)  # the job may run another hour
        self.assertEqual(self.scan_age_problems(15000), [])
        self.live_job(now - 2 * watchdog.SCAN_INTERVAL_SECONDS)  # deadline + 1800 is now
        self.assertEqual(self.scan_age_problems(15000), [])

    def test_an_expired_or_unreadable_live_job_marker_is_ignored(self):
        now = 2_000_000_000
        stale = ["No successful scanner run for over 170 minutes"]
        # Left behind by a killed scan: its deadline passed more than 1800 s ago.
        self.live_job(now - 2 * watchdog.SCAN_INTERVAL_SECONDS - 1)
        self.assertEqual(self.scan_age_problems(10201), stale)
        (Path(self.tempdir.name) / watchdog.LIVE_JOB_FILE).write_text("{not json")
        self.assertEqual(self.scan_age_problems(10201), stale)

    def test_the_watchdog_does_not_import_the_live_check(self):
        source = Path(watchdog.__file__).read_text()
        self.assertNotIn("live_check", source)

    def test_a_candidate_awaiting_its_live_check_is_active_work(self):
        self.assertIn("awaiting-live-proof", watchdog.ACTIVE_PHASES)
        self.assertNotIn("awaiting-live-proof", watchdog.BLOCKED_PHASES)

    def test_a_deferred_live_proof_waiting_for_its_retry_is_not_a_stall(self):
        from fleet import maintenance_live
        self.assertEqual(watchdog.BACKOFF_SECONDS, maintenance_live.BACKOFF_SECONDS)
        now = 2_000_000_000
        heartbeat = Path(self.tempdir.name) / "last-successful-scan"
        heartbeat.write_text("healthy")
        os.utime(heartbeat, (now, now))

        def iso(seconds_ago):
            return watchdog.datetime.fromtimestamp(now - seconds_ago, watchdog.timezone.utc).isoformat()

        def problems(**meta):
            rows = [{"id": "held", "status": "in_progress", "external_ref": "o/r#4",
                     "metadata": {"phase": "awaiting-live-proof",
                                  "phase_started_at": iso(10 * 3600), **meta}}]
            with patch.object(watchdog, "systemd_property", side_effect=["active", "success"]), \
                 patch.object(watchdog, "bead_rows", side_effect=[rows, []]):
                return [item for item in watchdog.detect(now=now) if "o/r#4" in item]

        # Deferred twice, three hours ago: it waits four hours for its retry.
        self.assertEqual(problems(live_proof_deferrals=2, live_proof_deferred_at=iso(3 * 3600)), [])
        # Its retry fell due over two hours ago and nothing moved: a stall.
        self.assertTrue(problems(live_proof_deferrals=1, live_proof_deferred_at=iso(4 * 3600)))
        # Never deferred and held for ten hours: a stall too.
        self.assertTrue(problems())

    def test_scan_stale_limit_follows_the_scanner_deadline_setting(self):
        with patch.dict(os.environ, {"FLEET_SCAN_DEADLINE": "800"}):
            os.environ.pop("FLEET_SCAN_STALE_SECONDS", None)
            self.assertEqual(watchdog.scan_deadline_seconds(), 800)
            self.assertEqual(watchdog.longest_scan_seconds(), 800 + 2 * 3600 + 2 * 300)
            self.assertEqual(watchdog.scan_stale_seconds(), 8600 + 2 * 900)
        with patch.dict(os.environ, {}):
            os.environ.pop("FLEET_SCAN_DEADLINE", None)
            self.assertEqual(watchdog.scan_deadline_seconds(), 600)

    def test_scan_stale_setting_still_raises_the_limit(self):
        with patch.dict(os.environ, {"FLEET_SCAN_STALE_SECONDS": "12000"}):
            self.assertEqual(watchdog.scan_stale_seconds(), 12000)
        with patch.dict(os.environ, {"FLEET_SCAN_STALE_SECONDS": "60"}):
            self.assertEqual(watchdog.scan_stale_seconds(),
                             watchdog.longest_scan_seconds() + 2 * watchdog.SCAN_INTERVAL_SECONDS)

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

    def test_no_shared_beads_server_says_so_without_connecting(self):
        with patch.object(watchdog.server_beads, "HOST", ""), \
             patch.object(watchdog.server_beads.socket, "create_connection") as connect, \
             patch.object(watchdog, "bead_rows", return_value=[mirror("m1")]):
            problems = watchdog.keep_claims()
        connect.assert_not_called()
        self.assertEqual(problems, ["No shared beads server (BEADS_SERVER_HOST is empty); "
                                    "1 fleet bead claim(s) not heartbeated"])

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
