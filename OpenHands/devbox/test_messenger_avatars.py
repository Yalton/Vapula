"""Avatars: header checks, storage, pruning, the upload route and strict serving."""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import broker_client
from fleet import settings as fleet_settings
from messenger import agents, avatars, config, server
from messenger.store import Store
from settings_fixture import write_settings


def png(width=256, height=256, pad=0):
    return (b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", width, height)
            + b"\x08\x06\x00\x00\x00" + b"\x00" * 4 + b"\x00" * pad)


def webp_vp8x(width=256, height=256):
    return (b"RIFF" + struct.pack("<I", 22) + b"WEBP" + b"VP8X" + struct.pack("<I", 10) + b"\x00" * 4
            + (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little"))


def webp_vp8(width=256, height=256):
    return (b"RIFF" + struct.pack("<I", 22) + b"WEBP" + b"VP8 " + struct.pack("<I", 10) + b"\x00\x00\x00"
            + b"\x9d\x01\x2a" + struct.pack("<HH", width, height))


def webp_vp8l(width=256, height=256):
    data = (b"RIFF" + struct.pack("<I", 22) + b"WEBP" + b"VP8L" + struct.pack("<I", 5) + b"\x2f"
            + struct.pack("<I", (width - 1) | ((height - 1) << 14)))
    return data + b"\x00" * (30 - len(data))


def b64(data):
    return base64.b64encode(data).decode()


class ImageInfoTests(unittest.TestCase):
    def test_png_and_every_webp_header_report_their_size(self):
        self.assertEqual(avatars.image_info(png(256, 128)), ("png", 256, 128))
        self.assertEqual(avatars.image_info(webp_vp8x(1024, 1)), ("webp", 1024, 1))
        self.assertEqual(avatars.image_info(webp_vp8(300, 200)), ("webp", 300, 200))
        self.assertEqual(avatars.image_info(webp_vp8l(17, 900)), ("webp", 17, 900))

    def test_other_formats_and_bad_headers_are_refused(self):
        for data in (b"GIF89a" + b"\x00" * 30, b"\xff\xd8\xff\xe0" + b"\x00" * 30, b"<svg xmlns='x'/>",
                     png()[:20], webp_vp8x()[:25], webp_vp8(0, 10), webp_vp8(10, 10)[:23] + b"xxx" + b"\x00" * 4,
                     b"RIFF" + b"\x00" * 4 + b"WEBP" + b"VP9 " + b"\x00" * 14, b""):
            with self.subTest(data=data[:16]), self.assertRaises(avatars.AvatarError):
                avatars.image_info(data)

    def test_more_than_1024_on_a_side_is_refused(self):
        for data in (png(1025, 10), webp_vp8x(10, 1025), webp_vp8(2000, 10), webp_vp8l(1025, 1)):
            with self.subTest(data=data[:16]), self.assertRaises(avatars.AvatarError):
                avatars.image_info(data)

    def test_decode_accepts_a_data_url_and_refuses_junk_and_oversize(self):
        self.assertEqual(avatars.decode({"image": "data:image/png;base64," + b64(png())}), png())
        for payload in ({"image": "%%%"}, {"image": ""}, {}, {"image": 7}, None,
                        {"image": b64(b"\x00" * (avatars.MAX_BYTES + 1))}):
            with self.subTest(payload=str(payload)[:40]), self.assertRaises(avatars.AvatarError):
                avatars.decode(payload)


class AvatarRouteTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        root = Path(self.dir.name)
        self.path = root / "fleet-settings.json"
        self.avatars = root / "avatars"
        self.avatars.mkdir()
        (self.avatars / "local-3f9a1c0b2d4e.webp").write_bytes(webp_vp8x())
        (self.avatars / "README").write_text("not an avatar")
        env = patch.dict(os.environ, {"FLEET_SETTINGS": str(self.path), "FLEET_AVATARS_DIR": str(self.avatars),
                                      "FLEET_VIEW_REGISTRY": str(root / "view" / "registry.json")})
        env.start()
        self.addCleanup(env.stop)
        no_broker = patch.object(broker_client, "SOCKET", root / "no-broker.sock")
        no_broker.start()
        self.addCleanup(no_broker.stop)
        write_settings(self.path)
        cfg = config.Config((), ("o/r",), config.hash_password("pw"), 2)
        self.app = server.App(agents.LiveConfig(cfg, self.path), Store(root / "m.db"), MagicMock(),
                              wake=threading.Event(), ui_dir=None, settings_path=self.path,
                              avatars_dir=self.avatars)
        _, headers, _ = self.app.handle("POST", "/login", {"Content-Type": "application/json"},
                                        json.dumps({"password": "pw"}).encode())
        self.cookie = headers["Set-Cookie"].split(";")[0]

    def upload(self, agent_id, data):
        status, _, body = self.app.handle("POST", f"/api/agents/{agent_id}/avatar",
                                          {"Content-Type": "application/json", "Cookie": self.cookie},
                                          json.dumps({"image": b64(data)}).encode())
        return status, json.loads(body)

    def test_an_upload_stores_the_picture_points_the_agent_at_it_and_prunes_the_old_one(self):
        status, body = self.upload("local", png())
        self.assertEqual(status, 200)
        self.assertRegex(body["avatar"], r"^local-[0-9a-f]{12}\.png$")
        self.assertEqual(body["version"], 2)
        stored = self.avatars / body["avatar"]
        self.assertEqual((stored.read_bytes(), stored.stat().st_mode & 0o777), (png(), 0o644))
        self.assertEqual(fleet_settings.current(self.path).agent("local").avatar, body["avatar"])
        self.assertFalse((self.avatars / "local-3f9a1c0b2d4e.webp").exists())
        self.assertTrue((self.avatars / "README").exists())

    def test_a_bad_picture_changes_nothing(self):
        before = self.path.read_text()
        status, body = self.upload("local", b"GIF89a" + b"\x00" * 40)
        self.assertEqual((status, body["field"]), (400, "avatar"))
        self.assertEqual(self.path.read_text(), before)
        self.assertEqual(sorted(p.name for p in self.avatars.iterdir()), ["README", "local-3f9a1c0b2d4e.webp"])
        self.assertEqual(self.upload("nobody", png())[0], 404)

    def request(self, path, headers, length=600_000, send=0):
        """The status line of a raw POST that announces *length* bytes and sends *send* of them."""
        if not hasattr(self, "port"):
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                self.port = probe.getsockname()[1]
            started = []
            thread = threading.Thread(target=server.serve, args=(self.app, "127.0.0.1", self.port),
                                      kwargs={"on_ready": started.append}, daemon=True)
            thread.start()
            self.addCleanup(thread.join, 5)
            self.addCleanup(lambda: started and (started[0].shutdown(), started[0].server_close()))
        port = self.port
        conn = None
        for _ in range(50):
            try:
                conn = socket.create_connection(("127.0.0.1", port), timeout=3)
                break
            except OSError:
                time.sleep(0.1)
        self.assertIsNotNone(conn, f"could not connect to the test server on port {port}")
        with conn:
            lines = [f"POST {path} HTTP/1.1", f"Host: 127.0.0.1:{port}", f"Content-Length: {length}",
                     *[f"{k}: {v}" for k, v in headers.items()], "", ""]
            conn.sendall("\r\n".join(lines).encode() + b"x" * send)
            return conn.recv(4096).split(b"\r\n", 1)[0].decode()

    def test_the_body_is_not_read_before_the_request_is_authenticated(self):
        # A read of the announced 600 KB would block on the missing body and time out.
        json_type = {"Content-Type": "application/json"}
        path = "/api/agents/local/avatar"
        self.assertIn(" 401 ", self.request(path, json_type))
        self.assertIn(" 401 ", self.request(path, {**json_type, "Cookie": "fm_session=forged"}))
        self.assertIn(" 403 ", self.request(path, {**json_type, "Origin": "http://evil.example"}))
        self.assertIn(" 415 ", self.request(path, {"Cookie": self.cookie}))
        self.assertIn(" 404 ", self.request("/api/agents/nobody/avatar", {**json_type, "Cookie": self.cookie}))
        self.assertIn(" 413 ", self.request(path, {**json_type, "Cookie": self.cookie}, length=10_000_000))

    def test_a_refusal_survives_a_client_that_sends_the_whole_body(self):
        # Closing with the body unread would reset the connection and the browser would never see the 401.
        json_type = {"Content-Type": "application/json"}
        for _ in range(3):
            line = self.request("/api/agents/local/avatar", json_type, length=600_000, send=600_000)
            self.assertIn(" 401 ", line)

    def test_a_precheck_that_fails_is_a_500_not_a_dropped_connection(self):
        with patch.object(self.app, "precheck", side_effect=RuntimeError("boom")):
            line = self.request("/api/agents/local/avatar", {"Content-Type": "application/json"}, length=10, send=10)
        self.assertIn(" 500 ", line)

    def test_a_png_fallback_above_the_64_kb_body_cap_is_accepted_up_to_512_kb(self):
        big = png(pad=300 * 1024)
        body = json.dumps({"image": b64(big)}).encode()
        self.assertGreater(len(body), server.MAX_BODY)
        limit = server.request_limit("POST", "/api/agents/local/avatar")
        self.assertEqual(server.body_length({"Content-Length": str(len(body))}, limit), len(body))
        self.assertEqual(self.upload("local", big)[0], 200)
        for method, path in (("POST", "/api/contacts/local/threads"), ("PUT", "/api/settings"),
                             ("GET", "/api/agents/local/avatar")):
            with self.subTest(path=path), self.assertRaises(server.RequestError) as caught:
                server.body_length({"Content-Length": str(len(body))}, server.request_limit(method, path))
            self.assertEqual(caught.exception.status, 413)
        too_big = (avatars.MAX_BYTES * 4) // 3 + 2048
        with self.assertRaises(server.RequestError):
            server.body_length({"Content-Length": str(too_big)}, limit)

    def test_avatars_are_served_strictly_and_cached_forever(self):
        name = self.upload("local", png())[1]["avatar"]
        status, headers, body = self.app.handle("GET", f"/avatars/{name}", {}, b"")
        self.assertEqual((status, body), (200, png()))
        self.assertEqual(headers["Content-Type"], "image/png")
        self.assertEqual(headers["Cache-Control"], "public, max-age=31536000, immutable")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        (self.avatars / "local-000000000000.png").symlink_to(self.path)
        for path in ("/avatars/README", "/avatars/../fleet-settings.json", "/avatars/%2e%2e%2ffleet-settings.json",
                     "/avatars/local-000000000000.png", "/avatars/local-ffffffffffff.webp", "/avatars/"):
            with self.subTest(path=path):
                self.assertEqual(self.app.handle("GET", path, {}, b"")[0], 404)

    def test_a_rejected_save_is_a_400_not_a_500_and_leaves_no_new_file(self):
        before = sorted(p.name for p in self.avatars.iterdir())
        err = fleet_settings.SettingsError("bad", "agents.0.avatar")
        with patch.object(fleet_settings, "save", side_effect=err):
            status, body = self.upload("local", png())
        self.assertEqual((status, body), (400, {"error": "bad", "field": "agents.0.avatar"}))
        self.assertEqual(sorted(p.name for p in self.avatars.iterdir()), before)

    def test_a_lost_race_is_a_409(self):
        conflict = fleet_settings.SettingsConflict(7)
        with patch.object(fleet_settings, "save", side_effect=conflict):
            status, body = self.upload("local", png())
        self.assertEqual((status, body["version"]), (409, 7))

    def test_deleting_an_agent_removes_its_picture(self):
        name = self.upload("claude", png(64, 64))[1]["avatar"]
        status, _, _ = self.app.handle("DELETE", "/api/agents/claude",
                                       {"Content-Type": "application/json", "Cookie": self.cookie}, b"")
        self.assertEqual(status, 204)
        self.assertFalse((self.avatars / name).exists())
        self.assertTrue((self.avatars / "local-3f9a1c0b2d4e.webp").exists())


if __name__ == "__main__":
    unittest.main()
