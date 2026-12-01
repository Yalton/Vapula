"""Tests for fleet worker compute offload (`vapula run`, vap-oq6f.14)."""

from __future__ import annotations

import http.client
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

CONTROLLER = Path(__file__).resolve().parents[1]
if str(CONTROLLER) not in sys.path:
    sys.path.insert(0, str(CONTROLLER))

from fleet import antigravity_worker, claude_worker, image_smoke, launch, settings as fleet_settings
from vapula import compute, config, prompts, server
from vapula.store import Store


def _cfg(*, compute_enabled: bool = True):
    return config.Config(
        (config.Contact("local", "Local", "local", None, ("tickets", "direct")),),
        (),
        config.hash_password("pw"),
        public_url="http://ctrlhost:8800",
        compute=config.ComputeConfig(enabled=compute_enabled),
    )


class WorkerComputeTokensTests(unittest.TestCase):
    def test_issue_authenticate_and_revoke(self):
        tokens = compute.WorkerComputeTokens()
        raw = tokens.issue("fleet-worker-abc")
        self.assertTrue(raw)

        client = tokens.authenticate({"Authorization": f"Bearer {raw}"})
        self.assertIsNotNone(client)
        self.assertTrue(client.may_run_compute)
        self.assertFalse(client.may_submit_jobs)
        self.assertFalse(client.may_manage_compute)
        self.assertFalse(client.may_require_exclusive)

        self.assertIsNone(tokens.authenticate({}))
        self.assertIsNone(tokens.authenticate({"Authorization": f"Basic {raw}"}))
        self.assertIsNone(tokens.authenticate({"Authorization": "Bearer wrong-token"}))

        # Re-issuing for the same worker replaces the previous token.
        raw2 = tokens.issue("fleet-worker-abc")
        self.assertNotEqual(raw, raw2)
        self.assertIsNone(tokens.authenticate({"Authorization": f"Bearer {raw}"}))
        self.assertIsNotNone(tokens.authenticate({"Authorization": f"Bearer {raw2}"}))

        tokens.revoke("fleet-worker-abc")
        self.assertIsNone(tokens.authenticate({"Authorization": f"Bearer {raw2}"}))


