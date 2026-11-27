"""Regression tests for disk-full alert fallback and controller degradation (vap-1800)."""
from __future__ import annotations

import errno
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fleet import view_registry  # noqa: E402
from vapula import __main__ as vapula_main  # noqa: E402
from vapula import http_errors, server  # noqa: E402


class ViewRegistryDiskFullAlertTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.reg = Path(self.tmp.name) / "registry.json"
        self.fb = Path(self.tmp.name) / "tmpfs-alerts.json"
        env = patch.dict(os.environ, {
            "FLEET_VIEW_REGISTRY": str(self.reg),
            "VAPULA_FALLBACK_ALERTS": str(self.fb),
        })
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(view_registry.clear_alerts)

    def test_record_alert_falls_back_to_tmpfs_and_memory_on_enospc(self):
        with patch.object(view_registry, "_update_alerts",
                          side_effect=OSError(errno.ENOSPC, "No space left on device")):
            view_registry.record_alert("Workspace disk usage is 100%", at="2026-11-27T15:00:00+00:00")
            view_registry.record_alert("Workspace disk usage is 100%", at="2026-11-27T15:10:00+00:00")
        self.assertTrue(self.fb.exists())
        listed = view_registry.alerts()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["text"], "Workspace disk usage is 100%")
        self.assertEqual(listed[0]["count"], 2)
        self.assertEqual(listed[0]["first"], "2026-11-27T15:00:00+00:00")
        self.assertEqual(listed[0]["time"], "2026-11-27T15:10:00+00:00")
        self.assertTrue(view_registry.dismiss_alert("Workspace disk usage is 100%", "2026-11-27T15:00:00+00:00"))
        self.assertEqual(view_registry.alerts(), [])

    def test_record_alert_keeps_in_memory_alert_even_when_fallback_file_fails(self):
        with patch.object(view_registry, "_update_alerts",
                          side_effect=OSError(errno.ENOSPC, "No space left on device")), \
             patch.object(view_registry, "_update_alerts_at",
                          side_effect=OSError(errno.ENOSPC, "No space left on device")):
            view_registry.record_alert("Disk completely full", at="2026-11-27T15:00:00+00:00")
        listed = view_registry.alerts()
        self.assertEqual([item["text"] for item in listed], ["Disk completely full"])


class HttpStorageFullDegradationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.reg = Path(self.tmp.name) / "registry.json"
        self.fb = Path(self.tmp.name) / "tmpfs-alerts.json"
        env = patch.dict(os.environ, {
            "FLEET_VIEW_REGISTRY": str(self.reg),
            "VAPULA_FALLBACK_ALERTS": str(self.fb),
        })
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(view_registry.clear_alerts)
        server._STORAGE_FULL_LAST_LOG = 0.0
        server._STORAGE_FULL_SUPPRESSED = 0

    def test_is_storage_full_detects_sqlite_and_enospc(self):
        self.assertTrue(http_errors.is_storage_full(sqlite3.OperationalError("database or disk is full")))
        self.assertTrue(http_errors.is_storage_full(sqlite3.OperationalError("disk I/O error")))
        self.assertTrue(http_errors.is_storage_full(OSError(errno.ENOSPC, "No space left on device")))
        self.assertFalse(http_errors.is_storage_full(sqlite3.OperationalError("database is locked")))
        self.assertFalse(http_errors.is_storage_full(ValueError("boom")))

    def test_serve_returns_503_with_retry_after_and_rate_limits_logs(self):
        class FakeApp:
            exposure = "local"
            def browser_proxy_refusal(self, path, headers):
                return None
            def precheck(self, method, path, headers):
                return None
            def handle(self, method, path, headers, body, connected=None):
                raise sqlite3.OperationalError("database or disk is full")

        ready = threading.Event()
        holder = {}

        def on_ready(httpd):
            holder["httpd"] = httpd
            ready.set()

        thread = threading.Thread(target=server.serve, args=(FakeApp(), "127.0.0.1", 0, on_ready), daemon=True)
        thread.start()
        self.assertTrue(ready.wait(5))
        httpd = holder["httpd"]
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        port = httpd.server_address[1]

        stderr = io.StringIO()
        with patch.object(sys, "stderr", stderr):
            for _ in range(3):
                with self.assertRaises(HTTPError) as ctx:
                    urlopen(Request(f"http://127.0.0.1:{port}/api/v1/compute/pool"), timeout=5)
                self.assertEqual(ctx.exception.code, 503)
                self.assertEqual(ctx.exception.headers.get("Retry-After"), str(http_errors.STORAGE_FULL_RETRY_AFTER))
                payload = json.loads(ctx.exception.read().decode())
                self.assertEqual(payload["code"], "STORAGE_FULL")
        lines = [line for line in stderr.getvalue().splitlines() if "503 STORAGE_FULL" in line]
        self.assertEqual(len(lines), 1)
        self.assertTrue(any("Controller storage is full" in a["text"] for a in view_registry.alerts()))


class LoopStorageFullBackoffTests(unittest.TestCase):
    def test_loop_backs_off_and_rate_limits_on_storage_full_then_logs_recovery(self):
        calls = {"n": 0}
        sleeps = []

        def body():
            calls["n"] += 1
            if calls["n"] <= 3:
                raise sqlite3.OperationalError("database or disk is full")
            if calls["n"] == 4:
                return
            raise SystemExit("done")

        stderr = io.StringIO()
        with patch.object(vapula_main.time, "sleep", side_effect=sleeps.append), \
             patch.object(sys, "stderr", stderr):
            with self.assertRaises(SystemExit):
                vapula_main._loop("poller", 2, None, body)
        self.assertEqual(sleeps[:3], [30.0, 30.0, 30.0])
        self.assertEqual(sleeps[3], 2)
        output = stderr.getvalue()
        self.assertEqual(output.count("poller pass paused (storage full"), 1)
        self.assertIn("poller loop recovered after storage-full outage (suppressed 2 errors)", output)


if __name__ == "__main__":
    unittest.main()
