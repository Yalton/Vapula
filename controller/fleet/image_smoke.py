"""Deployment gate: run the pinned worker image under the production hardening.

The container gets the same boundary as every worker and verifier
(isolation._hardening_args: UID 10001, GID 1000, no capabilities, tmpfs home,
the checkout mounted at /workspace) with no network, and must show that both
agent CLIs and the verifier toolchain run there, and that it can write both the
checkout and its home. Each MCP server a Claude Code worker gets must answer
an MCP initialize, started exactly as the worker's config starts it. Stdlib
only: deploy.sh runs it with the host's python3.
"""

from __future__ import annotations

import shlex
import subprocess
import tempfile
import uuid
from pathlib import Path

from . import claude_worker, isolation

TIMEOUT_SECONDS = 300
# An MCP initialize request; stdin then closes and the server exits.
MCP_INITIALIZE = ('{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18",'
                  '"capabilities":{},"clientInfo":{"name":"fleet-image-smoke","version":"1"}}}')
# The serverInfo name each server answers with.
MCP_NAMES = {"serena": "Serena", "playwright": "Playwright", "eyesol8": "eyesol8"}


def _mcp_check(name: str) -> str:
    """Start *name* as a worker does; its reply must name the server. Its
    stderr (logs) reaches the deploy output only when the smoke fails."""
    server = claude_worker.MCP_SERVERS[name]
    started = shlex.join([server["command"], *server["args"]])
    answer = shlex.quote('"name":"%s"' % MCP_NAMES[name])
    return (f"printf '%s\\n' {shlex.quote(MCP_INITIALIZE)} | timeout 120 {started}"
            f" | grep -q {answer}; echo mcp {name} ok")


# Playwright's server starts no browser until a tool call; launch its Chromium
# the way it will (headless, no sandbox) from the copy of Playwright it bundles.
CHROMIUM = ("NODE_PATH=/usr/local/lib/node_modules/@playwright/mcp/node_modules node -e "
            + shlex.quote("require('playwright-core').chromium.launch({args: ['--no-sandbox']})"
                          ".then(async b => { console.log('chromium ' + b.version()); await b.close(); })"
                          ".catch(e => { console.error(e.message); process.exit(1); })"))
# Eyesol8's server starts no display until a tool call; start an Xvfb session
# the way display_start(backend="xvfb") does, screenshot it and send input.
EYESOL8_XVFB = ("/opt/uv-tools/eyesol8/bin/python -c " + shlex.quote(
    'from eyesol8.session import Session\n'
    's = Session.start(["sleep", "60"], backend="xvfb", width=64, height=48)\n'
    'try:\n'
    '    assert s.screenshot().startswith(b"\\x89PNG"), "screenshot is not a PNG"\n'
    '    assert s.input([{"move": [10, 10]}, {"click": [10, 10]}]) == 2\n'
    'finally:\n'
    '    s.stop(grace_seconds=0)\n'
    'print("eyesol8 xvfb ok")'))
# Godot renders a frame on that same Xvfb backend: a throwaway project whose
# script quits after its first frame, run the way a worker runs a game.
GODOT_XVFB = ("/opt/uv-tools/eyesol8/bin/python -c " + shlex.quote(
    'import pathlib, tempfile\n'
    'from eyesol8.session import Session\n'
    'project = pathlib.Path(tempfile.mkdtemp())\n'
    '(project / "project.godot").write_text("config_version=5\\n")\n'
    '(project / "frame.gd").write_text("extends SceneTree\\n'
    'func _process(_delta):\\n\\tprint(\\"godot frame ok\\")\\n\\tquit()\\n\\treturn true\\n")\n'
    's = Session.start(["godot", "--audio-driver", "Dummy", "--rendering-driver", "opengl3",\n'
    '                   "--path", str(project), "-s", "frame.gd"], backend="xvfb", width=64, height=48)\n'
    'try:\n'
    '    s.wait_for_log("llvmpipe", timeout=60)\n'
    '    s.wait_for_log("godot frame ok", timeout=60)\n'
    'finally:\n'
    '    s.stop(grace_seconds=0)\n'
    'print("godot xvfb ok")'))
