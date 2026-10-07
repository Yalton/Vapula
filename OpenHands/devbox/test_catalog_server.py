"""End-to-end tests of the read-only Gitea catalog against a fake Gitea."""

from __future__ import annotations

import http.client
import http.server
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).parent))
from catalog import server, service

TOKEN = "bot-secret"
REPOS = [{"full_name": "yalt/GodotKits", "description": "Portable Godot 4 / C# systems library",
          "language": "C#", "topics": [], "updated_at": "2026-10-01T00:00:00Z",
          "default_branch": "main", "archived": False, "clone_url": "https://x/y.git", "private": True},
         {"full_name": "someone/their-game", "description": "Another user's Godot game", "language": "GDScript",
          "topics": [], "updated_at": "2026-09-01T00:00:00Z", "default_branch": "main", "archived": False}]


class ServiceTests(unittest.TestCase):
    def test_the_owner_token_is_preferred_and_the_bot_token_is_the_fallback(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"FLEET_CATALOG_TOKEN_FILE": ""}), \
                patch.object(service, "CONFIG", Path(home)):
            self.assertEqual(service.token_file(), Path(home) / "gitea-token")
            (Path(home) / "catalog-token").write_text("owner")
            self.assertEqual(service.token_file(), Path(home) / "catalog-token")

    def test_owners_default_to_yalt_and_accept_a_list(self):
        with patch.dict(os.environ, {"FLEET_CATALOG_OWNERS": ""}):
            self.assertEqual(service.owners(), [])
        os.environ.pop("FLEET_CATALOG_OWNERS", None)
        self.assertEqual(service.owners(), ["yalt"])
        with patch.dict(os.environ, {"FLEET_CATALOG_OWNERS": "yalt, games"}):
            self.assertEqual(service.owners(), ["yalt", "games"])


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.seen = []
        self.files = {"README.md": b"# GodotKits\n", "addons/fsm/fsm.cs": b"class Fsm {}\n"}
        test = self

        class Gitea(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def reply(self, status, body, content_type="application/json"):
                if not isinstance(body, bytes):
                    body = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except ConnectionResetError:
                    pass  # the catalog refused an oversized body by its Content-Length

            def do_GET(self):
                url = urlsplit(self.path)
                test.seen.append((self.command, url.path, parse_qs(url.query), self.headers.get("Authorization")))
                path = url.path.removeprefix("/api/v1")
                if path == "/repos/search":
                    self.reply(200, {"ok": True, "data": REPOS})
                elif path == "/repos/yalt/GodotKits":
                    self.reply(200, REPOS[0])
                elif path == "/repos/yalt/GodotKits/contents":
                    self.reply(200, [{"name": "LICENSE", "type": "file"}, {"name": "README.md", "type": "file"},
                                     {"name": "addons", "type": "dir"}])
                elif path == "/repos/yalt/GodotKits/git/trees/main":
                    self.reply(200, {"tree": [{"path": "README.md", "type": "blob"}, {"path": "addons", "type": "tree"},
                                              {"path": "addons/fsm/fsm.cs", "type": "blob"}], "truncated": False})
                elif path.startswith("/repos/yalt/GodotKits/raw/"):
                    name = path.removeprefix("/repos/yalt/GodotKits/raw/")
                    if name in test.files:
                        self.reply(200, test.files[name], "text/plain")
                    else:
                        self.reply(404, {"message": "not found"})
                elif path == "/repos/yalt/GodotKits/archive/main.tar.gz":
                    self.reply(200, b"\x1f\x8bfake", "application/gzip")
                else:
                    self.reply(404, {"message": "not found"})

            def do_POST(self):
                test.seen.append((self.command, self.path, {}, None))
                self.reply(500, {})

            do_PUT = do_DELETE = do_PATCH = do_POST

        self.gitea = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Gitea)
        threading.Thread(target=self.gitea.serve_forever, daemon=True).start()
        self.addCleanup(self.gitea.server_close)
        self.addCleanup(self.gitea.shutdown)
        upstream = server.Upstream(f"http://127.0.0.1:{self.gitea.server_port}", TOKEN)
        self.catalog = server.serve(("127.0.0.1", 0), server.make_handler(upstream, ["Yalt"], log=lambda line: None))
        threading.Thread(target=self.catalog.serve_forever, daemon=True).start()
        self.addCleanup(self.catalog.server_close)
        self.addCleanup(self.catalog.shutdown)

    def request(self, method, path, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.catalog.server_port, timeout=10)
        self.addCleanup(connection.close)
        connection.request(method, path, headers=headers or {})
        response = connection.getresponse()
        return response.status, response.read()

    def test_search_returns_the_repositories_the_bot_can_see(self):
        status, body = self.request("GET", "/search?q=godot")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), [{"repo": "yalt/GodotKits", "description": REPOS[0]["description"],
                                             "language": "C#", "topics": [], "updated": "2026-10-01T00:00:00Z",
                                             "default_branch": "main", "archived": False}])
        method, path, query, auth = self.seen[0]
        self.assertEqual((method, path, query["q"], query["includeDesc"]),
                         ("GET", "/api/v1/repos/search", ["godot"], ["true"]))
        self.assertEqual(auth, f"token {TOKEN}")

    def test_another_users_repository_is_neither_listed_nor_served(self):
        """The owner's token is a site admin's: it can read other users' repositories."""
        status, body = self.request("GET", "/search?q=godot")
        self.assertEqual([r["repo"] for r in json.loads(body)], ["yalt/GodotKits"])
        before = len(self.seen)
        for route in ("/readme", "/tree", "/archive"):
            with self.subTest(route):
                status, body = self.request("GET", f"{route}?repo=someone/their-game")
                self.assertEqual((status, json.loads(body)), (404, {"error": "not found"}))
        self.assertEqual(len(self.seen), before)

    def test_readme_tree_file_and_archive_default_to_the_default_branch(self):
        self.assertEqual(self.request("GET", "/readme?repo=yalt/GodotKits"), (200, b"# GodotKits\n"))
        status, body = self.request("GET", "/tree?repo=yalt/GodotKits")
        self.assertEqual((status, json.loads(body)["paths"]), (200, ["README.md", "addons/fsm/fsm.cs"]))
        self.assertEqual(self.request("GET", "/file?repo=yalt/GodotKits&path=addons/fsm/fsm.cs"),
                         (200, b"class Fsm {}\n"))
        self.assertEqual(self.request("GET", "/archive?repo=yalt/GodotKits"), (200, b"\x1f\x8bfake"))
        raw = [query for _, path, query, _ in self.seen if "/raw/" in path]
        self.assertTrue(raw and all(query["ref"] == ["main"] for query in raw))

    def test_only_get_reaches_gitea_and_the_worker_cannot_supply_credentials(self):
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            self.assertEqual(self.request(method, "/search?q=godot")[0], 405)
        self.request("GET", "/search?q=godot", headers={"Authorization": "token worker-chosen"})
        self.assertEqual({entry[0] for entry in self.seen}, {"GET"})
        self.assertEqual({entry[3] for entry in self.seen}, {f"token {TOKEN}"})

    def test_requests_outside_the_fixed_routes_are_refused(self):
        self.assertEqual(self.request("GET", "/api/v1/user")[0], 404)
        self.assertEqual(self.request("GET", "/file?repo=yalt/GodotKits&path=../../etc/passwd")[0], 400)
        self.assertEqual(self.request("GET", "/file?repo=../x&path=a")[0], 400)
        self.assertEqual(self.request("GET", "/tree?repo=yalt/GodotKits&ref=../main")[0], 400)
        self.assertEqual(self.request("GET", "/search")[0], 400)
        self.assertFalse(any("/user" in entry[1] for entry in self.seen))

    def test_a_repository_the_bot_cannot_read_is_not_found(self):
        status, body = self.request("GET", "/readme?repo=yalt/Secret")
        self.assertEqual((status, json.loads(body)), (404, {"error": "not found"}))

    def test_oversized_files_are_refused(self):
        self.files["big.bin"] = b"x" * (server.FILE_LIMIT + 1)
        self.assertEqual(self.request("GET", "/file?repo=yalt/GodotKits&path=big.bin")[0], 413)

    def test_root_documents_the_routes(self):
        status, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        for route in ("/search", "/readme", "/tree", "/file", "/archive"):
            self.assertIn(route, body.decode())


if __name__ == "__main__":
    unittest.main()
