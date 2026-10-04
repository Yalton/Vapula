"""Disposable, least-privilege worker and verifier containers.

The controller is the only process that may hold credentials or talk to Docker.
Workers receive a single candidate checkout; verifiers receive a private copy of
that checkout and have no network.  This module deliberately uses the Docker
CLI so the controller has one auditable launch contract rather than inheriting
a long-lived shared container's mounts.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid


IMAGE = os.environ.get("FLEET_AGENT_IMAGE", "ghcr.io/openhands/agent-canvas:1.17.0")
DOCKER = os.environ.get("FLEET_DOCKER", "docker")
WORKER_TIMEOUT_SECONDS = int(os.environ.get("FLEET_WORKER_START_TIMEOUT", "45"))
VERIFY_TIMEOUT_SECONDS = int(os.environ.get("FLEET_VERIFY_TIMEOUT", "300"))
# Workers run on a dedicated bridge created by deploy.sh with inter-container
# traffic disabled, so no worker can reach another worker's agent server.
WORKER_NETWORK = os.environ.get("FLEET_WORKER_NETWORK", "fleet-workers")


# A worker's runtime decides how its status is read. Both run in the same
# hardened container under the same name prefix, so stop and reap are shared.
AGENT_SERVER = "agent-server"
OPENCODE = "opencode"
CLAUDE_CODE = "claude-code"


@dataclass(frozen=True)
class Worker:
    container: str
    endpoint: str
    key: str
    conversation: str
    runtime: str = AGENT_SERVER


def metadata(worker: Worker, conversation_key: str) -> dict[str, str]:
    """Serialize a worker handle for controller-owned durable state.

    ``conversation_key`` identifies the attempt type (normal, CI repair, or
    retained-candidate repair); the container connection facts deliberately use
    one stable set of names because only one worker may own a bead at a time.
    """
    values = {
        "worker_container": worker.container,
        "worker_endpoint": worker.endpoint,
        "worker_key": worker.key,
        conversation_key: worker.conversation,
    }
    if worker.runtime != AGENT_SERVER:
        values["worker_runtime"] = worker.runtime
    return values


def from_metadata(values: dict, conversation_key: str) -> Worker | None:
    """Restore a worker handle, returning ``None`` for incomplete legacy data."""
    fields = ("worker_container", "worker_endpoint", "worker_key", conversation_key)
    if not all(isinstance(values.get(field), str) and values[field] for field in fields):
        return None
    return Worker(values["worker_container"], values["worker_endpoint"],
                  values["worker_key"], values[conversation_key],
                  values.get("worker_runtime") or AGENT_SERVER)


def terminal_status(worker: Worker) -> str | None:
    """Return a terminal status, or ``None`` while the worker is still running."""
    if worker.runtime == OPENCODE:
        from fleet import opencode_worker  # Needs httpx; agent-server workers do not.
        return opencode_worker.terminal_status(worker)
    if worker.runtime == CLAUDE_CODE:
        from fleet import claude_worker
        return claude_worker.terminal_status(worker)
    try:
        status = worker_status(worker).upper()
    except (OSError, RuntimeError):
        result = subprocess.run([DOCKER, "inspect", "--format", "{{.State.Status}}", worker.container],
                                text=True, capture_output=True, check=False)
        status = result.stdout.strip().upper()
        if not status:
            status = "ERROR"
    # Docker reports a deliberately stopped detached worker as "exited".
    # The controller cannot ask that container's API for a conversation status,
    # but it must still reclaim and reconcile the candidate checkout.
    if status == "EXITED":
        status = "ERROR"
    return status if status in {"FINISHED", "STOPPED", "PAUSED", "ERROR", "FAILED"} else None


def _name(kind: str) -> str:
    return f"fleet-{kind}-{uuid.uuid4().hex[:16]}"


def new_worker_name() -> str:
    """Name a worker before launch so a broker grant can be keyed to it."""
    return _name("worker")


def _run(args: list[str], *, env: dict[str, str] | None = None,
         **kwargs) -> subprocess.CompletedProcess[str]:
    """Run docker; *env* adds the values that `env_args` names on its argv."""
    return subprocess.run([DOCKER, *args], text=True, capture_output=True, check=True,
                          env={**os.environ, **env} if env else None, **kwargs)


def env_args(values: dict[str, str]) -> list[str]:
    """`--env NAME` flags that make docker copy *values* from its own environment.

    The values themselves (grants, keys, prompts) must never be on the docker
    argv, where every local user can read them in the process list; the
    caller passes the same *values* as the docker process's environment.
    """
    return [arg for name in sorted(values) for arg in ("--env", name)]


def _hardening_args(name: str, workspace: Path, *, network: str, detached: bool) -> list[str]:
    """The complete container boundary. Keep this list intentionally explicit."""
    return [
        "run", *( ["--detach"] if detached else [] ),
        *( [] if detached else ["--rm"] ), "--name", name,
        "--network", network,
        # UID is the unprivileged image user; GID is the controller-owned
        # checkout group, made writable immediately before this launch.
        "--user", "10001:1000",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--pids-limit", "256", "--memory", "8g", "--cpus", "4",
        # The image maps shared libraries executable at startup, so a Docker
        # read-only root filesystem breaks the agent server.  Its writable
        # layer is nevertheless disposable; no host path besides /workspace is
        # mounted, and /home is an empty tmpfs rather than controller state.
        # This image resolves part of its runtime through its image-provided
        # /tmp; replacing it prevents libz from mapping.  It remains inside
        # the disposable container and is never a host mount.
        "--tmpfs", "/home/openhands:rw,nosuid,nodev,size=1g,uid=10001,gid=10001,mode=700",
        "--mount", f"type=bind,src={workspace},dst=/workspace",
        "--workdir", "/workspace",
    ]


# openhands-agent-server persists conversation state below its working
# directory at exactly this candidate-relative path.
RUNTIME_STATE = Path("workspace/conversations")


def is_runtime_path(path: Path) -> bool:
    """Return whether *path* is worker runtime state rather than source.

    Match only the exact runtime location; a project's own ``conversations``
    package elsewhere in the tree is ordinary source.
    """
    return path.parts[:len(RUNTIME_STATE.parts)] == RUNTIME_STATE.parts


def make_worker_writable(workspace: Path) -> None:
    """Grant the controller group write access to its freshly prepared checkout."""
    for directory, directories, files in os.walk(workspace):
        for name in [*directories, *files]:
            path = Path(directory) / name
            if not path.is_symlink():
                path.chmod(path.stat().st_mode | (0o070 if path.is_dir() else 0o060))
    workspace.chmod(workspace.stat().st_mode | 0o070)


def reclaim_candidate(workspace: str | Path) -> None:
    """Return a terminal worker checkout to the controller's ownership."""
    root = Path(workspace).resolve()
    foreign = any(path.stat(follow_symlinks=False).st_uid != os.getuid()
                  for directory, directories, files in os.walk(root)
                  for path in [Path(directory) / name for name in [*directories, *files]])
    if foreign:
        subprocess.run(["sudo", "chown", "-h", "-R", "-P",
                        f"{os.getuid()}:{os.getgid()}", str(root)],
                       text=True, capture_output=True, check=True)


