"""The deployment smoke for the worker image."""

from __future__ import annotations

import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import claude_worker, image_smoke, isolation


class ImageSmokeTests(unittest.TestCase):
    def test_the_smoke_runs_under_the_production_hardening_with_no_network(self):
        args = image_smoke.command("fleet-image-smoke-x", Path("/tmp/w"))
        self.assertEqual(args[:len(isolation._hardening_args("fleet-image-smoke-x", Path("/tmp/w"),
                                                             network="none", detached=False))],
                         isolation._hardening_args("fleet-image-smoke-x", Path("/tmp/w"),
                                                   network="none", detached=False))
        self.assertEqual(args[args.index("--user") + 1], "10001:1000")
        self.assertEqual(args[args.index("--network") + 1], "none")
        self.assertIn("--rm", args)
        self.assertEqual(args[-5:], ["--entrypoint", "/bin/sh", isolation.IMAGE, "-c", image_smoke.SCRIPT])

    def test_the_smoke_checks_both_agents_and_the_verifier_toolchain(self):
        for check in ("opencode --version", "claude --version", "python3 --version",
                      "python -m pytest --version", 'python -c "import xdist"',
                      "git --version", "rg --version",
                      "cargo --version", "rustc --version", "/workspace/.fleet-cache/cargo",
                      'test "$(id -u)" = 10001', "/workspace/.fleet-image-smoke",
                      '"$HOME/.fleet-image-smoke"'):
            self.assertIn(check, image_smoke.SCRIPT)
        self.assertTrue(image_smoke.SCRIPT.startswith("set -eu"))
        self.assertNotIn("agent-server", image_smoke.SCRIPT)

    def test_an_image_without_agy_still_passes_the_smoke(self):
        # agy is optional (worker-image/Dockerfile); the line reports it either way.
        start = image_smoke.SCRIPT.index("if command -v agy")
        line = image_smoke.SCRIPT[start:image_smoke.SCRIPT.index("; fi", start) + 4]
        with tempfile.TemporaryDirectory() as empty:
            ran = subprocess.run(["/bin/sh", "-c", "set -eu; " + line], capture_output=True, text=True,
                                 env={"PATH": empty})
        self.assertEqual((ran.returncode, ran.stdout.strip()), (0, "agy absent"))

    def test_the_smoke_starts_each_claude_worker_mcp_server_as_configured(self):
        for name, server in claude_worker.MCP_SERVERS.items():
            # The exact command a worker's Claude Code runs, answering an MCP initialize.
            self.assertIn(shlex.join([server["command"], *server["args"]]), image_smoke.SCRIPT)
            self.assertIn(f"echo mcp {name} ok", image_smoke.SCRIPT)
        self.assertIn('"name":"Serena"', image_smoke.SCRIPT)
        self.assertIn('"name":"Playwright"', image_smoke.SCRIPT)
        self.assertIn('"name":"eyesol8"', image_smoke.SCRIPT)
        self.assertIn('"method":"initialize"', image_smoke.SCRIPT)
        # Playwright's server starts no browser until a tool call, so launch Chromium itself.
        self.assertIn("chromium.launch", image_smoke.SCRIPT)
        # Serena keeps its project data out of the checkout.
        self.assertIn("test ! -e /workspace/.serena", image_smoke.SCRIPT)

    def test_the_smoke_drives_an_eyesol8_xvfb_session(self):
        # The server starts no display until a tool call, so open one directly:
        # Xvfb starts, a screenshot is a PNG, and XTEST input is accepted.
        self.assertIn(image_smoke.EYESOL8_XVFB, image_smoke.SCRIPT)
        for check in ('backend="xvfb"', "s.screenshot()", "s.input(", "s.stop(", "eyesol8 xvfb ok"):
            self.assertIn(check, image_smoke.EYESOL8_XVFB)

    def test_the_smoke_runs_godot_on_xvfb_with_software_opengl(self):
        self.assertIn("godot --headless --version", image_smoke.SCRIPT)
        self.assertIn(image_smoke.GODOT_XVFB, image_smoke.SCRIPT)
        for check in ('"--rendering-driver", "opengl3"', 'backend="xvfb"', "llvmpipe", "godot xvfb ok"):
            self.assertIn(check, image_smoke.GODOT_XVFB)

    def test_success_prints_the_versions_and_removes_the_container(self):
        result = subprocess.CompletedProcess([], 0, "opencode 1.18.29\nclaude 2.1.289\n", "")
        with patch.object(isolation, "_run", return_value=result) as run, \
                patch.object(isolation, "stop_worker") as stop, \
                patch("builtins.print") as printed:
            image_smoke.main()
        name = run.call_args.args[0][run.call_args.args[0].index("--name") + 1]
        stop.assert_called_once_with(name)
        self.assertIn("opencode 1.18.29; claude 2.1.289", printed.call_args.args[0])

    def test_a_failed_check_fails_the_deploy_with_its_output(self):
        error = subprocess.CalledProcessError(127, ["docker"], output="", stderr="claude: not found")
        with patch.object(isolation, "_run", side_effect=error), \
                patch.object(isolation, "stop_worker") as stop, \
                patch("builtins.print") as printed:
            with self.assertRaises(SystemExit) as raised:
                image_smoke.main()
        self.assertEqual(str(raised.exception), "worker image smoke failed")
        self.assertIn("claude: not found", printed.call_args.args[0])
        stop.assert_called_once()

    def test_a_hung_container_fails_and_is_removed(self):
        with patch.object(isolation, "_run", side_effect=subprocess.TimeoutExpired(["docker"], 180)) as run, \
                patch.object(isolation, "stop_worker") as stop, patch("builtins.print"):
            with self.assertRaises(SystemExit):
                image_smoke.main()
        self.assertEqual(run.call_args.kwargs["timeout"], image_smoke.TIMEOUT_SECONDS)
        stop.assert_called_once()


if __name__ == "__main__":
    unittest.main()