# A checkout with a plugin, seeded the way the worker start seeds it; the
# config load must finish with no network. The plugin directory is removed.
OPENCODE_PLUGIN_OFFLINE = (
    "mkdir -p /workspace/.opencode/plugins"
    " && echo 'export const Smoke = async () => ({})' > /workspace/.opencode/plugins/smoke.js"
    " && opencode-seed-deps /workspace/.opencode"
    " && timeout -k 5 60 opencode debug config >/dev/null"
    " && rm -rf /workspace/.opencode && echo opencode plugin offline ok")
# Each line prints one fact; any failure stops the script nonzero.
SCRIPT = "; ".join([
    "set -eu",
    'test "$(id -u)" = 10001',
    'test "$(id -g)" = 1000',
    "umask 0007",
    "echo opencode $(opencode --version)",
    "echo claude $(claude --version)",
    # Optional (worker-image/Dockerfile): an image without it leaves Antigravity unavailable.
    "if command -v agy >/dev/null; then echo agy $(agy --version); else echo agy absent; fi",
    'test "$AGY_CLI_DISABLE_AUTO_UPDATE" = 1',
    "python3 --version",
    "python -m pytest --version",
    'python -c "import xdist"',
    "git --version",
    "rg --version | head -n 1",
    *(_mcp_check(name) for name in claude_worker.MCP_SERVERS),
    "test ! -e /workspace/.serena",
    CHROMIUM,
    EYESOL8_XVFB,
    "echo godot $(godot --headless --version)",
    GODOT_XVFB,
    "vapula --help >/dev/null",
    # A repository plugin must not make OpenCode wait on a registry install
    # (opencode-seed-deps): offline, its config loads at once.
    OPENCODE_PLUGIN_OFFLINE,
    "cargo --version",
    "rustc --version",
    "go version",
    # An offline module test, the shape of a typical Go module's check.sh.
    'd=$(mktemp -d) && cd "$d" && printf "module smoke\\n\\ngo 1.26\\n" > go.mod'
    ' && printf "package smoke\\n\\nimport \\"testing\\"\\n\\nfunc TestOK(t *testing.T) {}\\n" > smoke_test.go'
    ' && test -z "$(gofmt -l .)" && go vet ./... && go test ./... && cd / && rm -rf "$d"',
    'python -c "import httpx, yaml, PIL, jsonschema"',
    'test "$CARGO_HOME" = /workspace/.fleet-cache/cargo',
    "touch /workspace/.fleet-image-smoke && rm /workspace/.fleet-image-smoke",
    'touch "$HOME/.fleet-image-smoke"',
    "echo uid $(id -u):$(id -g)",
])


def command(name: str, workspace: Path) -> list[str]:
    """The docker argv: production hardening, no network, the smoke script."""
    return isolation._hardening_args(name, workspace, network="none", detached=False) + [
        "--entrypoint", "/bin/sh", isolation.IMAGE, "-c", SCRIPT,
    ]


def main() -> None:
    name = f"fleet-image-smoke-{uuid.uuid4().hex[:12]}"
    with tempfile.TemporaryDirectory(prefix="fleet-image-smoke-") as directory:
        workspace = Path(directory)
        workspace.chmod(0o770)  # The production worker GID is our GID.
        try:
            result = isolation._run(command(name, workspace), timeout=TIMEOUT_SECONDS)
        except subprocess.CalledProcessError as exc:
            print(((exc.stdout or "") + (exc.stderr or ""))[-4000:])
            raise SystemExit("worker image smoke failed") from None
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(str(exc)[:500])
            raise SystemExit("worker image smoke failed") from None
        finally:
            isolation.stop_worker(name)
        print("worker image smoke: " + "; ".join(result.stdout.split("\n")).strip("; "))


if __name__ == "__main__":
    main()
