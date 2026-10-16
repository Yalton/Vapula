"""Beads/bin/fleet-handoff-mcp (vap-nwzg.5) over stdio, with fleet-handoff stubbed."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

SERVER = Path(__file__).resolve().parent.parent / "Beads" / "bin" / "fleet-handoff-mcp"

# Logs each run's argv and cwd; fails a dry run when STUB_FAIL_DRY is set, the real run on STUB_FAIL_REAL.
STUB = textwrap.dedent("""\
    #!/usr/bin/env python3
    import json, os, sys

    class HandoffError(Exception):
        pass

    def messenger_agents():
        if os.environ.get("STUB_NO_TOKEN"):
            raise HandoffError("no job API token")
        return [{"id": "forge", "name": "Forge", "tier": "local", "modes": ["direct"], "archived": False}]

    if __name__ == "__main__":
        with open(os.environ["STUB_LOG"], "a") as log:
            log.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd()}) + "\\n")
        dry = "--dry-run" in sys.argv
        if os.environ.get("STUB_FAIL_DRY" if dry else "STUB_FAIL_REAL"):
            print("fleet-handoff: no bead vap-404", file=sys.stderr)
            sys.exit(1)
        print("would label vap-1 agent:forge" if dry else "vap-1: agent:forge")
""")


class FleetHandoffMcpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        stub = root / "fleet-handoff"
        stub.write_text(STUB)
        self.log = root / "log"
        self.clone = root / "clone"
        self.clone.mkdir()
        self.env = {**os.environ, "FLEET_HANDOFF_BIN": str(stub), "STUB_LOG": str(self.log)}

    def rpc(self, *messages, env=None):
        lines = "".join(json.dumps(m) + "\n" for m in messages)
        out = subprocess.run([sys.executable, str(SERVER)], input=lines, text=True, capture_output=True,
                             env={**self.env, **(env or {})}, timeout=60, check=True).stdout
        return [json.loads(line) for line in out.splitlines()]

    def tool(self, name, arguments, env=None):
        reply = self.rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": name, "arguments": arguments}}, env=env)[0]
        return reply["result"]

    def runs(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_initialize_and_tools_list(self):
        init, tools = self.rpc(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual([t["name"] for t in tools["result"]["tools"]], ["list_agents", "handoff_project"])

    def test_list_agents_uses_fleet_handoffs_agent_check(self):
        result = self.tool("list_agents", {})
        self.assertFalse(result["isError"])
        self.assertEqual(result["structuredContent"]["agents"][0]["id"], "forge")
        result = self.tool("list_agents", {}, env={"STUB_NO_TOKEN": "1"})
        self.assertEqual((result["isError"], result["content"][0]["text"]), (True, "no job API token"))

    def test_without_confirm_only_the_dry_run_runs(self):
        result = self.tool("handoff_project", {"path": str(self.clone), "agent": "forge", "beads": ["vap-1"],
                                               "verify": "make test"})
        self.assertFalse(result["isError"])
        self.assertEqual(result["structuredContent"]["done"], False)
        self.assertIn("would label vap-1", result["structuredContent"]["plan"])
        (run,) = self.runs()
        self.assertEqual(run["argv"], ["--agent", "forge", "--verify", "make test", "--bead", "vap-1", "--dry-run"])
        self.assertEqual(run["cwd"], str(self.clone.resolve()))

    def test_confirm_runs_the_dry_run_first_then_the_handoff(self):
        result = self.tool("handoff_project", {
            "path": str(self.clone), "team": "reporting", "lead": "nova", "builders": ["forge", "vector"],
            "reviewer": "clio", "max_parallel": 2, "epics": ["vap-e"], "confirm": True})
        self.assertFalse(result["isError"])
        self.assertEqual(result["structuredContent"]["done"], True)
        dry, real = self.runs()
        team = ["--team", "reporting", "--lead", "nova", "--reviewer", "clio", "--builder", "forge",
                "--builder", "vector", "--epic", "vap-e", "--max-parallel", "2"]
        self.assertEqual((dry["argv"], real["argv"]), ([*team, "--dry-run"], [*team, "--yes"]))

    def test_a_failed_dry_run_never_runs_the_handoff(self):
        result = self.tool("handoff_project", {"path": str(self.clone), "agent": "forge", "beads": ["vap-404"],
                                               "confirm": True}, env={"STUB_FAIL_DRY": "1"})
        self.assertTrue(result["isError"])
        self.assertIn("nothing was changed", result["content"][0]["text"])
        self.assertIn("no bead vap-404", result["content"][0]["text"])
        self.assertEqual(len(self.runs()), 1)

    def test_a_failed_handoff_is_an_error(self):
        result = self.tool("handoff_project", {"path": str(self.clone), "all": True, "confirm": True},
                           env={"STUB_FAIL_REAL": "1"})
        self.assertTrue(result["isError"])
        self.assertIn("rerunning it is safe", result["content"][0]["text"])

    def test_bad_arguments_are_refused_before_anything_runs(self):
        for arguments in ({"path": str(self.clone / "missing")}, {"path": str(self.clone), "beads": "vap-1"},
                          {"path": str(self.clone), "agent": 3}, {"path": str(self.clone), "max_parallel": "2"}):
            with self.subTest(arguments=arguments):
                self.assertTrue(self.tool("handoff_project", arguments)["isError"])
        self.assertEqual(self.runs(), [])

    def test_unknown_tools_and_methods_are_json_rpc_errors(self):
        tool, method = self.rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "rm"}},
                                {"jsonrpc": "2.0", "id": 2, "method": "nope"})
        self.assertEqual((tool["error"]["code"], method["error"]["code"]), (-32602, -32601))


if __name__ == "__main__":
    unittest.main()
