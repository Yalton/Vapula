"""Tests for Waygate bearer auth and MCP configuration in Vapula local workers."""

import io
import json
import os
import unittest
from unittest import mock

from fleet import opencode_config, opencode_worker, remote_mcp, review_mining


class WaygateLocalModelTests(unittest.TestCase):
    def test_local_model_api_key_prefers_fleet_then_waygate_then_headroom(self):
        self.assertEqual(
            opencode_config.local_model_api_key(
                "http://192.168.50.212:8900/v1",
                {"FLEET_OPENCODE_API_KEY": "fleet-tok", "WAYGATE_API_KEY": "wg-tok"},
            ),
            "fleet-tok",
        )
        self.assertEqual(
            opencode_config.local_model_api_key(
                "http://192.168.50.212:8900/v1",
                {"WAYGATE_API_KEY": "wg-tok"},
            ),
            "wg-tok",
        )
        self.assertEqual(
            opencode_config.local_model_api_key("http://172.17.0.1:8787/v1", {}),
            "headroom-local",
        )
        self.assertIsNone(
            opencode_config.local_model_api_key("http://192.168.50.212:8900/v1", {})
        )

    def test_opencode_worker_config_uses_waygate_role_bearer_and_mcp(self):
        env = {
            "WAYGATE_API_KEY": "wg-virtual-key",
            "FLEET_WAYGATE_MCP_URL": "http://192.168.50.212:8900/mcp",
            "FLEET_WAYGATE_MCP_TOKEN": "wg-mcp-key",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            raw, model = opencode_worker.config(
                "local",
                model="deep",
                base_url="http://192.168.50.212:8900/v1",
                agent_id="local",
            )
            self.assertIn("waygate", remote_mcp.servers("local", harness="opencode"))
        parsed = json.loads(raw)
        self.assertEqual(model, {"providerID": "fleet", "modelID": "deep"})
        self.assertEqual(
            parsed["provider"]["fleet"]["options"],
            {"baseURL": "http://192.168.50.212:8900/v1", "apiKey": "wg-virtual-key"},
        )
        self.assertEqual(
            parsed["mcp"]["waygate"],
            {
                "type": "remote",
                "url": "http://192.168.50.212:8900/mcp",
                "oauth": False,
                "enabled": True,
                "headers": {"Authorization": "Bearer wg-mcp-key"},
            },
        )

    def test_review_mining_post_sends_waygate_bearer_header(self):
        captured = {}

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["auth"] = req.get_header("Authorization")
            return mock.MagicMock(
                __enter__=lambda self: io.BytesIO(b'{"choices": []}'),
                __exit__=lambda self, *a: False,
            )

        with (
            mock.patch.dict(os.environ, {"WAYGATE_API_KEY": "wg-secret"}, clear=False),
            mock.patch("urllib.request.urlopen", side_effect=fake_urlopen),
        ):
            result = review_mining._post("http://192.168.50.212:8900/v1/chat/completions", {"model": "fast"}, 10)
        self.assertEqual(result, {"choices": []})
        self.assertEqual(captured["auth"], "Bearer wg-secret")


if __name__ == "__main__":
    unittest.main()
