"""Disposable, least-privilege worker and verifier containers.

The controller is the only process that may hold credentials or talk to Docker.
Workers receive a single candidate checkout; verifiers receive a private copy of
that checkout and have no network.  This module deliberately uses the Docker
CLI so the controller has one auditable launch contract rather than inheriting
a long-lived shared container's mounts.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid


# deploy.sh builds worker-image/ as fleet-worker:latest and pins the units to
# the exact image ID through FLEET_AGENT_IMAGE (worker-image.env).
IMAGE = os.environ.get("FLEET_AGENT_IMAGE", "fleet-worker:latest")
DOCKER = os.environ.get("FLEET_DOCKER", "docker")
VERIFY_TIMEOUT_SECONDS = int(os.environ.get("FLEET_VERIFY_TIMEOUT", "300"))
# The last line of a verify that ran out of time (recovery.Verification.timed_out).
TIMED_OUT = "verification timed out after"
VERIFY_OUTPUT_LIMIT = 4 * 1024 * 1024
# `docker create` only prepares the container; it is not the verification.
CREATE_TIMEOUT_SECONDS = 60
CREATE_GRACE_SECONDS = 15
# A Created or Exited verifier older than this was leaked by its launch. Twice
# the longest verify_timeout_seconds a project may set (fleet/project.py).
STALE_VERIFIER_SECONDS = 7200
# A Python maintenance candidate verifies in the official image of the lowest
# Python minor it supports, never `latest`. Its dependencies are fetched first,
# with network, into a wheelhouse the networkless verifier installs from.
PYTHON_IMAGE = "python:{}-slim"
WORKER_PYTHON_ENV = {"PYTHONDONTWRITEBYTECODE": "1"}
PYTHON_ENV = ["--env", "HOME=/tmp", "--env", "PIP_DISABLE_PIP_VERSION_CHECK=1",
              "--env", "PIP_NO_CACHE_DIR=1", "--env", "PIP_NO_INPUT=1"]
WHEELHOUSE = "/wheelhouse"
# The controller writes the requirement lines; containers only read them.
PYTHON_REQUIREMENTS = "/fleet-requirements.txt"
# A cold pull of a slim image can outlast CREATE_TIMEOUT_SECONDS.
PULL_TIMEOUT_SECONDS = 900
# Manifests larger than this are not read (a lockfile is a few MB at most).
MANIFEST_LIMIT = 32 * 1024 * 1024
# When the prefetch fails, this one fixed wheel is fetched the same way. pip's
# output echoes the candidate's requirement text, so only this probe, which the
# candidate cannot influence, decides whether PyPI or the candidate is at fault.
PYPI_PROBE = "six==1.16.0"
PROBE_TIMEOUT_SECONDS = 120
_PIP_MISSING = re.compile(r"Could not find a version that satisfies the requirement (\S+)")
# Workers run on a dedicated bridge created by deploy.sh with inter-container
# traffic disabled, so no worker can reach another worker's server.
WORKER_NETWORK = os.environ.get("FLEET_WORKER_NETWORK", "fleet-workers")

# The worker user's home (worker-image/Dockerfile), an empty tmpfs at run
# time. It was /home/openhands before; images since link that path here, so a
# Vapula still running older code launches working workers on them. An image
# from before the rename still runs under this code, its home then outside the
# tmpfs and without OpenCode skills, until deploy builds the new one.
WORKER_HOME = "/home/worker"

# The shared fleet-skills checkout (settings.skills_dir) is mounted read-only.
# Never beneath ~/.claude: Docker would create that directory root-owned inside
# the tmpfs home, where Claude Code must write. Claude Code instead loads
# .claude/skills from a directory given to --add-dir; OpenCode reads
# ~/.agents/skills, whose parent nothing writes.
SKILLS_ADD_DIR = "/fleet-skills"
CLAUDE_SKILLS_MOUNT = SKILLS_ADD_DIR + "/.claude/skills"
OPENCODE_SKILLS_MOUNT = WORKER_HOME + "/.agents/skills"
FLEET_INSTRUCTIONS_FILE = "FLEET_INSTRUCTIONS.md"

# A worker's runtime decides how its status is read. All run in the same
# hardened container under the same name prefix, so stop and reap are shared.
OPENCODE = "opencode"
CLAUDE_CODE = "claude-code"
# Google's agy CLI (fleet/antigravity_worker.py), read from docker logs like Claude Code.
ANTIGRAVITY = "antigravity"
# Workers recorded before worker_runtime existed ran openhands-agent-server,
# which no image ships any more. Their status cannot be read, so it is ERROR:
# the controller stops them and reconciles their checkouts.
LEGACY = "agent-server"


@dataclass(frozen=True)
class Worker:
    container: str
    endpoint: str
    key: str
    conversation: str
    runtime: str = LEGACY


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
    if worker.runtime != LEGACY:
        values["worker_runtime"] = worker.runtime
    return values


def from_metadata(values: dict, conversation_key: str) -> Worker | None:
    """Restore a worker handle, returning ``None`` for incomplete legacy data.

    Metadata without ``worker_runtime`` predates it and names a LEGACY worker.
    """
    fields = ("worker_container", "worker_endpoint", "worker_key", conversation_key)
    if not all(isinstance(values.get(field), str) and values[field] for field in fields):
        return None
    return Worker(values["worker_container"], values["worker_endpoint"],
                  values["worker_key"], values[conversation_key],
                  values.get("worker_runtime") or LEGACY)


def terminal_status(worker: Worker) -> str | None:
    """Return a terminal status, or ``None`` while the worker is still running."""
    if worker.runtime == OPENCODE:
        from fleet import opencode_worker  # Needs httpx.
        return opencode_worker.terminal_status(worker)
    if worker.runtime == CLAUDE_CODE:
        from fleet import claude_worker
        return claude_worker.terminal_status(worker)
    if worker.runtime == ANTIGRAVITY:
        from fleet import antigravity_worker
        return antigravity_worker.terminal_status(worker)
    # LEGACY, or a runtime this controller does not know: nothing can read it.
    return "ERROR"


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


# Vapula stores the last 500 characters of a launch error as the attempt
# detail (engine._clean), after a "docker run exited N: " prefix.
LAUNCH_DIAGNOSTIC_LIMIT = 400
_DOCKER_HELP = re.compile(r"^(Run|See) 'docker \w+ --help'.*$", re.MULTILINE)


def launch_diagnostic(stderr: str | None, values: dict[str, str] | None) -> str:
    """Docker's reason for a failed launch, safe to store in an attempt's detail.

    Removes every value the launch forwarded through the environment (and
    strings inside an OpenCode config) plus credential-shaped pairs, drops
    Docker's help hint, and keeps the end: the daemon's reason follows any
    pull output.
    """
    detail = _DOCKER_HELP.sub("", stderr or "").strip()
    if values:
        # Flags such as CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 are not secrets, and
        # replacing every "1" would destroy the reason; credentials are long.
        secrets_to_hide = [value for value in values.values() if len(value) >= 8]
        for config in (values.get("OPENCODE_CONFIG_CONTENT"), values.get("FLEET_MCP_CONFIG")):
            if not config:
                continue
            try:
                def strings(value):
                    if isinstance(value, dict):
                        for nested in value.values():
                            yield from strings(nested)
                    elif isinstance(value, list):
                        for nested in value:
                            yield from strings(nested)
                    elif isinstance(value, str) and len(value) >= 8:
                        yield value
                secrets_to_hide.extend(strings(json.loads(config)))
            except ValueError:
                pass
        for value in sorted(set(secrets_to_hide), key=len, reverse=True):
            detail = detail.replace(value, "[redacted]")
    detail = re.sub(r"(?i)(authorization|api[_-]?key|token|password)\s*[:=]\s*\S+",
                    r"\1=[redacted]", detail)
    detail = re.sub(r"\n\s*\n+", "\n", detail)
    return detail[-LAUNCH_DIAGNOSTIC_LIMIT:] or "Docker returned no stderr"


def env_args(values: dict[str, str]) -> list[str]:
    """`--env NAME` flags that make docker copy *values* from its own environment.

    The values themselves (grants, keys, prompts) must never be on the docker
    argv, where every local user can read them in the process list; the
    caller passes the same *values* as the docker process's environment.
    """
    return [arg for name in sorted(values) for arg in ("--env", name)]


# Docker's default is 1024; shares only matter while CPUs are contended.
VERIFIER_CPU_SHARES = 2048


def host_mount_path(path: str | Path) -> Path:
    """Translate a container-local path under FLEET_CONTAINER_DATA_DIR to its host path
    (FLEET_HOST_DATA_DIR) when the controller runs inside Docker and spawns sibling
    containers through /var/run/docker.sock (vap-f19t). Returns *path* unchanged when unset."""
    container_root = os.environ.get("FLEET_CONTAINER_DATA_DIR", "").strip()
    host_root = os.environ.get("FLEET_HOST_DATA_DIR", "").strip()
    if not container_root or not host_root:
        return Path(path)
    resolved = Path(path).resolve()
    try:
        rel = resolved.relative_to(Path(container_root).resolve())
    except ValueError:
        return Path(path)
    return Path(host_root) / rel


def _hardening_args(name: str, workspace: Path, *, network: str, detached: bool,
                    create: bool = False, workspace_read_only: bool = False) -> list[str]:
    """The complete container boundary. Keep this list intentionally explicit.

    *create* yields `docker create` arguments instead of `docker run`: the
    container exists by name once the command returns, and its caller removes
    it explicitly.
    """
    if create:
        launch = ["create"]
    else:
        launch = ["run", *(["--detach"] if detached else []), *([] if detached else ["--rm"])]
    return [
        *launch, "--name", name,
        "--network", network,
        # UID is the unprivileged image user; GID is the controller-owned
        # checkout group, made writable immediately before this launch.
        "--user", "10001:1000",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--pids-limit", "256", "--memory", "8g", "--cpus", "4",
        # No core dumps: a crashing process (Playwright's Chromium) would
        # otherwise write a large core file into /workspace, the candidate.
        "--ulimit", "core=0",
        # The agent CLIs write caches and state under $HOME and /tmp, so the
        # root filesystem stays writable. Its writable layer is disposable; no
        # host path besides /workspace is mounted, and /home is an empty tmpfs
        # rather than controller state.
        "--tmpfs", f"{WORKER_HOME}:rw,nosuid,nodev,size=1g,uid=10001,gid=10001,mode=700",
        "--mount", f"type=bind,src={host_mount_path(workspace)},dst=/workspace" +
                   (",readonly,bind-recursive=disabled" if workspace_read_only else ""),
        "--workdir", "/workspace",
    ]


# The read-only Gitea catalog (catalog/server.py) that the search-first skill
# queries for reusable repositories. deploy.sh sets it on the controller only
# once the service answers, so a worker never gets a URL that is down.
CATALOG_ENV = "FLEET_CATALOG_URL"


def catalog_env() -> dict[str, str]:
    """The catalog URL for a worker's environment, or nothing when it is not deployed."""
    url = os.environ.get(CATALOG_ENV, "")
    return {CATALOG_ENV: url} if url.startswith("http://") else {}


