"""Stopped worker image capture, durable thread event and authenticated delivery."""

from __future__ import annotations

from io import BytesIO
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image

from messenger import engine, screenshots, server
from messenger.config import Config, Contact
from messenger.store import Store


def png():
    output = BytesIO()
    Image.new("RGB", (320, 200), "blue").save(output, format="PNG")
    return output.getvalue()


class ScreenshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / "messenger.db")
        self.tid = self.store.create_direct("local", "o/r", "build a page")
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.aid = self.store.new_attempt(self.tid, "direct/a", str(self.workspace), "local")
        self.image = self.workspace / ".fleet-cache" / "screenshots" / f"{self.aid}.png"
        self.image.parent.mkdir(parents=True)

    def test_finish_persists_one_image_and_authenticated_route_survives_workspace_removal(self):
        self.image.write_bytes(png())
        cfg = Config((Contact("local", "Local", "local", None, ("direct",)),), ("o/r",), "x:y", 2)
        eng = engine.Engine(self.store, cfg, MagicMock(), MagicMock(),
                            workspace_root=self.root, token="t")
        with patch.object(eng, "_cache_final_events"), patch.object(eng, "_stop_attempt") as stop, \
             patch("fleet.isolation.reclaim_candidate"):
            eng.finish_worker(self.store.thread(self.tid), self.store.attempt(self.aid), "FINISHED")
            eng.finish_worker(self.store.thread(self.tid), self.store.attempt(self.aid), "FINISHED")
        self.assertEqual(stop.call_count, 2)
        self.assertEqual([e["event"]["type"] for e in self.store.events(self.tid)], ["fleet.screenshot"])
        self.image.unlink()
        app = server.App(cfg, Store(self.root / "messenger.db"), eng, wake=MagicMock(), ui_dir=None)
        app.sessions.add("test-session")
        url = f"/api/threads/{self.tid}/screenshots/{self.aid}"
        self.assertEqual(app.handle("GET", url, {}, b"")[0], 401)
        status, headers, body = app.handle("GET", url, {"Cookie": "fm_session=test-session"}, b"")
        self.assertEqual((status, headers["Content-Type"], body), (200, "image/png", png()))
        self.assertEqual(headers["Cache-Control"], "private, no-store")
        other = self.store.create_direct("local", "o/r", "other")
        self.assertEqual(app.handle("GET", f"/api/threads/{other}/screenshots/{self.aid}",
                                    {"Cookie": "fm_session=test-session"}, b"")[0], 404)

    def test_untrusted_paths_and_bad_images_are_rejected(self):
        self.image.write_bytes(b"not a PNG")
        with self.assertRaises(screenshots.ScreenshotError):
            screenshots.read(self.workspace, self.aid)
        self.image.unlink()
        self.image.symlink_to(self.root / "secret")
        with self.assertRaises(screenshots.ScreenshotError):
            screenshots.read(self.workspace, self.aid)
        self.image.unlink()
        self.image.parent.rmdir()
        self.image.parent.symlink_to(self.root)
        with self.assertRaises(screenshots.ScreenshotError):
            screenshots.read(self.workspace, self.aid)

    def test_failed_stop_cannot_ingest_worker_image(self):
        self.image.write_bytes(png())
        cfg = Config((Contact("local", "Local", "local", None, ("direct",)),), ("o/r",), "x:y", 2)
        eng = engine.Engine(self.store, cfg, MagicMock(), MagicMock(),
                            workspace_root=self.root, token="t")
        with patch.object(eng, "_cache_final_events"), \
             patch.object(eng, "_stop_attempt", side_effect=RuntimeError("stop failed")), \
             patch("fleet.isolation.reclaim_candidate") as reclaim:
            with self.assertRaisesRegex(RuntimeError, "stop failed"):
                eng.finish_worker(self.store.thread(self.tid), self.store.attempt(self.aid), "FINISHED")
        reclaim.assert_not_called()
        self.assertIsNone(self.store.screenshot(self.tid, self.aid))