def _endpoint(container: str) -> str:
    ports = json.loads(_run(["inspect", container, "--format", "{{json .NetworkSettings.Ports}}"]).stdout)
    binding = ports.get("8000/tcp")
    if not binding:
        raise RuntimeError(f"worker {container} has no published API port")
    return f"http://127.0.0.1:{binding[0]['HostPort']}"


def _request(endpoint: str, key: str, path: str, method: str = "GET", payload=None, timeout: float = 15):
    body = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(endpoint + path, data=body, method=method,
                                     headers={"X-Session-API-Key": key,
                                              "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"worker API {method} {path} -> {exc.code}: {exc.read().decode()}") from exc


def server_launch_args(name: str, checkout: Path, key: str,
                       env: dict[str, str] | None = None) -> tuple[list[str], dict[str, str]]:
    """One launch contract for workers and deployment readiness checks.

    Returns the docker argv and the environment values it forwards (see
    `env_args`); run it as `_run(args, env=values)`.
    """
    values = {**(env or {}), "OH_SESSION_API_KEYS_0": key, "SESSION_API_KEY": key}
    return _hardening_args(name, checkout, network=WORKER_NETWORK, detached=True) + [
        "--publish", "127.0.0.1::8000", *env_args(values),
        "--entrypoint", "/bin/sh", IMAGE, "-c",
        "umask 0007; git config --global --add safe.directory /workspace; "
        "exec openhands-agent-server --host 0.0.0.0 --port 8000",
    ], values


def start_worker(workspace: str | Path, payload: dict, *, name: str | None = None,
                 env: dict[str, str] | None = None) -> Worker:
    """Start a fresh agent server and immediately start its job.

    *env* carries only broker-issued values (a base URL and a per-worker
    token); no controller credential is ever passed to a worker.
    """
    checkout = Path(workspace).resolve()
    if not checkout.is_dir():
        raise RuntimeError(f"candidate workspace does not exist: {checkout}")
    name, key = name or _name("worker"), secrets.token_urlsafe(32)
    args, values = server_launch_args(name, checkout, key, env)
    _run(args, env=values)
    try:
        endpoint = _endpoint(name)
        deadline = time.monotonic() + WORKER_TIMEOUT_SECONDS
        while True:
            try:
                _request(endpoint, key, "/health")
                break
            except (OSError, RuntimeError):
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"worker {name} did not become ready")
                time.sleep(0.5)
        body = {**payload, "workspace": {"kind": "LocalWorkspace", "working_dir": "/workspace"}}
        conversation = _request(endpoint, key, "/api/conversations", "POST", body)["id"]
        try:
            _request(endpoint, key, f"/api/conversations/{conversation}/run", "POST")
        except RuntimeError as exc:
            # This server version starts a conversation on creation despite the
            # requested run=False.  Its explicit run endpoint is idempotent in
            # effect but reports 409 while that conversation is already active.
            if "409" not in str(exc):
                raise
        return Worker(name, endpoint, key, conversation)
    except BaseException as exc:
        logs = subprocess.run([DOCKER, "logs", "--tail", "80", name], text=True,
                              capture_output=True, check=False)
        detail = (logs.stdout + logs.stderr)[-8_000:]
        stop_worker(name)
        if detail:
            raise RuntimeError(f"{exc}\nworker logs:\n{detail}") from exc
        raise


def worker_status(worker: Worker) -> str:
    return str(_request(worker.endpoint, worker.key, f"/api/conversations/{worker.conversation}").get("execution_status") or "")


def container_state(container: str) -> str:
    """Docker's state for *container* ("running", "exited", ...), or "" if it is gone.

    Any other Docker failure raises RuntimeError: an unanswered inspect is not
    proof that the container is missing.
    """
    result = subprocess.run([DOCKER, "inspect", "--format", "{{.State.Status}}", container],
                            text=True, capture_output=True, check=False, timeout=20)
    if result.returncode == 0:
        return result.stdout.strip().lower()
    detail = result.stderr.lower()
    if "no such object" in detail or "no such container" in detail:
        return ""
    raise RuntimeError(f"could not inspect {container}: {result.stderr.strip()[:200]}")


def new_direct_name() -> str:
    """Name a messenger-owned worker; the scanner never lists this prefix."""
    return _name("direct")


def running_containers(prefix: str) -> set[str]:
    """Names of running containers starting with *prefix*, or none if Docker fails.

    A Docker failure must never abort a caller, so it is reported on one line
    and treated as "none seen": the caller then stops nothing.
    """
    try:
        result = _run(["ps", "--filter", f"name=^{prefix}", "--format", "{{.Names}}"])
    except (OSError, subprocess.SubprocessError) as exc:
        detail = (str(exc).splitlines() or [exc.__class__.__name__])[0]
        print(f"  docker: could not list running containers ({detail})", file=sys.stderr)
        return set()
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}


