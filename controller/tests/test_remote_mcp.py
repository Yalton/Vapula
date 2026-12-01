"""Fleet remote MCP wiring, credentials, and read-only boundary."""

import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import claude_worker, isolation, opencode_worker
from vapula.opencode_runtime import OpenCodeRuntime


ENV = {
    "FLEET_MEDIA_MCP_URL": "http://192.0.2.210:8070/mcp",
    "FLEET_MEDIA_MCP_TOKEN": "media-secret-123456",
    "FLEET_FETCH_MCP_URL": "http://172.20.0.1:8793/mcp",
    "FLEET_FETCH_LOCAL_TOKEN": "local-secret-123456",
    "FLEET_FETCH_CLAUDE_TOKEN": "claude-secret-123456",
}


class RemoteMcpTests(unittest.TestCase):
    def test_opencode_local_codex_and_service_runtime_keep_existing_servers(self):
        with patch.dict(os.environ, ENV):
            for provider in ("local", "codex"):
                with self.subTest(provider=provider):
                    config = json.loads(opencode_worker.config(provider, "broker-grant", agent_id="local")[0])
                    self.assertTrue({"serena", "playwright", "eyesol8", "media", "fetch"} <= set(config["mcp"]))
                    self.assertEqual(config["mcp"]["fetch"]["headers"],
                                     {"Authorization": "Bearer local-secret-123456"})
                    self.assertEqual(config["mcp"]["media"]["oauth"], False)
            runtime = object.__new__(OpenCodeRuntime)
            runtime.model, runtime.base_url = "m", "http://model/v1"
            config = json.loads(runtime._config(agent_id="local"))
            self.assertIn("fetch", config["mcp"])
            self.assertIn("media", config["mcp"])

    def test_missing_agent_token_never_uses_another_agent_identity(self):
        with patch.dict(os.environ, ENV):
            config = json.loads(opencode_worker.config(agent_id="frontier")[0])
            self.assertIn("media", config["mcp"])
            self.assertNotIn("fetch", config["mcp"])

    def test_reserved_internal_endpoints_are_ignored_by_generic_discovery(self):
        with patch.dict(os.environ, {"FLEET_SEARXNG_MCP_URL": "http://172.17.0.1:8791/mcp",
                                     "FLEET_SEARXNG_MCP_TOKEN": "ignored",
                                     "FLEET_TEAM_MCP_URL": "http://172.17.0.1:8801/team-mcp",
                                     "FLEET_TEAM_MCP_TOKEN": "ignored"}):
            from fleet import remote_mcp
            servers = remote_mcp.servers("local", harness="opencode")
            self.assertNotIn("searxng", servers)
            self.assertNotIn("team", servers)

    def test_read_only_opencode_keeps_remote_tools_out(self):
        with patch.dict(os.environ, ENV):
            config = json.loads(opencode_worker.config(agent_id="local", read_only=True)[0])
            self.assertNotIn("mcp", config)

    def test_claude_config_is_private_and_agent_specific(self):
        with patch.dict(os.environ, ENV):
            args, values = claude_worker.launch_args("worker", Path("/workspace"), "prompt", "grant", "session",
                                                      agent_id="claude")
            config = json.loads(values["FLEET_MCP_CONFIG"])["mcpServers"]
            self.assertTrue({"serena", "media", "fetch"} <= set(config))
            self.assertEqual(config["fetch"]["headers"],
                             {"Authorization": "Bearer claude-secret-123456"})
            self.assertNotIn("claude-secret-123456", " ".join(args))
            detail = isolation.launch_diagnostic("Bearer claude-secret-123456 rejected", values)
            self.assertNotIn("claude-secret-123456", detail)
            _, limited = claude_worker.launch_args("worker", Path("/workspace"), "prompt", "grant", "session",
                                                   agent_id="claude", read_only=True)
            self.assertNotIn("FLEET_MCP_CONFIG", limited)
