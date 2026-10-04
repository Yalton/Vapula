"""Deployment gate: boot the pinned worker image with the production server args."""

from __future__ import annotations

import secrets
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from . import isolation


def main() -> None:
    name = f"fleet-image-smoke-{uuid.uuid4().hex[:12]}"
    key = secrets.token_urlsafe(32)
    launched = False
    with tempfile.TemporaryDirectory(prefix="fleet-image-smoke-") as directory:
        workspace = Path(directory)
        workspace.chmod(0o770)  # The production worker UID belongs to our GID.
        try:
            args, values = isolation.server_launch_args(name, workspace, key)
            isolation._run(args, env=values)
            launched = True
            deadline = time.monotonic() + isolation.WORKER_TIMEOUT_SECONDS
            while True:
                try:
                    endpoint = isolation._endpoint(name)
                    isolation._request(endpoint, key, "/health", timeout=2)
                    isolation._request(endpoint, key, "/api/conversations/search?limit=1", timeout=2)
                    break
                except (OSError, RuntimeError, subprocess.CalledProcessError):
                    if time.monotonic() >= deadline:
                        raise RuntimeError("worker server did not become API-ready") from None
                    time.sleep(0.5)
            unauthenticated = urllib.request.Request(endpoint + "/api/conversations/search?limit=1")
            try:
                with urllib.request.urlopen(unauthenticated, timeout=2):
                    pass
            except urllib.error.HTTPError as exc:
                if exc.code not in (401, 403):
                    raise RuntimeError("worker server returned unexpected auth status") from None
            else:
                raise RuntimeError("worker server allowed unauthenticated conversation access")
            if isolation._run(["inspect", name, "--format", "{{.State.Running}}"]).stdout.strip() != "true":
                raise RuntimeError("worker server exited after becoming ready")
            version = isolation._run(["exec", name, "opencode", "--version"]).stdout.strip()
            if not version:
                raise RuntimeError("worker image has no opencode")
            print(f"worker image smoke: server ready, authenticated, and running; opencode {version}")
        except BaseException:
            if launched:
                logs = isolation._run(["logs", "--tail", "40", name]).stdout
                print(logs[-4000:])
            raise SystemExit("worker image startup smoke failed") from None
        finally:
            if launched:
                isolation.stop_worker(name)


if __name__ == "__main__":
    main()