def running_workers() -> set[str]:
    """Names of every running scanner-owned worker container."""
    return running_containers("fleet-worker-")


def stop_worker(container: str) -> None:
    """Prove the exact worker container is gone before its claim may be reused.

    --volumes also removes the anonymous volumes the image declares, which
    would otherwise outlive every worker on the host.

    Removal is retried while the container is still there: a `docker run`
    killed by its timeout (a timed-out verifier) can leave the daemon still
    creating the container, so the first `rm` finds nothing and the
    container appears just after it.
    """
    def remove():
        subprocess.run([DOCKER, "rm", "--force", "--volumes", container],
                       text=True, capture_output=True, check=False, timeout=20)

    remove()
    deadline = time.monotonic() + 10
    while True:
        check = subprocess.run([DOCKER, "inspect", container],
                               text=True, capture_output=True, check=False, timeout=10)
        detail = check.stderr.lower()
        if check.returncode != 0 and ("no such object" in detail or
                                      "no such container" in detail):
            return
        if check.returncode != 0:
            raise RuntimeError(f"could not prove worker {container} stopped: {check.stderr[:200]}")
        if time.monotonic() >= deadline:
            raise RuntimeError(f"worker {container} remains after forced removal")
        time.sleep(0.2)
        remove()  # Idempotent; "removal already in progress" is harmless.


