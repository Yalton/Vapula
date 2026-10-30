"""Log a provider in directly to the broker store: python3 -m broker.login claude|codex

The vendor CLI runs interactively in a disposable worker-image container whose
home is a throwaway directory. Only the resulting credential file is kept; it
is moved into the broker store and the rest of the throwaway home is deleted.
The login is never copied from another home, so the broker is the only refresher.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from fleet.subscription import write_json_atomically

SOURCES = {"claude": Path(".claude") / ".credentials.json", "codex": Path(".codex") / "auth.json"}
TARGETS = {"claude": ".credentials.json", "codex": "auth.json"}
# The CLI that handles the login is pinned: npx would otherwise fetch whatever
# version is latest at login time. Claude Code matches worker-image/Dockerfile.
CLAUDE_CLI = "@anthropic-ai/claude-code@2.1.289"
CODEX_CLI = "@openai/codex@0.160.0"


# The worker image's home (fleet.isolation.WORKER_HOME), not imported: the
# broker's own modules stay free of the controller's.
HOME = "/home/worker"


def command(provider: str, scratch: Path, image: str) -> list[str]:
    base = ["docker", "run", "-it", "--rm", "--user", f"{os.getuid()}:{os.getgid()}",
            "--mount", f"type=bind,src={scratch},dst={HOME}",
            "--env", f"HOME={HOME}", "--workdir", HOME]
    if provider == "claude":
        # Interactive session: run /login, complete it in a browser, then /exit.
        return base + ["--env", f"CLAUDE_CONFIG_DIR={HOME}/.claude",
                       "--entrypoint", "npx", image, "-y", CLAUDE_CLI]
    return base + ["--env", f"CODEX_HOME={HOME}/.codex",
                   "--entrypoint", "npx", image, "-y", CODEX_CLI, "login", "--device-auth"]


def _usable(provider: str, data: dict) -> bool:
    if provider == "claude":
        oauth = data.get("claudeAiOauth") or {}
        return bool(oauth.get("accessToken") and oauth.get("refreshToken"))
    tokens = data.get("tokens") or {}
    return bool(tokens.get("access_token") and tokens.get("refresh_token"))


def install(provider: str, scratch: Path, root: Path) -> Path:
    source = Path(scratch) / SOURCES[provider]
    try:
        data = json.loads(source.read_text())
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict) or not _usable(provider, data):
        raise RuntimeError(f"{provider} login produced no usable credential")
    home = Path(root) / provider
    home.mkdir(parents=True, exist_ok=True)
    home.chmod(0o700)
    Path(root).chmod(0o700)
    target = home / TARGETS[provider]
    write_json_atomically(target, data)
    source.unlink()
    return target


def main(argv: list[str]) -> int:
    if len(argv) != 1 or argv[0] not in SOURCES:
        print("usage: python3 -m broker.login claude|codex", file=sys.stderr)
        return 2
    provider = argv[0]
    home = Path(os.environ.get("FLEET_BROKER_HOME", str(Path.home() / "agent-fleet" / "broker")))
    image = os.environ.get("FLEET_AGENT_IMAGE", "fleet-worker:latest")
    home.mkdir(parents=True, exist_ok=True)
    home.chmod(0o700)
    scratch = Path(tempfile.mkdtemp(prefix=f"login-{provider}-", dir=home))
    try:
        if provider == "claude":
            print("In the Claude session: run /login, finish it in your browser, then /exit.")
        # The vendor CLI expects its config dir to exist; Codex refuses to
        # start when CODEX_HOME is missing.
        (scratch / SOURCES[provider].parent).mkdir(mode=0o700)
        subprocess.run(command(provider, scratch, image), check=False)
        target = install(provider, scratch, home / "credentials")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        if scratch.exists():
            print(f"warning: could not fully remove {scratch}; delete it by hand (it may hold login state)", file=sys.stderr)
    print(f"{provider} login stored at {target}. Restart is not needed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
