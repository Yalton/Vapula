"""Deployment gate: run the pinned worker image under the production hardening.

The container gets the same boundary as every worker and verifier
(isolation._hardening_args: UID 10001, GID 1000, no capabilities, tmpfs home,
the checkout mounted at /workspace) with no network, and must show that both
agent CLIs and the verifier toolchain run there, and that it can write both the
checkout and its home. Stdlib only: deploy.sh runs it with the host's python3.
"""

from __future__ import annotations

import subprocess
import tempfile
import uuid
from pathlib import Path

from . import isolation

TIMEOUT_SECONDS = 180
# Each line prints one fact; any failure stops the script nonzero.
SCRIPT = "; ".join([
    "set -eu",
    'test "$(id -u)" = 10001',
    'test "$(id -g)" = 1000',
    "umask 0007",
    "echo opencode $(opencode --version)",
    "echo claude $(claude --version)",
    "python3 --version",
    "python -m pytest --version",
    "git --version",
    "rg --version | head -n 1",
    "cargo --version",
    "rustc --version",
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