ARC_SERVER_ENV = "ARC_SERVER_URL"
ARC_TOKEN_ENV = "ARC_AGENT_TOKEN"


def arc_env() -> dict[str, str]:
    """Arc governance server URL and agent token for a worker, when configured."""
    url = os.environ.get(ARC_SERVER_ENV, "").strip()
    if not (url.startswith("http://") or url.startswith("https://")):
        return {}
    out = {ARC_SERVER_ENV: url}
    token = os.environ.get(ARC_TOKEN_ENV, "").strip()
    if token:
        out[ARC_TOKEN_ENV] = token
    return out


def skills_mount(destination: str) -> list[str]:
    """`--mount` flags exposing the shared skills checkout at *destination*.

    A host without the checkout (before the repository is first cloned) gets
    no mount and one warning, so a worker still starts without fleet skills.
    """
    if os.environ.get("FLEET_SKILLS_REPO") == "":
        return []
    from fleet import settings
    source = settings.skills_dir()
    if not source.is_dir():
        print(f"  skills: no shared skills checkout at {source}; worker starts without fleet skills",
              file=sys.stderr)
        return []
    return ["--mount", f"type=bind,src={host_mount_path(source.resolve())},dst={destination},readonly"]


def fleet_instructions() -> str:
    """Headless global instructions synced into the shared skills checkout, or ''."""
    if os.environ.get("FLEET_SKILLS_REPO") == "":
        return ""
    from fleet import settings
    path = settings.skills_dir() / FLEET_INSTRUCTIONS_FILE
    try:
        return path.read_text(encoding="utf-8").strip() if path.is_file() else ""
    except OSError:
        return ""