class WorkerComputeRouteTests(unittest.TestCase):
    def _start_listener(self, *, compute_enabled: bool = True):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = Store(Path(tmp.name) / "vapula.db", compute=compute_enabled)
        self.addCleanup(store.close)
        cfg = _cfg(compute_enabled=compute_enabled)
        tokens = compute.WorkerComputeTokens()
        eng = mock.MagicMock()
        eng.running_count.return_value = 0
        app = server.App(cfg, store, eng, wake=threading.Event(), ui_dir=None, gitea_url="https://gitea.example/")
        routes = {
            "/team-mcp": lambda m, p, h, b, c: (200, {"Content-Type": "application/json"}, json.dumps({"route": "team"}).encode()),
            compute.PREFIX + "/": compute.WorkerComputeRoute(app, tokens),
        }
        httpd = server.worker_server("127.0.0.1", 0, routes)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        port = httpd.server_address[1]
        return port, tokens

    def _req(self, port: int, method: str, path: str, *, token: str | None = None, body: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        headers = {}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        try:
            conn.request(method, path, body=data, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None
        finally:
            conn.close()

    def test_pool_allowed_with_worker_token_and_blocked_without(self):
        port, tokens = self._start_listener(compute_enabled=True)
        tok = tokens.issue("fleet-worker-1")

        # Exact route still works beside prefix route.
        status, body = self._req(port, "POST", "/team-mcp")
        self.assertEqual(status, 200)
        self.assertEqual(body["route"], "team")

        # Missing or bad token -> 401.
        status, _ = self._req(port, "GET", "/api/v1/compute/pool")
        self.assertEqual(status, 401)
        status, _ = self._req(port, "GET", "/api/v1/compute/pool", token="bogus")
        self.assertEqual(status, 401)

        # Valid worker token -> 200 on /pool.
        status, body = self._req(port, "GET", "/api/v1/compute/pool", token=tok)
        self.assertEqual(status, 200)
        self.assertIn("hosts", body)

        # Runner, host-management, and non-compute routes are not exposed on 8801.
        for method, path in (
            ("POST", "/api/v1/compute/hosts/register"),
            ("POST", "/api/v1/compute/hosts/heartbeat"),
            ("POST", "/api/v1/compute/hosts/hosta/disable"),
            ("POST", "/api/v1/compute/hosts/hosta/enable"),
            ("GET", "/api/v1/jobs"),
        ):
            status, _ = self._req(port, method, path, token=tok, body={})
            self.assertEqual(status, 404, f"expected 404 for {method} {path}, got {status}")

        # Revoked token -> 401.
        tokens.revoke("fleet-worker-1")
        status, _ = self._req(port, "GET", "/api/v1/compute/pool", token=tok)
        self.assertEqual(status, 401)

    def test_disabled_compute_returns_404(self):
        port, tokens = self._start_listener(compute_enabled=False)
        tok = tokens.issue("fleet-worker-2")
        status, _ = self._req(port, "GET", "/api/v1/compute/pool", token=tok)
        self.assertEqual(status, 404)


class ComputePromptTests(unittest.TestCase):
    def test_direct_and_bead_prompts_include_compute_note_only_when_enabled(self):
        off = prompts.direct_prompt(repo="o/r", instruction="fix bug", follow_ups=(), verify_command="", compute_enabled=False)
        on = prompts.direct_prompt(repo="o/r", instruction="fix bug", follow_ups=(), verify_command="", compute_enabled=True)
        self.assertNotIn("vapula run", off)
        self.assertIn("vapula run --wait 1800", on)
        for code in ("69", "70", "75"):
            self.assertIn(code, on)

        bead = {"title": "Do thing", "description": "Details", "acceptance": "Tests pass"}
        bead_off = prompts.bead_prompt(repo="o/r", task_line="task", bead=bead, n=1, total=1,
                                       done_titles=(), skipped=(), verify_command="", new_repo=False,
                                       follow_ups=(), previous_failure="", compute_enabled=False)
        bead_on = prompts.bead_prompt(repo="o/r", task_line="task", bead=bead, n=1, total=1,
                                      done_titles=(), skipped=(), verify_command="", new_repo=False,
                                      follow_ups=(), previous_failure="", compute_enabled=True)
        self.assertNotIn("vapula run", bead_off)
        self.assertIn("vapula run --wait 1800", bead_on)


class WorkerLaunchComputeEnvTests(unittest.TestCase):
    def test_claude_and_agy_launch_args_forward_compute_env_for_writers_only(self):
        compute_env = {"VAPULA_URL": "http://172.17.0.1:8801", "VAPULA_TOKEN": "tok-secret-123"}
        with tempfile.TemporaryDirectory() as tmp:
            checkout = Path(tmp) / "checkout"
            home = Path(tmp) / "home"
            checkout.mkdir()
            home.mkdir()

            args, env = claude_worker.launch_args(
                "fleet-worker-c1", checkout, "do work", "broker-tok", "sess-1", compute_env=compute_env,
            )
            self.assertEqual(env["VAPULA_URL"], compute_env["VAPULA_URL"])
            self.assertEqual(env["VAPULA_TOKEN"], compute_env["VAPULA_TOKEN"])
            self.assertIn("VAPULA_TOKEN", args)
            self.assertNotIn("tok-secret-123", args)  # value travels via env, never argv

            ro_args, ro_env = claude_worker.launch_args(
                "fleet-worker-c2", checkout, "read only", "broker-tok", "sess-2",
                read_only=True, compute_env=compute_env,
            )
            self.assertNotIn("VAPULA_URL", ro_env)
            self.assertNotIn("VAPULA_TOKEN", ro_env)
            self.assertNotIn("VAPULA_TOKEN", ro_args)

            ag_args, ag_env = antigravity_worker.launch_args(
                "fleet-worker-a1", checkout, "do work", "sess-3", home, compute_env=compute_env,
            )
            self.assertEqual(ag_env["VAPULA_URL"], compute_env["VAPULA_URL"])
            self.assertEqual(ag_env["VAPULA_TOKEN"], compute_env["VAPULA_TOKEN"])
            self.assertIn("VAPULA_TOKEN", ag_args)
            self.assertNotIn("tok-secret-123", ag_args)

            ag_ro_args, ag_ro_env = antigravity_worker.launch_args(
                "fleet-worker-a2", checkout, "read only", "sess-4", home,
                read_only=True, compute_env=compute_env,
            )
            self.assertNotIn("VAPULA_URL", ag_ro_env)
            self.assertNotIn("VAPULA_TOKEN", ag_ro_env)
            self.assertNotIn("VAPULA_TOKEN", ag_ro_args)

    def test_launch_start_redacts_compute_token_on_error(self):
        engine = fleet_settings.ResolvedEngine(provider="local", runtime="opencode", model="m", endpoint="http://127.0.0.1:9999/v1")
        secret = "super-secret-compute-token-xyz"
        with mock.patch("fleet.opencode_worker.start", side_effect=RuntimeError(f"boom {secret}")):
            with self.assertRaises(RuntimeError) as ctx:
                launch.start(
                    "/tmp", "hi", "local", settings={}, name="fleet-worker-err",
                    engine=engine, compute_env={"VAPULA_URL": "http://172.17.0.1:8801", "VAPULA_TOKEN": secret},
                )
        self.assertNotIn(secret, str(ctx.exception))
        self.assertIn("[redacted]", str(ctx.exception))


class WorkerImageContractTests(unittest.TestCase):
    def test_dockerfile_and_smoke_include_vapula_cli(self):
        dockerfile = (CONTROLLER / "worker-image" / "Dockerfile").read_text()
        self.assertIn("COPY vapula /usr/local/bin/vapula", dockerfile)
        self.assertIn("vapula --help", image_smoke.SCRIPT)


if __name__ == "__main__":
    unittest.main()
