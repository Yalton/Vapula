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
    "FLEET_MLBOX_MCP_URL": "http://192.168.1.210:8070/mcp",
    "FLEET_MLBOX_MCP_TOKEN": "mlbox-secret-123456",
    "FLEET_BEELZE_MCP_URL": "http://172.20.0.1:8793/mcp",
    "FLEET_BEELZE_LOCAL_TOKEN": "local-secret-123456",
    "FLEET_BEELZE_CLAUDE_TOKEN": "claude-secret-123456",
}


class RemoteMcpTests(unittest.TestCase):
    def test_opencode_local_codex_and_service_runtime_keep_existing_servers(self):
        with patch.dict(os.environ, ENV):
            for provider in ("local", "codex"):
                with self.subTest(provider=provider):
                    config = json.loads(opencode_worker.config(provider, "broker-grant", agent_id="local")[0])
                    self.assertTrue({"serena", "playwright", "eyesol8", "mlbox", "beelze"} <= set(config["mcp"]))
                    self.assertEqual(config["mcp"]["beelze"]["headers"],
                                     {"Authorization": "Bearer local-secret-123456"})
                    self.assertEqual(config["mcp"]["mlbox"]["oauth"], False)
            runtime = object.__new__(OpenCodeRuntime)
            runtime.model, runtime.base_url = "m", "http://model/v1"
            config = json.loads(runtime._config(agent_id="local"))
            self.assertIn("beelze", config["mcp"])
            self.assertIn("mlbox", config["mcp"])

    def test_missing_agent_token_never_uses_another_agent_identity(self):
        with patch.dict(os.environ, ENV):
            config = json.loads(opencode_worker.config(agent_id="frontier")[0])
            self.assertIn("mlbox", config["mcp"])
            self.assertNotIn("beelze", config["mcp"])

    def test_read_only_opencode_keeps_remote_tools_out(self):
        with patch.dict(os.environ, ENV):
            config = json.loads(opencode_worker.config(agent_id="local", read_only=True)[0])
            self.assertNotIn("mcp", config)

    def test_claude_config_is_private_and_agent_specific(self):
        with patch.dict(os.environ, ENV):
            args, values = claude_worker.launch_args("worker", Path("/workspace"), "prompt", "grant", "session",
                                                      agent_id="claude")
            config = json.loads(values["FLEET_MCP_CONFIG"])["mcpServers"]
            self.assertTrue({"serena", "mlbox", "beelze"} <= set(config))
            self.assertEqual(config["beelze"]["headers"],
                             {"Authorization": "Bearer claude-secret-123456"})
            self.assertNotIn("claude-secret-123456", " ".join(args))
            detail = isolation.launch_diagnostic("Bearer claude-secret-123456 rejected", values)
            self.assertNotIn("claude-secret-123456", detail)
            _, limited = claude_worker.launch_args("worker", Path("/workspace"), "prompt", "grant", "session",
                                                   agent_id="claude", read_only=True)
            self.assertNotIn("FLEET_MCP_CONFIG", limited)
