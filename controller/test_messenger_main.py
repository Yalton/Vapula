"""The test-only write-check bypass must be off unless explicitly enabled; the worker listener."""

from __future__ import annotations

import http.client
import io
import os
import socket
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(__file__))
from messenger import __main__ as entry


class SkipWriteCheckTests(unittest.TestCase):
    def test_defaults_off(self):
        client = MagicMock()
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FLEET_MESSENGER_SKIP_WRITE_CHECK", None)
            self.assertEqual(entry.can_write_override(client), client.can_write)

    def test_only_exact_one_enables(self):
        client = MagicMock()
        with patch.dict(os.environ, {"FLEET_MESSENGER_SKIP_WRITE_CHECK": "true"}):
            self.assertEqual(entry.can_write_override(client), client.can_write)
        with patch.dict(os.environ, {"FLEET_MESSENGER_SKIP_WRITE_CHECK": "1"}):
            self.assertTrue(entry.can_write_override(client)("any/repo"))


class WorkerListenerTests(unittest.TestCase):
    def start(self, env):
        with patch.dict(os.environ, env):
            httpd = entry.start_worker_listener({})
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return httpd

    def test_listens_on_the_configured_address_and_404s_every_path(self):
        httpd = self.start({"FLEET_TEAM_MCP_HOST": "127.0.0.1", "FLEET_TEAM_MCP_PORT": "0"})
        host, port = httpd.server_address
        self.assertEqual(host, "127.0.0.1")
        for method, path in (("GET", "/"), ("GET", "/index.html"), ("GET", "/api/threads"),
                             ("GET", "/api/v1/jobs"), ("POST", "/api/v1/jobs"), ("POST", "/mcp"),
                             ("POST", "/team-mcp"), ("GET", "/api/threads/x/stream")):
            with self.subTest(method=method, path=path):
                conn = http.client.HTTPConnection(host, port, timeout=5)
                conn.request(method, path, body=b"{}" if method == "POST" else None)
                response = conn.getresponse()
                self.assertEqual(response.status, 404)
                self.assertEqual(response.read(), b'{"error": "not found"}')
                conn.close()

    def test_defaults_to_the_docker_host_address_on_8801(self):
        bound = MagicMock()
        with patch.dict(os.environ, {}), patch.object(entry.server, "worker_server", return_value=bound) as make, \
                patch.object(entry.threading, "Thread") as thread:
            os.environ.pop("FLEET_TEAM_MCP_HOST", None)
            os.environ.pop("FLEET_TEAM_MCP_PORT", None)
            self.assertIs(entry.start_worker_listener({}), bound)
        make.assert_called_once_with("172.17.0.1", 8801, {})
        thread.assert_called_once_with(target=bound.serve_forever, daemon=True)

    def test_an_address_it_cannot_bind_is_logged_and_messenger_runs_without_it(self):
        taken = socket.socket()
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        self.addCleanup(taken.close)
        port = taken.getsockname()[1]
        with patch.dict(os.environ, {"FLEET_TEAM_MCP_HOST": "127.0.0.1", "FLEET_TEAM_MCP_PORT": str(port)}), \
                patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertIsNone(entry.start_worker_listener({}))
        self.assertIn(f"ERROR cannot listen for workers on 127.0.0.1:{port}", err.getvalue())
        entry.stop_worker_listener(None)  # nothing to stop

    def run_main(self, listener, run_effect=None):
        order, self.routes = [], []
        runtime = MagicMock()
        runtime.close.side_effect = lambda: order.append("close runtime")
        with tempfile.TemporaryDirectory() as tmp:
            token = os.path.join(tmp, "token")
            with open(token, "w") as f:
                f.write("t\n")
            with patch.dict(os.environ, {"FLEET_GITEA_TOKEN_FILE": token,
                                         "FLEET_MESSENGER_DB": os.path.join(tmp, "m.db")}), \
                    patch.object(entry, "load_config"), patch.object(entry, "Store"), \
                    patch.object(entry.gitea, "Client"), \
                    patch.object(entry, "OpenCodeRuntime", return_value=runtime), \
                    patch.object(entry, "start_worker_listener",
                                 side_effect=lambda routes: order.append("listen") or self.routes.append(routes)
                                 or listener), \
                    patch.object(entry, "stop_worker_listener",
                                 side_effect=lambda httpd: order.append(("stop", httpd))), \
                    patch.object(entry, "run", side_effect=lambda *a: order.append("run") or (
                        run_effect and run_effect())):
                try:
                    entry.main()
                except RuntimeError:
                    order.append("raised")
        return order

    def test_main_binds_the_worker_listener_before_recovery_and_always_closes_it(self):
        bound = object()
        self.assertEqual(self.run_main(bound), ["listen", "run", ("stop", bound), "close runtime"])

        def crash():
            raise RuntimeError("serve failed")

        self.assertEqual(self.run_main(bound, crash), ["listen", "run", ("stop", bound), "close runtime", "raised"])

    def test_main_serves_team_mcp_and_nothing_else_on_the_worker_listener(self):
        self.run_main(object())
        [routes] = self.routes
        self.assertEqual(list(routes), ["/team-mcp"])
        route = routes["/team-mcp"]
        self.assertIsInstance(route.__self__, entry.mcp.TeamServer)
        self.assertEqual(route.__func__, entry.mcp.TeamServer.route)

    def test_main_runs_without_a_worker_listener_that_could_not_bind(self):
        self.assertEqual(self.run_main(None), ["listen", "run", ("stop", None), "close runtime"])

if __name__ == "__main__":
    unittest.main()
