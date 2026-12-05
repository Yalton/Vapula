"""Launch OpenCode inside the fleet's existing disposable Docker boundary."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import time

import httpx

from fleet import isolation
from fleet.opencode_client import OpenCodeClient

NAME_PATTERN = r"fleet-(?:opencode|direct|worker|eval)-[a-zA-Z0-9_-]+"
# umask 0007, as for Claude Code workers (claude_worker.COMMAND): what the
# agent and its tools create stays writable by the controller's group, which
# the checkout is mounted with. Without it a Godot import left 0755 directories
# owned by UID 10001 that the controller could not remove. safe.directory
# accepts the controller-owned checkout: without it git refuses /workspace
# (dubious ownership), so the agent sees no repository and cannot commit.
# opencode-seed-deps (worker-image/) gives OpenCode's config directories the
# image's @opencode-ai/plugin install; without it a repository plugin holds
# every request until a registry install finishes, past the launch timeouts.
# An image built before it existed starts as before.
SERVE_COMMAND = ("umask 0007; git config --global --add safe.directory /workspace; "
                 "if command -v opencode-seed-deps >/dev/null; then opencode-seed-deps /workspace/.opencode; fi; "
                 "exec opencode serve --hostname 0.0.0.0 --port 4096")
# A timed-out `docker run` may still be committed by the daemon afterwards, so
# one proof of absence is not enough until this long after the name was noted.
SETTLE_SECONDS = 600
# Removal bounds (vap-djry). A loaded daemon took longer than the former fixed
# 12 s (6 s rm, 2 s per inspect). One Docker call may go unanswered for
# REMOVE_STEP_GUARD; the whole removal, retries included, ends by REMOVE_LIMIT.
REMOVE_STEP_GUARD = 15
REMOVE_LIMIT = 45
# One reconcile_unconfirmed pass starts another removal only while a whole
# REMOVE_LIMIT still fits in this budget (vap-0b71): the scanner's reap and
# Vapula's minute tick wait on the pass.
RECONCILE_BUDGET = 2 * REMOVE_LIMIT


class OpenCodeCleanupUnconfirmed(RuntimeError):
    """A Docker create may still complete; the named container needs reconciliation."""

    def __init__(self, container: str, reason: str, answered: bool = True) -> None:
        self.container = container
        # False when Docker's last reply never came: the daemon is hung, not
        # merely holding on to the container.
        self.answered = answered
        super().__init__(f"OpenCode container {container} cleanup unconfirmed: {reason}")


# Shared with claude_worker; kept under this name for existing callers.
_launch_diagnostic = isolation.launch_diagnostic


def unconfirmed_path() -> Path:
    """The controller-state file naming containers whose removal is unproven."""
    if os.environ.get("FLEET_OPENCODE_UNCONFIRMED"):
        return Path(os.environ["FLEET_OPENCODE_UNCONFIRMED"])
    state = os.environ.get("FLEET_STATE_DIR") or Path.home() / ".local/state/agent-fleet"
    return Path(state) / "opencode-unconfirmed.json"


@contextmanager
def _unconfirmed_names():
    """{name: first noted epoch}, rewritten atomically if the caller changes it.

    The scanner and Vapula share the file, so a sibling lock serializes them.
    """
    path = unconfirmed_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            names = json.loads(path.read_text())
        except (OSError, ValueError):
            names = {}
        if not isinstance(names, dict):
            names = {}
        before = dict(names)
        yield names
        if names != before:
            temp = path.with_name(path.name + ".tmp")
            temp.write_text(json.dumps(names, sort_keys=True))
            os.replace(temp, path)


def _unconfirmed(name: str, reason: str, answered: bool = True) -> OpenCodeCleanupUnconfirmed:
    """Note *name* for reconcile_unconfirmed, then describe the failure."""
    try:
        with _unconfirmed_names() as names:
            names.setdefault(name, time.time())
    except OSError as exc:  # Never mask the cleanup failure being reported.
        print(f"opencode: could not record unconfirmed container {name} ({exc})", file=sys.stderr)
    return OpenCodeCleanupUnconfirmed(name, reason, answered)


def reconcile_unconfirmed(settle_seconds: float = SETTLE_SECONDS,
                          budget: float = RECONCILE_BUDGET) -> list[str]:
    """Remove every noted container again; return the names now forgotten.

    A name is forgotten only once Docker proves it absent after SETTLE_SECONDS,
    when a timed-out create can no longer land. While Docker stays unanswered
    the names wait for the next reap pass.

    Each removal may take REMOVE_LIMIT, so the pass is bounded (vap-0b71): it
    stops at the first removal Docker left unanswered, since the names after
    it would hang the same way, and starts no removal that could end past
    *budget*. Names not reached stay noted for the next pass.
    """
    if not unconfirmed_path().exists():
        return []
    with _unconfirmed_names() as names:
        for name, noted in list(names.items()):
            if not re.fullmatch(NAME_PATTERN, name) or not isinstance(noted, (int, float)):
                del names[name]  # Never hand docker rm a name this module did not write.
        pending = dict(names)
    settled = []
    deadline = time.monotonic() + budget
    queue = sorted(pending.items())
    for index, (name, noted) in enumerate(queue):
        if time.monotonic() + REMOVE_LIMIT > deadline:
            print(f"opencode: reconcile budget spent; {len(queue) - index} noted container(s) "
                  "wait for the next pass", file=sys.stderr)
            break
        try:
            _remove_container(name)
        except OpenCodeCleanupUnconfirmed as exc:
            print(f"opencode: {exc}", file=sys.stderr)
            if not exc.answered:
                if index + 1 < len(queue):
                    print(f"opencode: Docker unanswered; {len(queue) - index - 1} more noted "
                          "container(s) wait for the next pass", file=sys.stderr)
                break
            continue
        if time.time() - noted >= settle_seconds:
            settled.append(name)
    if settled:
        with _unconfirmed_names() as names:
            for name in settled:
                names.pop(name, None)
    return settled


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
            # Docker may echo launch environment values. Persist the sanitized
            # daemon reason so exit 125 can be diagnosed from attempt detail.
            if args[0] == "run":
                raise RuntimeError(f"docker run exited {result.returncode}: "
                                   f"{_launch_diagnostic(result.stderr, env)}")
            safe_stderr = result.stderr[:200]
            raise subprocess.CalledProcessError(result.returncode, [isolation.DOCKER, args[0]],
                                                stderr=safe_stderr)
        return result


def _remove_container(name: str, step_guard: float = REMOVE_STEP_GUARD,
                      limit: float = REMOVE_LIMIT) -> None:
    """Remove *name* and prove it absent, retrying while Docker is slow.

    Each Docker call gets its own *step_guard* hang guard, so the window
    restarts whenever Docker replies; *limit* bounds the whole removal so a
    handoff tick or worker stop cannot hang (vap-djry). A slow or unreachable
    daemon is retried until *limit* (vap-xeky); a definite inspect error
    raises at once. While the container still exists, `docker rm` is repeated:
    a timed-out rm, or a create still landing, can leave it behind.
    """
    deadline = time.monotonic() + limit
    present = "container still exists after removal deadline"
    last_error = present
    seen = False  # Has an inspect shown the container still there?
    answered = True  # Did the last inspect get a reply?
    remove = True
    while True:
        if remove:
            try:
                _docker_command(["rm", "--force", "--volumes", name],
                                min(step_guard, deadline - time.monotonic()))
            except (OSError, subprocess.SubprocessError):
                pass  # Inspect determines whether removal succeeded despite its reply.
        guard = min(step_guard, deadline - time.monotonic())
        try:
            _docker_command(["inspect", name], guard)
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or "").lower()
            if "no such object" in detail or "no such container" in detail:
                return
            raise _unconfirmed(name, detail[:200]) from exc
        except (OSError, subprocess.TimeoutExpired) as exc:
            if guard > 0 or not seen:  # An inspect given no time proves no hang.
                last_error = f"{present}; last inspect: {exc}" if seen else str(exc)
                answered = False
            remove = False  # No proof it exists; ask again before removing again.
        else:
            last_error, seen, remove, answered = present, True, True, True
        if time.monotonic() >= deadline:
            raise _unconfirmed(name, last_error, answered)
        time.sleep(min(0.2, max(0, deadline - time.monotonic())))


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
    password: str | None = None,
    health_timeout: float = 30,
    handoff_socket_dir: str | Path | None = None,
    handoff_token: str | None = None,
    handoff_plugin: str | Path | None = None,
    compute_env: dict[str, str] | None = None,
) -> OpenCodeDockerWorker:
    """Start a loopback-published, authenticated OpenCode server in one worker."""
    checkout = Path(workspace).resolve()
    if not checkout.is_dir():
        raise ValueError("worker workspace must exist")
    if not isinstance(json.loads(config_content), dict):
        raise ValueError("OpenCode configuration must be an object")
    if health_timeout <= 0:
        raise ValueError("health timeout must be positive")
    strict = any(value is not None for value in (handoff_socket_dir, handoff_token, handoff_plugin))
    if strict and not all(value is not None for value in (handoff_socket_dir, handoff_token, handoff_plugin)):
        raise ValueError("strict handoff requires socket, token, and plugin")
    if strict:
        broker_dir = Path(handoff_socket_dir).resolve(strict=True)
        plugin_dir = Path(handoff_plugin).resolve(strict=True)
        if not broker_dir.is_dir() or not plugin_dir.is_dir() or not handoff_token:
            raise ValueError("invalid handoff broker or plugin")
        parsed = json.loads(config_content)
        if parsed.get("plugins") or parsed.get("mcp"):
            raise ValueError("strict handoff does not permit unreviewed plugins or MCP tools")
        parsed["plugins"] = ["/opt/vapula-handoff"]
        config_content = json.dumps(parsed)
    name = name or "fleet-opencode-" + secrets.token_hex(8)
    if not re.fullmatch(NAME_PATTERN, name):
        raise ValueError("invalid OpenCode worker name")
    password = password or secrets.token_urlsafe(32)
    if len(password) < 32:
        raise ValueError("worker password is too short")
    values = {**isolation.WORKER_PYTHON_ENV,
              "OPENCODE_SERVER_PASSWORD": password, "OPENCODE_CONFIG_CONTENT": config_content,
              **isolation.catalog_env(), **isolation.arc_env()}
    if compute_env and not strict:
        values.update(compute_env)
    if strict:
        values.update({"VAPULA_HANDOFF_SOCKET": "/run/vapula/handoff.sock",
                       "VAPULA_HANDOFF_TOKEN": handoff_token,
                       "OPENCODE_CONFIG_PROJECT_DISABLE": "1",
                       "OPENCODE_DISABLE_PROJECT_CONFIG": "1"})
    args = isolation._hardening_args(
        name, checkout, network=network or isolation.WORKER_NETWORK, detached=True,
        workspace_read_only=strict,
    ) + [
        "--publish", "127.0.0.1::4096",
        *(["--mount", f"type=bind,src={broker_dir},dst=/run/vapula,readonly,bind-recursive=disabled",
           "--mount", f"type=bind,src={plugin_dir},dst=/opt/vapula-handoff,readonly,bind-recursive=disabled"]
          if strict else []),
        *isolation.skills_mount(isolation.OPENCODE_SKILLS_MOUNT),
        *isolation.env_args(values),
        "--entrypoint", "/bin/sh",
        image or os.environ.get("FLEET_OPENCODE_IMAGE", isolation.IMAGE),
        "-c", SERVE_COMMAND,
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
                raise _unconfirmed(name, "docker run timed out during cancelled cleanup") from cleanup_cancelled
            raise
        except OpenCodeCleanupUnconfirmed as cleanup_error:
            raise cleanup_error from original
        if launch_uncertain:
            raise _unconfirmed(name, "docker run timed out; daemon creation may still complete") from original
        raise