def verify(workspace: str | Path, command: str, *, timeout_seconds: float | None = None) -> tuple[bool, str]:
    """Run *command* in a fresh, network-isolated snapshot of a candidate."""
    if not isinstance(command, str) or not command.strip():
        return False, "verification command is empty"
    source = Path(workspace)
    with tempfile.TemporaryDirectory(prefix="fleet-verify-") as directory:
        snapshot = Path(directory) / "candidate"
        # Agent-server runtime conversations are not source artifacts and may
        # be unreadable after a worker exits. They are excluded from trusted
        # import as well, so never include them in the verifier snapshot.
        def ignore_runtime(directory, names):
            relative = Path(directory).relative_to(source)
            return {name for name in names if is_runtime_path(relative / name)}
        shutil.copytree(source, snapshot, symlinks=True, ignore=ignore_runtime)
        # Tests may legitimately mutate tracked fixture data.  The snapshot is
        # disposable, so grant the verifier's controller group write access
        # without changing the retained candidate source.
        make_worker_writable(snapshot)
        name = _name("verifier")
        args = _hardening_args(name, snapshot, network="none", detached=False) + [
            "--entrypoint", "/bin/sh", IMAGE, "-c", command,
        ]
        timeout = VERIFY_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
        try:
            process = subprocess.run([DOCKER, *args], text=True, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            stop_worker(name)
            output = ((exc.stdout or "") + (exc.stderr or ""))[-12000:]
            return False, f"{output}\nverification timed out after {timeout}s".strip()
        finally:
            stop_worker(name)
            # The verifier may create mode-0600 bytecode or fixture state as
            # UID 10001. Reclaim only this controller-created temporary tree
            # before TemporaryDirectory removes it; -h/-P never follows a
            # candidate-controlled symlink.
            subprocess.run(["sudo", "chown", "-h", "-R", "-P",
                            f"{os.getuid()}:{os.getgid()}", str(snapshot)],
                           text=True, capture_output=True, check=False)
        return process.returncode == 0, (process.stdout + process.stderr)[-12000:]
