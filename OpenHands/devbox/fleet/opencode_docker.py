"""Launch OpenCode inside the fleet's existing disposable Docker boundary."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import tempfile
import time

import httpx

from fleet import isolation
from fleet.opencode_client import OpenCodeClient

class OpenCodeCleanupUnconfirmed(RuntimeError):
    """A Docker create may still complete; the named container needs reconciliation."""

    def __init__(self, container: str, reason: str) -> None:
        self.container = container
        super().__init__(f"OpenCode container {container} cleanup unconfirmed: {reason}")


def _docker_command(args: list[str], timeout: float,
                    env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Bound the CLI and its process group without waiting on inherited pipes.

    *env* adds the values that `isolation.env_args` names on the argv.
    """
    if timeout <= 0:
        raise subprocess.TimeoutExpired([isolation.DOCKER, args[0]], timeout)
    with tempfile.TemporaryFile(mode="w+t") as stdout, tempfile.TemporaryFile(mode="w+t") as stderr:
        command = [isolation.DOCKER, *args]
        proc = subprocess.Popen(command, stdout=stdout, stderr=stderr, text=True, start_new_session=True,
                                env={**os.environ, **env} if env else None)
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=2)
            raise subprocess.TimeoutExpired([isolation.DOCKER, args[0]], timeout) from None
        stdout.seek(0)
        stderr.seek(0)
        result = subprocess.CompletedProcess(command, proc.returncode, stdout.read(), stderr.read())
        if result.returncode:
            # `docker run` stderr may echo the model config. Keep it out of
            # exception text and persisted launch failures.
            safe_stderr = "" if args[0] == "run" else result.stderr[:200]
            raise subprocess.CalledProcessError(result.returncode, [isolation.DOCKER, args[0]],
                                                stderr=safe_stderr)
        return result


def _remove_container(name: str, timeout: float = 12) -> None:
    """Try removal and verify absence within one cleanup deadline."""
    deadline = time.monotonic() + timeout
    try:
        _docker_command(["rm", "--force", "--volumes", name], min(6, deadline - time.monotonic()))
    except (OSError, subprocess.SubprocessError):
        pass  # Inspect determines whether removal succeeded despite its reply.
    while time.monotonic() < deadline:
        try:
            _docker_command(["inspect", name], min(2, deadline - time.monotonic()))
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or "").lower()
            if "no such object" in detail or "no such container" in detail:
                return
            raise OpenCodeCleanupUnconfirmed(name, detail[:200]) from exc
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise OpenCodeCleanupUnconfirmed(name, str(exc)) from exc
        time.sleep(0.2)
    raise OpenCodeCleanupUnconfirmed(name, "container still exists after removal deadline")


@dataclass(frozen=True)
class OpenCodeDockerWorker:
    container: str
    endpoint: str
    password: str

    def client(self) -> OpenCodeClient:
        return OpenCodeClient(self.endpoint, username="opencode", password=self.password)

    async def stop(self) -> None:
        await _finish_thread(_remove_container, self.container)


async def _finish_thread(function, *args):
    """Finish a Docker mutation before propagating caller cancellation."""
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            pass  # task.result() below preserves the original failure.
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


async def start_opencode_worker(
    workspace: str | Path,
    config_content: str,
    *,
    image: str | None = None,
    network: str | None = None,
    name: str | None = None,
    health_timeout: float = 30,
) -> OpenCodeDockerWorker:
    """Start a loopback-published, authenticated OpenCode server in one worker."""
    checkout = Path(workspace).resolve()
    if not checkout.is_dir():
        raise ValueError("worker workspace must exist")
    if not isinstance(json.loads(config_content), dict):
        raise ValueError("OpenCode configuration must be an object")
    if health_timeout <= 0:
        raise ValueError("health timeout must be positive")
    name = name or "fleet-opencode-" + secrets.token_hex(8)
    if not re.fullmatch(r"fleet-(?:opencode|direct|worker)-[a-zA-Z0-9_-]+", name):
        raise ValueError("invalid OpenCode worker name")
    password = secrets.token_urlsafe(32)
    values = {"OPENCODE_SERVER_PASSWORD": password, "OPENCODE_CONFIG_CONTENT": config_content}
    args = isolation._hardening_args(
        name, checkout, network=network or isolation.WORKER_NETWORK, detached=True
    ) + [
        "--publish", "127.0.0.1::4096",
        *isolation.env_args(values),
        "--entrypoint", "opencode",
        image or os.environ.get("FLEET_OPENCODE_IMAGE", isolation.IMAGE),
        "serve", "--hostname", "0.0.0.0", "--port", "4096",
    ]
    deadline = asyncio.get_running_loop().time() + health_timeout
    launch_uncertain = False
    try:
        # The named container may appear after a cancelled docker run call.
        # Wait for that mutation before deciding whether cleanup is needed.
        try:
            await _finish_thread(_docker_command, args,
                                 max(0, deadline - asyncio.get_running_loop().time()), values)
        except subprocess.TimeoutExpired:
            launch_uncertain = True
            raise
        ports = json.loads((await _finish_thread(
            _docker_command, ["inspect", name, "--format", "{{json .NetworkSettings.Ports}}"],
            max(0, deadline - asyncio.get_running_loop().time())
        )).stdout)
        binding = ports.get("4096/tcp")
        if not binding or binding[0].get("HostIp") not in ("127.0.0.1", "::1"):
            raise RuntimeError("OpenCode worker has no loopback-published port")
        endpoint = f"http://127.0.0.1:{binding[0]['HostPort']}"
        worker = OpenCodeDockerWorker(name, endpoint, password)
        async with httpx.AsyncClient(auth=httpx.BasicAuth("opencode", password), timeout=2) as http:
            while asyncio.get_running_loop().time() < deadline:
                try:
                    response = await http.get(endpoint + "/global/health")
                    if response.is_success:
                        return worker
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.25)
        raise TimeoutError("OpenCode Docker worker did not become healthy")
    except BaseException as original:
        try:
            await _finish_thread(_remove_container, name)
        except asyncio.CancelledError as cleanup_cancelled:
            if launch_uncertain:
                raise OpenCodeCleanupUnconfirmed(name, "docker run timed out during cancelled cleanup") from cleanup_cancelled
            raise
        except OpenCodeCleanupUnconfirmed as cleanup_error:
            raise cleanup_error from original
        if launch_uncertain:
            raise OpenCodeCleanupUnconfirmed(name, "docker run timed out; daemon creation may still complete") from original
        raise