# LEGACY openhands-agent-server workers persisted conversation state below
# their working directory at exactly this candidate-relative path. Kept so a
# checkout such a worker left behind is still reconciled without it.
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


def chown_cmd(path: str | Path) -> list[str]:
    """Return the chown command for *path*, omitting sudo when already root (Docker install, vap-pb23)."""
    prefix = [] if os.geteuid() == 0 else ["sudo"]
    return [*prefix, "chown", "-h", "-R", "-P", f"{os.getuid()}:{os.getgid()}", str(path)]


def reclaim_candidate(workspace: str | Path) -> None:
    """Return a terminal worker checkout to the controller's ownership."""
    root = Path(workspace).resolve()
    foreign = any(path.stat(follow_symlinks=False).st_uid != os.getuid()
                  for directory, directories, files in os.walk(root)
                  for path in [Path(directory) / name for name in [*directories, *files]])
    if foreign:
        subprocess.run(chown_cmd(root), text=True, capture_output=True, check=True)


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
    """Name a Vapula-owned worker; the scanner never lists this prefix."""
    return _name("direct")


def new_eval_name() -> str:
    """Name a prompt-bench worker (controller/evals); neither reaper lists this prefix."""
    return _name("eval")


def container_states(containers) -> dict[str, str]:
    """container_state for many containers in one Docker call: name -> state, "" if gone.

    Like container_state, a Docker failure raises RuntimeError rather than
    reporting every container missing.
    """
    result = subprocess.run([DOCKER, "ps", "-a", "--format", "{{.Names}}\t{{.State}}"],
                            text=True, capture_output=True, check=False, timeout=20)
    if result.returncode != 0:
        raise RuntimeError(f"could not list containers: {result.stderr.strip()[:200]}")
    known = {}
    for line in result.stdout.splitlines():
        name, _, state = line.partition("\t")
        if name.strip():
            known[name.strip()] = state.strip().lower()
    return {name: known.get(name, "") for name in containers}


def live_mount_sources() -> set[Path]:
    """Host paths bind-mounted by every container that runs or is about to.

    Created, running, paused and restarting containers count: a verifier is
    created before it starts. A Docker failure raises RuntimeError, since an
    unanswered listing is not proof that nothing mounts a path.
    """
    statuses = ("created", "running", "paused", "restarting")
    listed = subprocess.run([DOCKER, "ps", "-q", "--no-trunc",
                             *[arg for status in statuses for arg in ("--filter", f"status={status}")]],
                            text=True, capture_output=True, check=False, timeout=20)
    if listed.returncode != 0:
        raise RuntimeError(f"could not list containers: {listed.stderr.strip()[:200]}")
    ids = listed.stdout.split()
    if not ids:
        return set()
    inspected = subprocess.run([DOCKER, "inspect", "--format", "{{range .Mounts}}{{.Source}}\n{{end}}", *ids],
                               text=True, capture_output=True, check=False, timeout=30)
    if inspected.returncode != 0:
        raise RuntimeError(f"could not inspect containers: {inspected.stderr.strip()[:200]}")
    return {Path(line.strip()) for line in inspected.stdout.splitlines() if line.strip()}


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


