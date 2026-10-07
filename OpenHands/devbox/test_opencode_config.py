"""The generated OpenCode config: the fleet's self-hosted web search MCP
alongside the image's Serena, Playwright and Eyesol8 servers."""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import opencode_config, opencode_worker

URL = "http://172.17.0.1:8791/mcp"


def local(**env):
    with patch.dict(os.environ, env):
        if not env:
            os.environ.pop(opencode_config.SEARCH_MCP_ENV, None)
        return json.loads(opencode_config.local_model_config(
            "m", "http://h/v1", context_tokens=10, output_tokens=5))


class SearchMcpTests(unittest.TestCase):
    def test_configured_search_is_a_remote_mcp_without_oauth_probing(self):
        config = local(FLEET_SEARXNG_MCP_URL=URL)
        self.assertEqual(config["mcp"]["searxng"], {
            "type": "remote", "url": URL, "oauth": False, "enabled": True})
        # OpenCode allows tools it is not told about; nothing here may ask.
        self.assertNotIn("searxng_*", config["permission"])

    def test_configured_search_joins_the_image_servers(self):
        self.assertEqual(set(local(FLEET_SEARXNG_MCP_URL=URL)["mcp"]),
                         {"serena", "playwright", "eyesol8", "searxng"})

    def test_unset_or_blank_search_leaves_no_search_entry(self):
        image = {"serena", "playwright", "eyesol8"}
        self.assertEqual(set(local()["mcp"]), image)
        self.assertEqual(set(local(FLEET_SEARXNG_MCP_URL="")["mcp"]), image)

    def test_eyesol8_is_a_local_server_started_from_the_image(self):
        self.assertEqual(local()["mcp"]["eyesol8"],
                         {"type": "local", "command": ["eyesol8"], "enabled": True})

    def test_a_url_that_is_not_http_leaves_no_search_entry(self):
        self.assertNotIn("searxng", local(FLEET_SEARXNG_MCP_URL="172.17.0.1:8791/mcp")["mcp"])

    def test_scanner_and_messenger_local_workers_get_search(self):
        with patch.dict(os.environ, {"FLEET_SEARXNG_MCP_URL": URL}):
            content, _ = opencode_worker.config()
        self.assertEqual(json.loads(content)["mcp"]["searxng"]["url"], URL)

    def test_read_only_workers_get_no_mcp_servers_and_cannot_search(self):
        # Read-only workers have no web access; webfetch and websearch are denied too.
        # Their mcp section is dropped; the deny stays as a second guard.
        with patch.dict(os.environ, {"FLEET_SEARXNG_MCP_URL": URL}):
            content, _ = opencode_worker.config("local", read_only=True)
        parsed = json.loads(content)
        self.assertNotIn("mcp", parsed)
        self.assertEqual(parsed["permission"]["searxng_*"], "deny")


if __name__ == "__main__":
    unittest.main()