def container_error_detail(container: str) -> str:
    """Best-effort exit code, OOM status, and tail log lines for a failed worker container (vap-h1bh).

    Uses ``DOCKER`` so unit tests shielded by ``fleet_test_guard`` never touch the host daemon
    and cleanly receive ``""``.
    """
    if not container:
        return ""
    parts: list[str] = []
    try:
        inspected = subprocess.run(
            [DOCKER, "inspect", "--format", "{{.State.ExitCode}}\t{{.State.OOMKilled}}\t{{.State.Error}}", container],
            text=True, capture_output=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if inspected.returncode != 0:
        return ""
    fields = (inspected.stdout.strip() or "").split("\t")
    exit_code = fields[0].strip() if len(fields) > 0 else ""
    oom = fields[1].strip().lower() == "true" if len(fields) > 1 else False
    state_err = fields[2].strip() if len(fields) > 2 else ""
    if oom:
        parts.append(f"container OOMKilled (exit {exit_code or 137})")
    elif exit_code and exit_code != "0":
        parts.append(f"container exited {exit_code}")
    if state_err:
        parts.append(state_err[:200])
    try:
        logged = subprocess.run(
            [DOCKER, "logs", "--tail", "8", container],
            text=True, capture_output=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        logged = None
    if logged is not None and logged.returncode == 0:
        combined = "\n".join(s for s in (logged.stderr, logged.stdout) if s)
        tail_lines = [line.strip() for line in combined.splitlines() if line.strip()][-3:]
        if tail_lines:
            parts.append(" | ".join(tail_lines)[:300])
    return "; ".join(parts)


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
            # An Antigravity worker's copy of the sign-in dies with it (no-op for any other worker).
            from fleet import antigravity
            antigravity.remove_home(None, container)
            return
        if check.returncode != 0:
            raise RuntimeError(f"could not prove worker {container} stopped: {check.stderr[:200]}")
        if time.monotonic() >= deadline:
            raise RuntimeError(f"worker {container} remains after forced removal")
        time.sleep(0.2)
        remove()  # Idempotent; "removal already in progress" is harmless.


def _await_container(name: str, seconds: float) -> None:
    """Wait up to *seconds* for a container whose creation is in flight to appear."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        check = subprocess.run([DOCKER, "inspect", name],
                               text=True, capture_output=True, check=False, timeout=10)
        if check.returncode == 0:
            return
        time.sleep(0.5)


def _docker_created_at(value: str) -> float | None:
    """Epoch seconds from `docker ps` CreatedAt ("2026-10-04 10:00:00 +0000 UTC")."""
    try:
        return datetime.strptime(" ".join(value.split()[:3]), "%Y-%m-%d %H:%M:%S %z").timestamp()
    except ValueError:
        return None


def reap_stale_verifiers(max_age_seconds: float = STALE_VERIFIER_SECONDS) -> list[str]:
    """Remove verifier, Go vendor, Python prefetch and live-check containers left behind too long.

    Verifier names are controller-owned and a live verifier is Running, or
    Created/Exited only for the seconds around its run. One older than
    *max_age_seconds* (well beyond the verify timeout) was leaked by an
    interrupted launch. A Docker failure removes nothing.
    """
    try:
        listing = _run(["ps", "--all", "--filter", "name=^fleet-",
                        "--filter", "status=created", "--filter", "status=exited",
                        "--filter", "status=running",
                        "--format", "{{.Names}}\t{{.CreatedAt}}"])
    except (OSError, subprocess.SubprocessError) as exc:
        detail = (str(exc).splitlines() or [exc.__class__.__name__])[0]
        print(f"  docker: could not list stale verifier and live-check containers ({detail})", file=sys.stderr)
        return []
    now = time.time()
    removed = []
    for line in listing.stdout.splitlines():
        name, _, created = line.partition("\t")
        name, created_at = name.strip(), _docker_created_at(created)
        if (not name.startswith(("fleet-verifier-", "fleet-go-vendor-", "fleet-py-prefetch-",
                                 "fleet-py-probe-", "fleet-live-check-"))
                or created_at is None):
            continue
        if now - created_at < max_age_seconds:
            continue
        try:
            stop_worker(name)
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            print(f"  could not remove stale container {name} ({exc})", file=sys.stderr)
            continue
        removed.append(name)
    return removed


class InfrastructureError(RuntimeError):
    """Docker, PyPI or endoflife.date failed, not the candidate: retry it later."""


def pull_missing(image, docker=None):
    """Pull *image* unless the host has it, with PULL_TIMEOUT_SECONDS of its own.

    A cold pull can outlast the timeout of the run that needs the image, so it
    is paid here, before that run, and kept afterwards so a retry need not pay
    it again. A failed or slow pull raises InfrastructureError.
    """
    docker = docker or DOCKER
    present = subprocess.run([docker, "image", "inspect", image], text=True,
                             capture_output=True, check=False, timeout=20).returncode == 0
    if present:
        return
    try:
        subprocess.run([docker, "pull", "--quiet", image], text=True, capture_output=True,
                       check=True, timeout=PULL_TIMEOUT_SECONDS)
    except subprocess.CalledProcessError as exc:
        raise InfrastructureError(f"could not pull {image}: {(exc.stderr or '')[-500:]}") from None
    except subprocess.TimeoutExpired:
        raise InfrastructureError(f"pulling {image} took over {PULL_TIMEOUT_SECONDS}s") from None


def _snapshot_reader(snapshot: Path):
    """read_file and list_files over a snapshot that refuse to leave it through a link."""
    root = snapshot.resolve()

    def inside(path: str) -> Path:
        target = (snapshot / path).resolve()
        if target != root and root not in target.parents:
            raise ValueError(f"{path} points outside the candidate")
        return target

    def read_bytes(path):
        target = inside(path)
        if not target.is_file():  # regular files only: never a FIFO or a device
            return None
        if target.stat().st_size > MANIFEST_LIMIT:
            raise ValueError(f"{path} is larger than {MANIFEST_LIMIT} bytes")
        return target.read_bytes()

    def read_file(path):
        data = read_bytes(path)
        return None if data is None else data.decode()

    def list_files(directory):
        target = inside(directory) if directory else root
        if not target.is_dir():
            return None
        prefix = f"{directory}/" if directory else ""
        return sorted(prefix + item.name for item in target.iterdir() if item.is_file())
    read_file.read_bytes = read_bytes
    return read_file, list_files


def _runtime_python(read_file, list_files) -> tuple[str | None, str]:
    """(minor, source) of the Python the repository runs on, or (None, "") when it does not say.

    .python-version, then runtime.txt, then the lowest python image its
    Dockerfiles build FROM. A hint without a minor ("system", python:3) says nothing.
    """
    from . import maintenance_host
    text = read_file(".python-version") or ""
    for line in text.splitlines():
        match = re.match(r"(\d+)\.(\d+)(?:\.\d+)?\s*$", line.strip())
        if match:
            return f"{match.group(1)}.{match.group(2)}", ".python-version"
    match = re.match(r"\s*python-(\d+)\.(\d+)", read_file("runtime.txt") or "")
    if match:
        return f"{match.group(1)}.{match.group(2)}", "runtime.txt"
    minors = []
    for row in maintenance_host.host_components(read_file, list_files).components:
        match = re.fullmatch(r"(\d+)\.(\d+)(?:\.\d+)?", row.version)
        if row.component == "docker-image:python" and match:
            minors.append((int(match.group(1)), int(match.group(2))))
    if minors:
        return "%d.%d" % min(minors), "Dockerfile"
    return None, ""


def python_image(snapshot: Path, today=None) -> str:
    """The pinned image for a Python candidate: its lowest supported minor.

    Without requires-python (or Poetry's or the Pipfile's equivalent) it is the
    Python the repository runs on (_runtime_python), and without that the
    newest CPython endoflife.date lists as supported. A minor that is not a
    released CPython (`>=3.99`) or a manifest that cannot be read raises
    ValueError, the candidate's fault; endoflife.date not answering raises
    InfrastructureError.
    """
    from datetime import date
    from . import eol, maintenance_python
    read_file, list_files = _snapshot_reader(snapshot)
    minor, source = maintenance_python.lowest_python(read_file), "requires-python"
    if minor is None:
        minor, source = _runtime_python(read_file, list_files)
    today = today or date.today()
    try:
        released = [str(row.get("cycle")) for row in eol.client().cycles("python")
                    if isinstance(row, dict) and eol._released(row, today)]
        newest = eol.client().newest_stable("python", today) if minor is None else None
    except Exception as exc:  # noqa: BLE001 - the feed, not the candidate
        raise InfrastructureError(f"endoflife.date did not answer for CPython: {exc}") from None
    if minor is None:
        minor = str((newest or {}).get("cycle") or "")
        if not re.fullmatch(r"\d+\.\d+", minor):
            raise InfrastructureError(f"no supported CPython release is known ({minor or 'none'})")
    elif minor not in released:
        # Released but end-of-life minors still have images; an unreleased one never does.
        raise ValueError(f"{source} asks for {minor}, which is not a released CPython")
    return PYTHON_IMAGE.format(minor)


def _reclaim(path: Path) -> None:
    """Take back files a container wrote as UID 10001; -h/-P never follows a candidate link."""
    if os.geteuid() == 10001:
        return
    subprocess.run(chown_cmd(path), text=True, capture_output=True, check=False)


def _python_manifests(snapshot: Path) -> dict[str, bytes | None]:
    """Bytes of every lockfile and dependency declaration, to prove the prefetch left them alone.

    Read through the snapshot reader: never a link out of it, a FIFO or a device.
    """
    from . import maintenance_python
    read_file, list_files = _snapshot_reader(snapshot)
    names = {*maintenance_python.LOCKFILES, *maintenance_python.DECLARATION_FILES,
             *(maintenance_python.requirements_files(list_files) or ())}
    return {name: read_file.read_bytes(name) for name in sorted(names)}


def _python_prefetch(snapshot: Path, wheelhouse: Path, requirements: Path, image: str,
                     timeout: float) -> tuple[str | None, bool, bool]:
    """Download the candidate's dependencies as wheels into *wheelhouse*, with network.

    The prefetch container never sees the candidate: only the wheelhouse and
    the controller-written requirement lines are mounted, its working
    directory is /tmp and pip runs isolated (-I), so nothing from the
    checkout can be imported. --only-binary :all: means no source build
    runs either. Returns (candidate failure or None, whether the lines are a
    complete pinned set, whether there are any lines). Raises
    InfrastructureError when PyPI or Docker is the problem rather than the
    candidate; after a failed download only _pypi_answers decides that.
    """
    from . import maintenance_python
    read_file, list_files = _snapshot_reader(snapshot)
    try:
        manifests = _python_manifests(snapshot)
        lines, complete = maintenance_python.wheelhouse_requirements(read_file, list_files)
    except ValueError as exc:
        return f"Python dependencies could not be read: {exc}", False, False
    requirements.write_text("".join(f"{line}\n" for line in lines))
    if not lines:
        return None, complete, False
    wheelhouse.mkdir()
    make_worker_writable(wheelhouse)
    hashed = any("--hash=" in line for line in lines)
    name = _name("py-prefetch")
    host_wheelhouse = host_mount_path(wheelhouse)
    args = _hardening_args(name, wheelhouse, network="bridge", detached=False, create=True)
    args[args.index(f"type=bind,src={host_wheelhouse},dst=/workspace")] = \
        f"type=bind,src={host_wheelhouse},dst={WHEELHOUSE}"
    args[args.index("--workdir") + 1] = "/tmp"
    args += [
        *PYTHON_ENV, "--mount", f"type=bind,src={host_mount_path(requirements)},dst={PYTHON_REQUIREMENTS},readonly",
        "--entrypoint", "/bin/sh", image, "-c",
        f"umask 0007; python -I -m pip download --only-binary :all: "
        f"{'--no-deps ' if complete else ''}{'--require-hashes ' if hashed else ''}"
        f"-r {PYTHON_REQUIREMENTS} -d {WHEELHOUSE}",
    ]
    created = False
    try:
        try:
            subprocess.run([DOCKER, *args], text=True, capture_output=True, check=True,
                           timeout=CREATE_TIMEOUT_SECONDS)
            created = True
        except subprocess.TimeoutExpired:
            raise InfrastructureError("Python prefetch container could not be created in time") from None
        except subprocess.CalledProcessError as exc:
            raise InfrastructureError("Python prefetch container failed: "
                                      + (exc.stderr or "")[-2000:]) from None
        try:
            fetched = subprocess.run([DOCKER, "start", "--attach", name], text=True,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        except subprocess.TimeoutExpired:
            # Huge pins can outlast any limit; only the probe says whose fault it is.
            fetched = subprocess.CompletedProcess([], 124, "", f"prefetch timed out after {timeout}s")
    finally:
        if not created:
            _await_container(name, CREATE_GRACE_SECONDS)
        stop_worker(name)
        _reclaim(wheelhouse)
    output = fetched.stdout + fetched.stderr
    if fetched.returncode:
        if not _pypi_answers(wheelhouse.parent, image):
            raise InfrastructureError("PyPI did not answer the Python prefetch: " + output[-1000:])
        missing = _PIP_MISSING.search(output)
        if missing:
            return (f"{missing.group(1)} has no wheel for {image.split(':')[1].split('-')[0]} "
                    "on PyPI; source builds are not run\n" + output[-2000:]), complete, True
        return "Python dependency prefetch failed: " + output[-2000:], complete, True
    try:
        if _python_manifests(snapshot) != manifests:
            return "Python prefetch changed the submitted lockfile or requirements", complete, True
    except ValueError as exc:
        return f"Python dependencies could not be read: {exc}", complete, True
    return None, complete, True


def _pypi_answers(directory: Path, image: str) -> bool:
    """Whether PyPI serves one fixed wheel to the prefetch's own container setup.

    Nothing from the candidate takes part: an empty mount, a fixed requirement.
    A probe that cannot run at all counts as PyPI not answering.
    """
    probe = directory / "probe"
    probe.mkdir(exist_ok=True)
    make_worker_writable(probe)
    name = _name("py-probe")
    args = _hardening_args(name, probe, network="bridge", detached=False, create=True)
    args[args.index("--workdir") + 1] = "/tmp"
    args += [*PYTHON_ENV, "--entrypoint", "/bin/sh", image, "-c",
             f"python -I -m pip download --only-binary :all: --no-deps -d /tmp/probe {PYPI_PROBE}"]
    created = False
    try:
        subprocess.run([DOCKER, *args], text=True, capture_output=True, check=True,
                       timeout=CREATE_TIMEOUT_SECONDS)
        created = True
        return subprocess.run([DOCKER, "start", "--attach", name], text=True, capture_output=True,
                              timeout=PROBE_TIMEOUT_SECONDS).returncode == 0
    except (subprocess.SubprocessError, OSError):
        return False
    finally:
        if not created:
            _await_container(name, CREATE_GRACE_SECONDS)
        stop_worker(name)


# Test runners print elapsed time even when they report identical failures (vap-v352).
_ELAPSED = re.compile(
    r"(?m)^(Ran \d+ tests? in |[= ]*(?:\d+ [\w -]+, )*\d+ [\w -]+ in )"
    r"\d+(?:\.\d+)?s(?=[ =]*$)"
)


_POOL_VERIFIER = None


def set_pool_verifier(verifier):
    """Register an optional compute-pool verifier for verify_with_status (vap-oq6f.15).

    *verifier* is called as verifier(snapshot, command, timeout_seconds=timeout,
    output_limit=VERIFY_OUTPUT_LIMIT, output_digest=output_digest) and returns either a
    (passed, detail, returncode, digest) tuple or None to fall back to local Docker.
    """
    global _POOL_VERIFIER
    _POOL_VERIFIER = verifier


def output_digest(text: str) -> str:
    """SHA-256 of a verifier's whole output with elapsed times masked, to compare two runs."""
    return hashlib.sha256(_ELAPSED.sub(r"\1<elapsed>", text.strip()).encode()).hexdigest()


def verify(workspace: str | Path, command: str, *, timeout_seconds: float | None = None,
           ecosystem: str | None = None, evidence_dir: Path | None = None) -> tuple[bool, str]:
    """Run a verifier and return its verdict and diagnostic."""
    passed, detail, _, _ = verify_with_status(workspace, command, timeout_seconds=timeout_seconds,
                                          ecosystem=ecosystem, evidence_dir=evidence_dir)
    return passed, detail


def verify_with_status(workspace: str | Path, command: str, *, timeout_seconds: float | None = None,
                       ecosystem: str | None = None,
                       evidence_dir: Path | None = None) -> tuple[bool, str, int | None, str | None]:
    """Run *command* in a fresh, network-isolated snapshot of a candidate.

    *ecosystem* is a maintenance candidate's enrolled ecosystem. Only "python"
    changes anything: the dependencies are prefetched into a wheelhouse and the
    command runs in a pinned Python image after an offline install. Everything
    else verifies in the worker image as it always has. The exit status is
    available only when the verifier command ran to completion.
    """
    if not isinstance(command, str) or not command.strip():
        return False, "verification command is empty", None, None
    source = Path(workspace)
    with tempfile.TemporaryDirectory(prefix="fleet-verify-") as directory:
        snapshot = Path(directory) / "candidate"
        # LEGACY runtime conversations are not source artifacts and may
        # be unreadable after a worker exits. They are excluded from trusted
        # import as well, so never include them in the verifier snapshot.
        def ignore_runtime(directory, names):
            relative = Path(directory).relative_to(source)
            return {name for name in names if is_runtime_path(relative / name)
                    or (evidence_dir is not None and relative == Path(".") and name == ".fleet-evidence")}
        shutil.copytree(source, snapshot, symlinks=True, ignore=ignore_runtime)
        # Tests may legitimately mutate tracked fixture data.  The snapshot is
        # disposable, so grant the verifier's controller group write access
        # without changing the retained candidate source.
        make_worker_writable(snapshot)
        if (snapshot / "vendor").is_symlink():
            return False, "Go vendor directory cannot be a symlink", None, None
        timeout = VERIFY_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
        needs_go_vendor = ((snapshot / "go.mod").is_file() and "go test" in command
                           and not (snapshot / "vendor").exists())
        pool_fn = _POOL_VERIFIER
        if pool_fn is not None and ecosystem != "python" and evidence_dir is None and not needs_go_vendor:
            try:
                pool_result = pool_fn(snapshot, command, timeout_seconds=timeout,
                                      output_limit=VERIFY_OUTPUT_LIMIT, output_digest=output_digest)
            except Exception:  # noqa: BLE001 - pool failures fall back to local verify
                pool_result = None
            if pool_result is not None:
                return pool_result
        image, script, python_mounts = IMAGE, "umask 0007; " + command, []
        if ecosystem == "python":
            try:
                image = python_image(snapshot)
            except ValueError as exc:  # the candidate's manifest; endoflife.date errors propagate
                return False, f"no Python image for this candidate: {exc}", None, None
            # Outside the verify timeout the scan's deadline allows. Only the
            # lowest supported minor of each project is pulled: a few slim
            # images at most.
            pull_missing(image)
            wheelhouse = Path(directory) / "wheelhouse"
            requirements = Path(directory) / "requirements.txt"
            failure, complete, any_lines = _python_prefetch(snapshot, wheelhouse, requirements,
                                                            image, timeout)
            if failure:
                return False, failure, None, None
            python_mounts = ["--mount", f"type=bind,src={host_mount_path(requirements)},dst={PYTHON_REQUIREMENTS},readonly"]
            install = ""
            if any_lines:
                python_mounts += ["--mount", f"type=bind,src={host_mount_path(wheelhouse)},dst={WHEELHOUSE},readonly"]
                install = (f"/tmp/venv/bin/python -I -m pip install --quiet --no-index "
                           f"--find-links {WHEELHOUSE} {'--no-deps ' if complete else ''}"
                           f"-r {PYTHON_REQUIREMENTS} && ")
            script = ("umask 0007; python -I -m venv /tmp/venv && " + install
                      + "true || { echo 'offline install from the prefetched wheelhouse failed' >&2; "
                      "exit 1; }; export PATH=/tmp/venv/bin:$PATH; " + command)
        elif ((snapshot / "go.mod").is_file() and "go test" in command
                and not (snapshot / "vendor").exists()):
            manifests = {item: (snapshot / item).read_bytes() if (snapshot / item).exists()
                         else None for item in ("go.mod", "go.sum")}
            vendor_name = _name("go-vendor")
            vendor_args = _hardening_args(vendor_name, snapshot, network="bridge",
                                          detached=False, create=True) + [
                "--env", "HOME=/tmp", "--env", "GOTOOLCHAIN=local",
                "--env", "GOPROXY=https://proxy.golang.org", "--env", "GOSUMDB=sum.golang.org",
                "--env", "GOPRIVATE=", "--env", "GONOSUMDB=",
                "--env", "GOCACHE=/tmp/go-cache", "--env", "GOMODCACHE=/tmp/go-modules",
                "--entrypoint", "/bin/sh", IMAGE, "-c", "umask 0007; go mod vendor",
            ]
            created = False
            try:
                try:
                    subprocess.run([DOCKER, *vendor_args], text=True, capture_output=True,
                                   check=True, timeout=CREATE_TIMEOUT_SECONDS)
                    created = True
                except subprocess.TimeoutExpired:
                    _await_container(vendor_name, CREATE_GRACE_SECONDS)
                    return False, "Go module vendoring container could not be created in time", None, None
                except subprocess.CalledProcessError as exc:
                    return False, "Go module vendoring container failed: " + (exc.stderr or "")[-2000:], None, None
                vendor = subprocess.run([DOCKER, "start", "--attach", vendor_name], text=True,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        timeout=timeout)
            except subprocess.TimeoutExpired:
                return False, "Go module vendoring timed out", None, None
            finally:
                if not created:
                    _await_container(vendor_name, CREATE_GRACE_SECONDS)
                stop_worker(vendor_name)
            if vendor.returncode:
                return False, "Go module vendoring failed: " + (vendor.stdout + vendor.stderr)[-2000:], None, None
            if any(((snapshot / item).read_bytes() if (snapshot / item).exists() else None)
                   != before for item, before in manifests.items()):
                return False, "Go vendoring changed the submitted module manifests", None, None
        name = _name("verifier")
        args = _hardening_args(name, snapshot, network="none", detached=False, create=True) + [
            # Ahead of agent workers when the host is busy (vap-p82y): a verdict waits on the
            # verifier, and a starved suite fails timing-sensitive tests. Workers can wait.
            "--cpu-shares", str(VERIFIER_CPU_SHARES),
            *((*PYTHON_ENV, *python_mounts) if ecosystem == "python" else ()),
            "--entrypoint", "/bin/sh", image, "-c", script,
        ]
        # Create, then start: a killed `docker run` can leave the daemon still
        # creating the container, so a removal right after the timeout finds
        # nothing and the container appears later, stranded in Created. Once
        # `docker create` has returned the container exists by name, so the
        # stop_worker below can always prove it gone.
        result = None
        output_path = Path(directory) / "verifier-output"
        # Run the limit setup in a separate interpreter. Verifications can run
        # on threads, where Python's preexec_fn can deadlock after fork.
        limited_docker = Path(directory) / "limited-docker"
        limited_docker.write_text(
            "#!/bin/sh\nexec " + shlex.quote(sys.executable) + " -c "
            + shlex.quote("import os,resource,sys; "
                            "resource.setrlimit(resource.RLIMIT_FSIZE, (int(sys.argv[1]), int(sys.argv[1]))); "
                            "os.execvp(sys.argv[2], sys.argv[2:])")
            + " " + str(VERIFY_OUTPUT_LIMIT) + " " + shlex.quote(DOCKER) + " \"$@\"\n")
        limited_docker.chmod(0o700)
        def output_tail(process=None, timeout_error=None):
            # Docker may print indefinitely. A file bounds controller memory;
            # only the final diagnostic bytes enter task state or evidence.
            with output_path.open("rb") as stream:
                stream.seek(0, os.SEEK_END)
                stream.seek(max(0, stream.tell() - 12000))
                captured = stream.read().decode("utf-8", errors="replace")
            if captured:
                return captured
            if timeout_error is not None:
                chunks = (timeout_error.stdout, timeout_error.stderr)
            else:
                chunks = (getattr(process, "stdout", None), getattr(process, "stderr", None))
            return "".join(chunk.decode("utf-8", errors="replace") if isinstance(chunk, bytes)
                           else chunk or "" for chunk in chunks)[-12000:]
        try:
            try:
                subprocess.run([DOCKER, *args], text=True, capture_output=True, check=True,
                               timeout=CREATE_TIMEOUT_SECONDS)
            except subprocess.CalledProcessError as exc:
                detail = (exc.stderr or exc.stdout or "").strip()[-2000:]
                return False, f"could not create verifier: {detail}", None, None
            except subprocess.TimeoutExpired:
                # The same race, one step earlier; reap_stale_verifiers is the
                # backstop if the container lands after this grace period.
                _await_container(name, CREATE_GRACE_SECONDS)
                return False, f"verifier could not be created within {CREATE_TIMEOUT_SECONDS}s", None, None
            with output_path.open("w+b") as output_file:
                try:
                    process = subprocess.run([str(limited_docker), "start", "--attach", name], text=True,
                                             stdout=output_file, stderr=subprocess.STDOUT,
                                             timeout=timeout)
                except subprocess.TimeoutExpired as exc:
                    output = output_tail(timeout_error=exc)
                    result = (False, f"{output}\n{TIMED_OUT} {timeout}s".strip(), None, None)
        finally:
            try:
                try:
                    stop_worker(name)
                except Exception:
                    raise
                except BaseException:
                    # The scanner's deadline (a one-shot SIGALRM) can land
                    # inside the removal. It has fired, so one more bounded
                    # attempt proves the verifier gone before it propagates.
                    try:
                        stop_worker(name)
                    except Exception:
                        pass  # reap_stale_verifiers is the backstop
                    raise
            finally:
                # The verifier may create mode-0600 bytecode or fixture state as
                # UID 10001. Reclaim only this controller-created temporary tree
                # before TemporaryDirectory removes it; -h/-P never follows a
                # candidate-controlled symlink.
                if os.geteuid() != 10001:
                    subprocess.run(chown_cmd(snapshot), text=True, capture_output=True, check=False)
        if result is None:
            detail = output_tail(process)
            if output_path.stat().st_size >= VERIFY_OUTPUT_LIMIT:
                detail += f"\nverifier output exceeded {VERIFY_OUTPUT_LIMIT} bytes"
            with output_path.open("rb") as stream:
                whole = stream.read(VERIFY_OUTPUT_LIMIT).decode("utf-8", errors="replace")
            if not whole:  # as in output_tail: the output came back on the process, not the file
                whole = "".join(chunk.decode("utf-8", errors="replace") if isinstance(chunk, bytes)
                                else chunk or ""
                                for chunk in (getattr(process, "stdout", None), getattr(process, "stderr", None)))
            digest = output_digest(whole)
            result = (process.returncode == 0, detail[-12000:], process.returncode, digest)
        if evidence_dir is not None:
            from fleet import evidence
            files, omitted = evidence.collect(snapshot, evidence_dir)
            evidence.finish(evidence_dir, passed=result[0], output=result[1],
                            files=files, omitted=omitted)
        return result
