"""Execute one run in a hardened container and leave nothing behind.

The runner's execution core (docs/compute-offload.md, "Runner" and "Leaving
no mess"). No network code and nothing outside the standard library: the
data port builds on this.

    workspace = create_run_dir(work_root, run_id)
    ...unpack the snapshot into workspace...
    with Run(RunSpec(run_id=run_id, workspace=workspace, image=..., command=[...])) as run:
        for chunk in run.output():
            ...send chunk to the client...
        status = run.exit_status
        ...pack declared outputs from workspace...
    # The container, the workspace and its run directory are gone here.

`execute(spec)` is the same as one generator, for callers with nothing to do
between the last output and the clean-up.

What a run creates, and how a sweeper finds it after a crash:

- containers named `vrun-<run id>` (and short-lived `vrun-<run id>_...`
  helpers), labelled `vapula.runner=1`, `vapula.runner.run=<run id>` and
  `vapula.runner.instance=<instance>`, where the instance is a hash of the
  work root: two runners on one host, each with its own work root, can tell
  their containers apart, and the sweeper (sweep.py) lists its own only;
- cache volumes named `vrun-cache-...`, labelled `vapula.runner=1` and
  `vapula.runner.kind=cache`, and warm slots named `vrun-warm-...` with
  `vapula.runner.kind=warm` and the instance (warm.py makes and removes
  those; here they are only mounted); these are the only things meant to
  outlive a run, and the sweeper never lists or removes a volume;
- the run directory `<work root>/vrun-<run id>`, which holds the marker file
  `.vapula-runner` beside the `workspace` directory the container sees.

`reclaim()` removes what a run left when nothing of this process holds it any
more. It is the sweeper's, and goes through the same `Run.close()` as a run
that ends in the ordinary way.

The container boundary is copied from `_hardening_args` in
controller/fleet/isolation.py; the runner must not import the controller, so
keep the two in step by hand.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import select
import shutil
import signal
import stat
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Generator, Iterator, Optional, Sequence

DOCKER = ("docker",)

LABEL = "vapula.runner"
RUN_LABEL = "vapula.runner.run"
KIND_LABEL = "vapula.runner.kind"
INSTANCE_LABEL = "vapula.runner.instance"
NAME_PREFIX = "vrun-"
SERVICE_NETWORK_PREFIX = "vrun-svc-"
CACHE_PREFIX = "vrun-cache-"
WARM_PREFIX = "vrun-warm-"
RUN_DIR_MARKER = ".vapula-runner"

# The user every run image is built for (runner/images/README.md), the same
# IDs as the fleet worker image.
RUN_UID = 10001
RUN_HOME = "/home/worker"
WORKSPACE_MOUNT = "/workspace"
_HOME_TMPFS = f"rw,exec,nosuid,nodev,size=1g,uid={RUN_UID},gid={RUN_UID},mode=700"

# Reported instead of the container's own status, which is 137 either way.
TIMEOUT_STATUS = 124        # as timeout(1); the client prints the reason
CANCELLED_STATUS = 137

EXITED, TIMED_OUT, CANCELLED = "exited", "timeout", "cancelled"

_RUN_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
_IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@-]*")
_NETWORK = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_MEMORY = re.compile(r"[1-9][0-9]*[bkmg]?")
_VOLUME = re.compile(re.escape(CACHE_PREFIX) + r"[a-z0-9][a-z0-9_.-]*")
_CACHE_TARGET = re.compile(r"(/[A-Za-z0-9._-]+)+")
# At most 40 characters of the repository's name, a hyphen and the 32 of the key (warm.volume_name).
_WARM_VOLUME = re.compile(re.escape(WARM_PREFIX) + r"[a-z0-9][a-z0-9_.-]{0,99}")
_WARM_SUBDIR = re.compile(r"[a-z0-9]{1,64}")
# A warm path goes into a --mount value, whose fields are separated by commas: nothing but
# these characters is ever let into one.
_WARM_TARGET = re.compile(r"[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*")
_SERVICE_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")
_ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
_SERVICE_READY_POLL = 0.25

# Everything a helper container may be given; it does one small fixed job.
_HELPER_LIMITS = ("--pids-limit", "64", "--memory", "256m", "--cpus", "1")
# Empties a workspace as the run user. The first pass reopens directories the
# run closed to itself (chmod 000) before find descends into them.
_EMPTY_WORKSPACE = (
    f"find {WORKSPACE_MOUNT} -mindepth 1 -type d -user {RUN_UID} -exec chmod u+rwx {{}} ';' 2>/dev/null; "
    f"find {WORKSPACE_MOUNT} -mindepth 1 -delete 2>/dev/null; exit 0"
)

_CONTROL_TIMEOUT = 60       # one docker command that should answer at once
_CLEAN_TIMEOUT = 600        # the helper that empties a workspace as the run user
_MARKER_BYTES = 4096        # more than a marker ever holds
_CANCEL_POLL = 0.1          # how often a docker command that can be cancelled looks whether it was
_KILL_WAIT = 5              # for the output of a docker command that was killed at its time limit
MARKER_TEMP = ".vapula-runner.tmp"      # the marker while it is written; see create_run_dir()
_DRAIN_SECONDS = 10         # how long a killed container's output is awaited


class SpecError(ValueError):
    """The request itself is unusable; nothing was started."""


class RunnerError(RuntimeError):
    """The pool host could not start the run (image, volume, Docker): the client's exit 70."""


class CleanupError(RuntimeError):
    """Something a run created could not be removed; the sweeper must take it."""


@dataclass(frozen=True)
class CacheVolume:
    """A named Docker volume kept between runs, mounted beneath the run user's home."""
    volume: str     # vrun-cache-...
    target: str     # absolute path in the container, below /home/worker


@dataclass(frozen=True)
class WarmMount:
    """One kept build directory: a directory of a warm slot's volume, mounted over a directory
    of the workspace (warm.py)."""
    volume: str     # vrun-warm-...
    subdir: str     # a directory directly in the volume; never a path
    target: str     # relative to the workspace; an existing, real, empty directory there


@dataclass(frozen=True)
class ServiceSpec:
    """One declarative side-service container started for the lifetime of a run (vap-apiq)."""
    name: str
    image: str
    env: Sequence[tuple[str, str]] = ()
    ready: Sequence[str] = ()
    ready_timeout: float = 30.0
    memory: str = "512m"
    cpus: float = 1.0


@dataclass(frozen=True)
class RunSpec:
    run_id: str
    workspace: Path                 # from create_run_dir(), snapshot already unpacked
    image: str
    command: Sequence[str]          # argv; never interpreted by a shell on the host
    workdir: str = ""               # relative to the workspace
    cpus: float = 4
    memory: str = "8g"
    timeout: float = 3600           # seconds of wall clock once the container starts
    network: str = "bridge"         # a Docker network name, or "none"
    caches: Sequence[CacheVolume] = ()
    warm: Sequence[WarmMount] = ()  # from warm.Slots.acquire(), never from a request as it is
    env: Sequence[tuple[str, str]] = ()
    services: Sequence[ServiceSpec] = ()
    pids_limit: int = 1024          # measured dotnet8 8-core peak ~522 threads (vap-oq6f.21)
    # The container's group. It must own the workspace files, so by default it
    # is the group the runner itself runs as (1000 on the fleet's hosts).
    gid: int | None = None
    create_timeout: float = 900     # covers pulling the image


_CONTAINER_ID = re.compile(r"[0-9a-f]{64}")     # a container's full id, as `docker create` prints it


def container_name(run_id: str) -> str:
    return NAME_PREFIX + run_id


def service_network_name(run_id: str) -> str:
    return SERVICE_NETWORK_PREFIX + run_id


def service_container_name(run_id: str, service_name: str) -> str:
    return f"{container_name(run_id)}_svc_{service_name}"


def instance_id(work_root: str | Path) -> str:
    """What tells one runner's containers from another's on the same host: a hash of the
    resolved work root, since a work root belongs to one runner (server.Service locks it)."""
    return hashlib.sha256(os.fsencode(str(Path(work_root).resolve()))).hexdigest()[:16]


def labels(run_id: str | None, kind: str, instance: str = "") -> list[str]:
    """`--label` flags for anything a run creates. *instance* is for containers only: a cache
    volume belongs to the host, not to one work root."""
    found = ["--label", f"{LABEL}=1", "--label", f"{KIND_LABEL}={kind}"]
    if run_id is not None:
        found += ["--label", f"{RUN_LABEL}={run_id}"]
    if instance:
        found += ["--label", f"{INSTANCE_LABEL}={instance}"]
    return found


def _instance(spec: "RunSpec") -> str:
    """The instance of the runner whose work root holds the spec's run directory."""
    return instance_id(Path(spec.workspace).parent.parent)


def create_run_dir(work_root: str | Path, run_id: str, image: str = "") -> Path:
    """Make the labelled directory for one run and return its empty workspace.

    The run directory is `<work root>/vrun-<run id>`; its marker file is the
    directory's label. Only the `workspace` inside it is shown to the
    container, so the marker is never part of the tree a command sees, and a
    run cannot change it. *image* is noted in the marker for the sweeper,
    which may need a container of that image to delete what the run wrote.
    """
    if not _RUN_ID.fullmatch(run_id):
        raise SpecError(f"run id {run_id!r} is not lower-case letters, digits and dashes")
    run_dir = Path(work_root).resolve() / container_name(run_id)
    run_dir.mkdir(mode=0o700, parents=True)
    marker = {LABEL: 1, RUN_LABEL: run_id, "created": int(time.time())}
    if image:
        marker["image"] = image
    # Written under another name and renamed: a runner that dies here leaves a complete marker
    # or none, never a torn one. The sweeper removes a directory that holds no more than this.
    (run_dir / MARKER_TEMP).write_text(json.dumps(marker) + "\n")
    os.replace(run_dir / MARKER_TEMP, run_dir / RUN_DIR_MARKER)
    workspace = run_dir / "workspace"
    workspace.mkdir(mode=0o770)
    return workspace


def read_marker(run_dir: str | Path) -> dict | None:
    """The marker of a run directory, or None when *run_dir* does not hold one: no regular
    file of that name (a link is not followed, a pipe is not waited for), or not what
    create_run_dir() writes."""
    try:
        descriptor = os.open(os.path.join(str(run_dir), RUN_DIR_MARKER),
                             os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        found = json.loads(os.read(descriptor, _MARKER_BYTES).decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    finally:
        os.close(descriptor)
    return found if isinstance(found, dict) and found.get(LABEL) == 1 else None


def _run_dir(spec: RunSpec) -> Path | None:
    """The labelled run directory holding the spec's workspace, or None if it is not one.

    Nothing is ever deleted on the strength of a caller's path alone: the
    directory must be the one create_run_dir() made for this run id.
    """
    if not isinstance(spec.run_id, str) or not _RUN_ID.fullmatch(spec.run_id):
        return None
    workspace = Path(spec.workspace)
    run_dir = workspace.parent
    if (not workspace.is_absolute() or workspace.name != "workspace"
            or run_dir.name != container_name(spec.run_id) or run_dir.is_symlink()
            or not (run_dir / RUN_DIR_MARKER).is_file()):
        return None
    return run_dir


def workdir_in_container(workspace: Path, workdir: str) -> str:
    """The container path for a caller's relative directory, refusing any way out."""
    if "\0" in workdir or "\n" in workdir:
        raise SpecError("working directory holds a control character")
    relative = PurePosixPath(workdir or ".")
    if relative.is_absolute() or ".." in relative.parts:
        raise SpecError(f"working directory {workdir!r} must be relative and stay inside the tree")
    # A link in the snapshot must not lead out either, and Docker would create
    # a missing directory as root.
    root = workspace.resolve()
    target = (root / relative).resolve()
    if target != root and root not in target.parents:
        raise SpecError(f"working directory {workdir!r} leaves the tree through a link")
    if not target.is_dir():
        raise SpecError(f"working directory {workdir!r} is not a directory in the snapshot")
    return str(PurePosixPath(WORKSPACE_MOUNT) / target.relative_to(root).as_posix())


def validate(spec: RunSpec) -> None:
    """Raise SpecError unless every field is safe to put on a docker command line."""
    if _run_dir(spec) is None:
        raise SpecError("workspace is not the workspace of this run's directory (create_run_dir)")
    workspace = Path(spec.workspace)
    if workspace.is_symlink() or not workspace.is_dir() or workspace.resolve() != workspace:
        raise SpecError("workspace must be a real directory given by its resolved path")
    # --mount takes comma-separated fields.
    if any(char in str(workspace) for char in ',"\n\0'):
        raise SpecError("workspace path holds a character --mount cannot carry")
    if not isinstance(spec.image, str) or not _IMAGE.fullmatch(spec.image):
        raise SpecError(f"image {spec.image!r} is not an image reference")
    command = spec.command
    if (isinstance(command, (str, bytes)) or not command
            or any(not isinstance(word, str) or "\0" in word for word in command)):
        raise SpecError("command must be a non-empty list of strings")
    if not command[0]:
        raise SpecError("command names no program")
    workdir_in_container(workspace, spec.workdir)
    if isinstance(spec.cpus, bool) or not isinstance(spec.cpus, (int, float)) or not 0 < spec.cpus <= 1024:
        raise SpecError(f"cpus {spec.cpus!r} is not a positive number")
    if not isinstance(spec.memory, str) or not _MEMORY.fullmatch(spec.memory):
        raise SpecError(f"memory {spec.memory!r} is not a size such as 8g")
    if isinstance(spec.timeout, bool) or not isinstance(spec.timeout, (int, float)) or spec.timeout <= 0:
        raise SpecError(f"timeout {spec.timeout!r} is not a positive number of seconds")
    # "host" would put the command on the pool host's own network stack.
    if not isinstance(spec.network, str) or not _NETWORK.fullmatch(spec.network) or spec.network == "host":
        raise SpecError(f"network {spec.network!r} is not allowed")
    if isinstance(spec.pids_limit, bool) or not isinstance(spec.pids_limit, int) or spec.pids_limit < 1:
        raise SpecError(f"pids limit {spec.pids_limit!r} is not a positive integer")
    if spec.gid is not None and (isinstance(spec.gid, bool) or not isinstance(spec.gid, int) or spec.gid < 0):
        raise SpecError(f"gid {spec.gid!r} is not a group id")
    volumes, targets = set(), set()
    for cache in spec.caches:
        if not isinstance(cache.volume, str) or not _VOLUME.fullmatch(cache.volume):
            raise SpecError(f"cache volume {cache.volume!r} is not named {CACHE_PREFIX}...")
        target = cache.target
        if (not isinstance(target, str) or not _CACHE_TARGET.fullmatch(target)
                or ".." in PurePosixPath(target).parts or "." in PurePosixPath(target).parts
                or not target.startswith(RUN_HOME + "/")):
            raise SpecError(f"cache path {target!r} is not a plain path below {RUN_HOME}")
        if cache.volume in volumes or target in targets:
            raise SpecError(f"cache {cache.volume} at {target} is declared twice")
        volumes.add(cache.volume)
        targets.add(target)
    _validate_warm(spec, workspace)
    _validate_env(spec.env, "env")
    _validate_services(spec.services)


def _validate_env(env: Sequence[tuple[str, str]], label: str) -> None:
    seen: set[str] = set()
    for pair in env:
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            raise SpecError(f"{label} entries must be (key, value) pairs")
        key, value = pair
        if not isinstance(key, str) or not _ENV_KEY.fullmatch(key):
            raise SpecError(f"{label} key {key!r} is not a valid environment variable name")
        if not isinstance(value, str) or "\0" in value:
            raise SpecError(f"{label} value for {key!r} must be a string without NUL bytes")
        if key in seen:
            raise SpecError(f"{label} key {key!r} is declared twice")
        seen.add(key)


def _validate_services(services: Sequence[ServiceSpec]) -> None:
    seen: set[str] = set()
    for svc in services:
        if not isinstance(svc, ServiceSpec):
            raise SpecError("services entries must be ServiceSpec instances")
        if not isinstance(svc.name, str) or not _SERVICE_NAME.fullmatch(svc.name):
            raise SpecError(f"service name {svc.name!r} is not a valid hostname")
        if svc.name in seen:
            raise SpecError(f"service {svc.name!r} is declared twice")
        seen.add(svc.name)
        if not isinstance(svc.image, str) or not _IMAGE.fullmatch(svc.image):
            raise SpecError(f"service {svc.name!r}: image {svc.image!r} is not an image reference")
        if isinstance(svc.cpus, bool) or not isinstance(svc.cpus, (int, float)) or not 0 < svc.cpus <= 1024:
            raise SpecError(f"service {svc.name!r}: cpus {svc.cpus!r} is not a positive number")
        if not isinstance(svc.memory, str) or not _MEMORY.fullmatch(svc.memory):
            raise SpecError(f"service {svc.name!r}: memory {svc.memory!r} is not a size such as 512m")
        if isinstance(svc.ready_timeout, bool) or not isinstance(svc.ready_timeout, (int, float)) or svc.ready_timeout <= 0:
            raise SpecError(f"service {svc.name!r}: ready_timeout {svc.ready_timeout!r} is not a positive number")
        if isinstance(svc.ready, (str, bytes)) or any(not isinstance(w, str) or "\0" in w for w in svc.ready):
            raise SpecError(f"service {svc.name!r}: ready must be a list of strings")
        if svc.ready and not svc.ready[0]:
            raise SpecError(f"service {svc.name!r}: ready names no program")
        _validate_env(svc.env, f"service {svc.name!r} env")


def _validate_warm(spec: RunSpec, workspace: Path) -> None:
    """The warm mounts of a spec: names that are safe on a command line, and mount points that
    are real directories of the workspace. Docker makes a missing mount point itself, as root,
    in the workspace on the host, where the runner could not delete it again."""
    seen: list = []
    for mount in spec.warm:
        if not isinstance(mount.volume, str) or not _WARM_VOLUME.fullmatch(mount.volume):
            raise SpecError(f"warm volume {mount.volume!r} is not named {WARM_PREFIX}...")
        if not isinstance(mount.subdir, str) or not _WARM_SUBDIR.fullmatch(mount.subdir):
            raise SpecError(f"warm directory {mount.subdir!r} is not a plain name")
        target = mount.target
        if not isinstance(target, str) or not _WARM_TARGET.fullmatch(target) \
                or any(part in (".", "..") for part in target.split("/")):
            raise SpecError(f"warm path {target!r} is not a plain relative path")
        parts = target.split("/")
        for other in seen:
            if parts[:len(other)] == other or other[:len(parts)] == parts:
                raise SpecError(f"warm path {target!r} is declared twice or lies inside another")
        seen.append(parts)
        at = workspace
        for part in parts:
            at = at / part
            try:
                real = stat.S_ISDIR(os.lstat(at).st_mode)
            except OSError:
                real = False
            if not real:
                raise SpecError(f"warm path {target!r} is not a real directory of the workspace")
    if spec.warm:
        inside = PurePosixPath(workdir_in_container(workspace, spec.workdir)).relative_to(WORKSPACE_MOUNT).parts
        for parts in seen:
            if len(inside) > len(parts) and list(inside[:len(parts)]) == parts:
                raise SpecError(f"working directory {spec.workdir!r} is inside the warm path {'/'.join(parts)!r}")


def _gid(spec: RunSpec) -> int:
    return os.getgid() if spec.gid is None else spec.gid


def _cache_mounts(caches: Sequence[CacheVolume]) -> list[str]:
    """Mount flags for the caches, and for the directories between them and the home.

    Docker creates a missing mount point as root, so `~/.cache` above a volume
    at `~/.cache/pip` would be a root-owned directory the run user cannot
    write beside the cache. Each such directory gets its own tmpfs owned by
    the run user, as the home is.
    """
    targets = {cache.target for cache in caches}
    home = PurePosixPath(RUN_HOME)
    between = {str(parent) for target in targets for parent in PurePosixPath(target).parents
               if home in parent.parents} - targets
    flags: list[str] = []
    for directory in sorted(between):
        flags += ["--tmpfs", f"{directory}:{_HOME_TMPFS}"]
    for cache in caches:
        flags += ["--mount", f"type=volume,src={cache.volume},dst={cache.target}"]
    return flags


def _warm_mounts(warm: Sequence[WarmMount], *, readonly: bool = False) -> list[str]:
    """Mount flags for the kept build directories, each over its directory of the workspace.

    `volume-subpath` (Docker 26 and later) mounts one directory of the volume; Docker resolves
    it inside the volume, and it is always a directory the runner's helper made directly in the
    volume's top, which no run can reach to replace. `volume-nocopy`: nothing of the image is
    ever copied into a slot.
    """
    flags: list[str] = []
    ro = ",readonly" if readonly else ""
    for mount in warm:
        flags += ["--mount", f"type=volume,src={mount.volume},dst={WORKSPACE_MOUNT}/{mount.target},"
                             f"volume-subpath={mount.subdir},volume-nocopy{ro}"]
    return flags


def service_run_argv(spec: RunSpec, svc: ServiceSpec, network: str) -> list[str]:
    """`docker run -d` arguments for a declarative side-service container."""
    env_flags: list[str] = []
    for key, value in svc.env:
        env_flags += ["--env", f"{key}={value}"]
    return [
        "run", "-d", "--rm",
        "--name", service_container_name(spec.run_id, svc.name),
        *labels(spec.run_id, "service", _instance(spec)),
        "--network", network,
        "--network-alias", svc.name,
        "--security-opt", "no-new-privileges",
        "--pids-limit", "256",
        "--memory", svc.memory,
        "--cpus", f"{svc.cpus:g}",
        "--ulimit", "core=0",
        "--log-driver", "none",
        *env_flags,
        svc.image,
    ]


def create_argv(spec: RunSpec) -> list[str]:
    """`docker create` arguments for the run's container: the whole boundary, kept explicit.

    Copied from `_hardening_args` in controller/fleet/isolation.py. The
    differences are the ones the run asks for (network, memory, cpus, caches),
    the runner's labels, and a /dev/shm the size of the memory limit (vap-9vwy).
    """
    git_dir = Path(spec.workspace) / ".git"
    git_env = []
    if git_dir.is_dir() and not git_dir.is_symlink():
        # Git requires an explicit exception for a repo owned by the host
        # runner. Scope it to this container's disposable mount.
        git_env = ["--env", "GIT_CONFIG_COUNT=1", "--env", "GIT_CONFIG_KEY_0=safe.directory",
                   "--env", f"GIT_CONFIG_VALUE_0={WORKSPACE_MOUNT}"]
    run_env = [flag for key, value in spec.env for flag in ("--env", f"{key}={value}")]
    # When the run has side services and asks for network="none", attach it directly to
    # the private --internal service network (no internet, services reachable by name).
    # Otherwise create it on spec.network and `docker network connect` the service network.
    primary_network = service_network_name(spec.run_id) if (spec.services and spec.network == "none") else spec.network
    return [
        "create", "--rm", "--name", container_name(spec.run_id),
        *labels(spec.run_id, "run", _instance(spec)),
        "--network", primary_network,
        # UID is the unprivileged image user; GID is the group that owns the
        # unpacked workspace, made group-writable just before this.
        "--user", f"{RUN_UID}:{_gid(spec)}",
        *git_env,
        *run_env,
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--pids-limit", str(spec.pids_limit), "--memory", spec.memory, "--shm-size", spec.memory,
        "--cpus", f"{spec.cpus:g}",
        # No core dumps: a crash would otherwise write a large core file into the workspace.
        "--ulimit", "core=0",
        # The output is read from the attached stream. Docker's own copy of it
        # would be a log file of unbounded size on the host; nothing reads it.
        "--log-driver", "none",
        # Tools write caches and state under $HOME and /tmp, so the root
        # filesystem stays writable; its layer goes with the container. The
        # workspace is the only host path mounted.
        "--tmpfs", f"{RUN_HOME}:{_HOME_TMPFS}",
        *_cache_mounts(spec.caches),
        "--mount", f"type=bind,src={spec.workspace},dst={WORKSPACE_MOUNT}",
        *_warm_mounts(spec.warm),
        "--workdir", workdir_in_container(Path(spec.workspace), spec.workdir),
        spec.image, *spec.command,
    ]


def volume_init_argv(spec: RunSpec, volume: str, name: str) -> list[str]:
    """A one-off container that hands a new cache volume to the run user.

    A new volume belongs to root unless the image happens to have a directory
    of the run user's at the mount point. Root here holds CAP_CHOWN and
    nothing else, has no network, and sees only the empty volume.
    """
    return [
        "run", "--rm", "--name", name, *labels(spec.run_id, "helper", _instance(spec)),
        "--network", "none", "--user", "0:0",
        "--cap-drop", "ALL", "--cap-add", "CHOWN", "--security-opt", "no-new-privileges",
        *_HELPER_LIMITS,
        "--mount", f"type=volume,src={volume},dst=/cache",
        "--entrypoint", "chown", spec.image, f"{RUN_UID}:{RUN_UID}", "/cache",
    ]


def workspace_clean_argv(spec: RunSpec, name: str) -> list[str]:
    """A one-off container that deletes what the run wrote, as the run user.

    Files the run created belong to UID 10001, in directories the runner's
    own user cannot write. The run user can delete them; no root and no sudo
    is involved.
    """
    return [
        "run", "--rm", "--name", name, *labels(spec.run_id, "helper", _instance(spec)),
        "--network", "none", "--user", f"{RUN_UID}:{_gid(spec)}",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        *_HELPER_LIMITS,
        "--mount", f"type=bind,src={spec.workspace},dst={WORKSPACE_MOUNT}",
        "--entrypoint", "sh", spec.image, "-c", _EMPTY_WORKSPACE,
    ]


def outputs_pack_argv(spec: RunSpec, name: str, script: str, *, interactive: bool = False) -> list[str]:
    """A one-off container that reads declared outputs as the run user."""
    return [
        "run", "--rm", *(["-i"] if interactive else []), "--name", name,
        *labels(spec.run_id, "helper", _instance(spec)),
        "--network", "none", "--user", f"{RUN_UID}:{_gid(spec)}",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        *_HELPER_LIMITS,
        "--mount", f"type=bind,src={spec.workspace},dst={WORKSPACE_MOUNT},readonly",
        *_warm_mounts(spec.warm, readonly=True),
        "--entrypoint", "sh", spec.image, "-c", script,
    ]


def make_run_writable(workspace: Path) -> None:
    """Give the workspace's group, which the container runs as, the owner's access.

    The fleet's `make_worker_writable`: the snapshot is unpacked as the
    runner's user, and the container user shares only its group. Modification
    times are untouched, which incremental builds depend on.
    """
    for directory, directories, files in os.walk(workspace):
        for name in [*directories, *files]:
            path = Path(directory) / name
            if path.is_symlink():
                continue
            mode = path.stat().st_mode
            if path.is_dir():
                path.chmod(mode | 0o070)
            else:
                path.chmod(mode | 0o060 | (0o010 if mode & 0o100 else 0))
    workspace.chmod(workspace.stat().st_mode | 0o070)


def _own_tree(path: Path) -> None:
    """Reopen directories this user owns so that rmtree can empty them.

    It works by path, so it is only for a tree nothing else is writing to: the
    caller skips it while a container of the run may still be alive. It keeps
    its own list of directories instead of recursing, because a run can leave
    a tree thousands of directories deep.
    """
    pending = [str(path)]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                children = [entry.path for entry in entries if entry.is_dir(follow_symlinks=False)]
        except OSError:
            continue        # not ours to read, or a path too long to name: the helper's job
        for child in children:
            try:
                os.chmod(child, stat.S_IMODE(os.lstat(child).st_mode) | 0o700)
            except OSError:
                pass
            pending.append(child)


def _remove_tree(path: Path) -> None:
    """Delete what this user can of a tree; the caller looks at what is left.

    rmtree recurses on older Pythons and holds a descriptor per level on all
    of them, so a very deep tree ends it early. That must not end the
    clean-up: the helper container and the final check come after it.
    """
    try:
        shutil.rmtree(path, ignore_errors=True)
    except RecursionError:
        pass


class Interrupted(subprocess.SubprocessError):
    """A docker command was ended because the run it was for was cancelled."""


def _docker_call(docker: Sequence[str], args: Sequence[str], timeout: float,
                 cancelled: Optional[threading.Event] = None) -> subprocess.CompletedProcess:
    """One docker command that is not a run's own, with its output, in at most *timeout* seconds
    and a little: subprocess.TimeoutExpired when it takes longer. With *cancelled*, the command
    is also ended as soon as that event is set (looked at every _CANCEL_POLL seconds), and
    Interrupted is raised. Ending `docker run` does not stop its container: the caller removes
    that by name.

    The command gets a session of its own, and at the time limit its whole process group is
    killed, so a child it started goes with it. A child that left the group may still hold the
    output open; that is waited for _KILL_WAIT seconds and no longer.
    """
    process = subprocess.Popen([*docker, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True, errors="replace", start_new_session=True)
    try:
        if cancelled is None:
            out, err = process.communicate(timeout=timeout)
        else:
            deadline = time.monotonic() + timeout
            while True:
                if cancelled.is_set():
                    raise Interrupted("the run was cancelled")
                left = deadline - time.monotonic()
                if left <= 0:
                    raise subprocess.TimeoutExpired(process.args, timeout)
                try:
                    # communicate() may be called again after its time limit: nothing read is lost.
                    out, err = process.communicate(timeout=min(left, _CANCEL_POLL))
                    break
                except subprocess.TimeoutExpired:
                    continue
    except BaseException:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            process.kill()
        try:
            process.communicate(timeout=_KILL_WAIT)
        except (subprocess.TimeoutExpired, OSError, ValueError):
            for pipe in (process.stdout, process.stderr):
                try:
                    pipe.close()
                except (OSError, ValueError):
                    pass
            try:
                process.wait(_KILL_WAIT)
            except subprocess.TimeoutExpired:
                pass
        raise
    return subprocess.CompletedProcess(process.args, process.returncode, out, err)


def remove_container(docker: Sequence[str], name: str) -> str:
    """Force-remove one container and wait until Docker no longer lists it: "" or what failed.

    Every docker call is bounded, so a Docker that does not answer costs one
    time limit and is reported, never waited for.
    """
    try:
        _docker_call(docker, ["rm", "--force", name], _CONTROL_TIMEOUT)
        # --rm may still be removing it; "already in progress" is not gone yet.
        for _ in range(50):
            listed = _docker_call(docker, ["ps", "--all", "--quiet", "--filter", f"name=^{name}$"],
                                  _CONTROL_TIMEOUT)
            if listed.returncode == 0 and not listed.stdout.strip():
                return ""
            time.sleep(0.2)
        return f"container {name} could not be removed: {listed.stderr.strip() or 'still listed'}"
    except (OSError, subprocess.SubprocessError) as error:
        return f"container {name} could not be removed: {error}"


class Run:
    """One run, from its container to the removal of everything it created.

    Use it as a context manager: leaving the block removes the container, any
    helper container and the run directory, whatever happened inside. Iterate
    `output()` in one thread; `cancel()` may be called from any other.
    """

    def __init__(self, spec: RunSpec, *, docker: Sequence[str] = DOCKER):
        self.spec = spec
        self.exit_status: int | None = None
        self.outcome: str | None = None     # EXITED, TIMED_OUT or CANCELLED once output() ends
        self.cleanup_errors: list[str] = []
        # The id of the run's container while its command runs, as `docker create` printed it;
        # None before and after, and when docker printed no id. By it cores.py finds the
        # container's cgroup and so what the run used of the host's cores.
        self.container_id: str | None = None
        self._docker = list(docker)
        self._containers: list[str] = []    # every name handed to docker, for removal
        self._service_network: str | None = None
        self._process: subprocess.Popen | None = None
        self._started = False
        self._closed = False
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self._wake_read, self._wake_write = os.pipe()

    def __enter__(self) -> "Run":
        return self

    def __exit__(self, kind, error, traceback) -> None:
        try:
            self.close()
        except CleanupError:
            # Never hide the error that ended the block; the leftovers are in
            # cleanup_errors and carry the label.
            if kind is None:
                raise

    def cancel(self) -> None:
        """Stop the run: its container is killed and output() ends. Safe from any thread."""
        self._cancel.set()
        with self._lock:
            if not self._closed:
                try:
                    os.write(self._wake_write, b"x")
                except OSError:
                    pass

    def _call(self, args: Sequence[str], timeout: float) -> subprocess.CompletedProcess:
        return _docker_call(self._docker, args, timeout)

    def _call_for_run(self, args: Sequence[str], timeout: float) -> subprocess.CompletedProcess:
        # Keep stand-in _call(args, timeout) hooks working in tests while letting real runs
        # interrupt the cache-volume helper on cancel.
        if "_call" in self.__dict__ or type(self)._call is not Run._call:
            return self._call(args, timeout)
        return _docker_call(self._docker, args, timeout, self._cancel)

    def _remove_owned_cache(self, volume: str) -> None:
        again = self._call(["volume", "inspect", "--format", f'{{{{index .Labels "{LABEL}"}}}}',
                            volume], _CONTROL_TIMEOUT)
        if again.returncode == 0 and again.stdout.strip() == "1":
            self._call(["volume", "rm", volume], _CONTROL_TIMEOUT)

    def _helper(self, suffix: str) -> str:
        # "_" cannot be in a run id, so a helper never has the name of another
        # run's container (run "aa" and run "aa-clean").
        name = f"{container_name(self.spec.run_id)}_{suffix}"
        self._containers.append(name)
        return name

    def _ensure_caches(self) -> None:
        for index, cache in enumerate(self.spec.caches):
            found = self._call(["volume", "inspect", "--format", f'{{{{index .Labels "{LABEL}"}}}}',
                                cache.volume], _CONTROL_TIMEOUT)
            if found.returncode == 0:
                if found.stdout.strip() != "1":
                    raise RunnerError(f"volume {cache.volume} exists but is not the runner's")
                continue
            if "no such volume" not in found.stderr.lower():
                # Docker did not say whether there is one. Nothing is made, prepared or removed
                # under a name that may be somebody else's volume.
                raise RunnerError(f"cannot inspect volume {cache.volume}: {found.stderr.strip()[:200]}")
            made = self._call(["volume", "create", *labels(None, "cache"), cache.volume], _CONTROL_TIMEOUT)
            if made.returncode != 0:
                raise RunnerError(f"cannot create volume {cache.volume}: {made.stderr.strip()}")
            helper = self._helper(f"init{index}")
            try:
                owned = self._call_for_run(volume_init_argv(self.spec, cache.volume, helper),
                                           self.spec.create_timeout)
                failure = owned.stderr.strip() if owned.returncode != 0 else ""
            except subprocess.TimeoutExpired:
                failure = "timed out"
            except Interrupted:
                self._remove_container(helper)
                self._remove_owned_cache(cache.volume)
                return
            if failure:
                # Left in place it would be found next time and used unwritable. Only a volume
                # this call made (there was none, and the create worked) is removed, and only
                # if it still carries the runner's label just before.
                self._remove_owned_cache(cache.volume)
                raise RunnerError(f"cannot prepare volume {cache.volume}: {failure}")

    def _start_services(self) -> None:
        if not self.spec.services:
            return
        net = service_network_name(self.spec.run_id)
        self._service_network = net
        created = self._call(
            ["network", "create", "--driver", "bridge", "--internal",
             *labels(self.spec.run_id, "service-net", _instance(self.spec)), net],
            _CONTROL_TIMEOUT,
        )
        if created.returncode != 0:
            raise RunnerError(f"cannot create service network {net}: {created.stderr.strip()}")
        for svc in self.spec.services:
            if self._cancel.is_set():
                return
            cname = service_container_name(self.spec.run_id, svc.name)
            self._containers.append(cname)
            try:
                started = self._call_for_run(service_run_argv(self.spec, svc, net), self.spec.create_timeout)
            except subprocess.TimeoutExpired:
                raise RunnerError(f"starting service {svc.name!r} ({svc.image}) timed out") from None
            except Interrupted:
                return
            if started.returncode != 0:
                raise RunnerError(f"cannot start service {svc.name!r}: {started.stderr.strip()}")
            if svc.ready:
                deadline = time.monotonic() + svc.ready_timeout
                while True:
                    if self._cancel.is_set():
                        return
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise RunnerError(
                            f"service {svc.name!r} did not become ready within {svc.ready_timeout:g}s"
                        )
                    try:
                        probe = self._call_for_run(
                            ["exec", cname, *svc.ready],
                            min(_CONTROL_TIMEOUT, max(1.0, left)),
                        )
                    except subprocess.TimeoutExpired:
                        raise RunnerError(
                            f"service {svc.name!r} readiness probe timed out after {svc.ready_timeout:g}s"
                        ) from None
                    except Interrupted:
                        return
                    if probe.returncode == 0:
                        break
                    if time.monotonic() >= deadline:
                        raise RunnerError(
                            f"service {svc.name!r} did not become ready within {svc.ready_timeout:g}s"
                        )
                    self._cancel.wait(min(_SERVICE_READY_POLL, max(0.0, deadline - time.monotonic())))

    def _kill(self) -> None:
        """Kill the container itself; ending the docker client would leave it running."""
        try:
            self._call(["kill", container_name(self.spec.run_id)], _CONTROL_TIMEOUT)
        except (OSError, subprocess.SubprocessError):
            pass    # close() removes it by force either way

    def output(self) -> Iterator[bytes]:
        """Start the container and yield its standard output and error as they arrive.

        Raises SpecError for an unusable request and RunnerError when the host
        cannot start it. When the iterator ends, `exit_status` and `outcome`
        are set and the workspace is still there for the caller to read.
        Leaving the iterator any other way (an exception, or the consumer
        dropping it) closes the run at once.
        """
        if self._started:
            raise RuntimeError("a run's output can be read once")
        self._started = True
        finished = False
        try:
            validate(self.spec)
            name = container_name(self.spec.run_id)
            make_run_writable(Path(self.spec.workspace))
            if not self._cancel.is_set():
                self._ensure_caches()
            if not self._cancel.is_set() and self.spec.services:
                self._start_services()
            if not self._cancel.is_set():
                self._containers.append(name)
                try:
                    created = self._call(create_argv(self.spec), self.spec.create_timeout)
                except subprocess.TimeoutExpired:
                    raise RunnerError(f"creating the container for {self.spec.image} timed out") from None
                if created.returncode != 0:
                    raise RunnerError(f"cannot create the container: {created.stderr.strip()}")
                printed = (created.stdout or "").strip().splitlines()[-1:]
                if printed and _CONTAINER_ID.fullmatch(printed[0].strip()):
                    self.container_id = printed[0].strip()
                if self._service_network and self.spec.network != "none":
                    connected = self._call(["network", "connect", self._service_network, name], _CONTROL_TIMEOUT)
                    if connected.returncode != 0:
                        raise RunnerError(
                            f"cannot attach container to service network: {connected.stderr.strip()}"
                        )
            if not self._cancel.is_set():
                yield from self._stream(name)
            else:
                self.outcome, self.exit_status = CANCELLED, CANCELLED_STATUS
            finished = True
        except OSError as error:
            raise RunnerError(f"cannot run docker: {error}") from error
        finally:
            self.container_id = None        # the command is over, however it ended
            if not finished:
                try:
                    self.close()
                except CleanupError:
                    pass    # recorded in cleanup_errors; the original error matters more

    def _stream(self, name: str) -> Iterator[bytes]:
        # `start --attach` attaches before it starts, so no output is missed,
        # and exits with the container's status. Run it in its own session so a
        # SIGTERM/SIGINT sent to the runner's process group does not hit the
        # attach client directly and make it detach with exit 0 (vap-k4ax).
        process = subprocess.Popen([*self._docker, "start", "--attach", name], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   start_new_session=True)
        self._process = process
        stream = process.stdout.fileno()
        deadline = time.monotonic() + self.spec.timeout
        stopped: str | None = None
        drain_until = 0.0
        while True:
            now = time.monotonic()
            if stopped is None:
                if self._cancel.is_set():
                    stopped = CANCELLED
                elif now >= deadline:
                    stopped = TIMED_OUT
                if stopped is not None:
                    self._kill()
                    # The client ends when the container does; a stuck one is not waited for.
                    drain_until = time.monotonic() + _DRAIN_SECONDS
                    continue
                wait, watched = deadline - now, [stream, self._wake_read]
            else:
                wait, watched = drain_until - now, [stream]
                if wait <= 0:
                    break
            ready, _, _ = select.select(watched, [], [], wait)
            if stream in ready:
                chunk = os.read(stream, 65536)
                if not chunk:
                    break
                yield chunk
        if process.poll() is None and stopped is not None:
            process.kill()
        status = process.wait()
        if stopped is None and self._cancel.is_set():
            # cancel() raced with the attach stream closing (e.g. during runner
            # shutdown): never report a cancelled run as exited 0.
            stopped = CANCELLED
            self._kill()
        elif stopped is None and status == 0:
            # Guard against `docker start --attach` detaching with exit 0 while
            # the container is still running (--rm deletes it once exited).
            listed = self._call(["ps", "-q", "--filter", f"name=^{name}$"], _CONTROL_TIMEOUT)
            if listed.returncode == 0 and listed.stdout.strip():
                self._kill()
                raise RunnerError(f"docker attach exited 0 while container {name} was still running")
        self.outcome = stopped or EXITED
        self.exit_status = {TIMED_OUT: TIMEOUT_STATUS, CANCELLED: CANCELLED_STATUS}.get(stopped, status)

    def close(self) -> None:
        """Remove the container, any helper and the run directory. Safe to call twice.

        Raises CleanupError, after trying everything, if something is left.
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for descriptor in (self._wake_read, self._wake_write):
                os.close(descriptor)
        errors = self.cleanup_errors
        for name in list(self._containers):
            error = self._remove_container(name)
            if error:
                errors.append(error)
        if self._service_network:
            error = self._remove_network(self._service_network)
            if error:
                errors.append(error)
        process = self._process
        if process is not None:
            if process.poll() is None:
                process.kill()
            process.wait()
            process.stdout.close()
        run_dir = _run_dir(self.spec)
        if run_dir is None:
            # Not a directory this module labelled: it is not ours to delete.
            if os.path.lexists(str(self.spec.workspace)):
                errors.append(f"workspace {self.spec.workspace} is not in a run directory; left in place")
        else:
            # With a container possibly still alive, nothing is changed by path.
            error = self._remove_run_dir(run_dir, quiet=not errors)
            if error:
                errors.append(error)
        if errors:
            raise CleanupError("; ".join(errors))

    def _remove_container(self, name: str) -> str:
        """Force-remove one container and wait until Docker no longer lists it."""
        return remove_container(self._docker, name)

    def _remove_network(self, name: str) -> str:
        """Remove the run's private service network."""
        try:
            removed = self._call(["network", "rm", name], _CONTROL_TIMEOUT)
            if removed.returncode == 0:
                return ""
            low = (removed.stderr or "").lower()
            if "no such network" in low or "not found" in low:
                return ""
            return f"network {name} could not be removed: {removed.stderr.strip()}"
        except (OSError, subprocess.SubprocessError) as error:
            return f"network {name} could not be removed: {error}"

    def _remove_run_dir(self, run_dir: Path, quiet: bool = True) -> str:
        """Delete the run directory. *quiet* says every container of the run is gone."""
        workspace = run_dir / "workspace"
        if quiet:
            _own_tree(run_dir)
        if workspace.is_dir() and not workspace.is_symlink():
            _remove_tree(workspace)
            if workspace.exists() and container_name(self.spec.run_id) in self._containers:
                # What is left belongs to the run user.
                cleaner = self._helper("clean")
                try:
                    self._call(workspace_clean_argv(self.spec, cleaner), _CLEAN_TIMEOUT)
                except (OSError, subprocess.SubprocessError):
                    pass
                error = self._remove_container(cleaner)
                if error:
                    self.cleanup_errors.append(error)
        _remove_tree(run_dir)
        if os.path.lexists(run_dir):
            return f"run directory {run_dir} could not be removed"
        return ""


def reclaim(work_root: str | Path, run_id: str, image: str = "", *, docker: Sequence[str] = DOCKER) -> list[str]:
    """Remove what a run that nothing holds any more left behind: its container, its helper
    containers and its run directory. Returns what could not be removed; empty when all is gone.

    For the sweeper, which calls it only for a run that is not live in this
    process and whose work root is this runner's. It is `Run.close()` on a
    run that was never started here, so a tree the run user owns, a tree too
    deep to name and a link in the workspace are met by the same code as at
    the end of an ordinary run, and the directory is deleted only if it is the
    one create_run_dir() labelled for this run id.

    *image* is what the clean helper runs in when files of the run user are
    left; without one there is no helper, and such files stay and are reported.
    """
    if not _RUN_ID.fullmatch(run_id):
        return [f"run id {run_id!r} is not a run id"]
    name = container_name(run_id)
    workspace = Path(work_root) / name / "workspace"
    run = Run(RunSpec(run_id=run_id, workspace=workspace, image=image or "none", command=("true",)), docker=docker)
    # close() removes the names listed here. The run's own name also stands for "a container
    # of this run may have written files as the run user", which is what lets the helper run.
    run._containers = [name] if image else []
    if not image:
        error = remove_container(run._docker, name)
        if error:
            run.cleanup_errors.append(error)
    try:
        run.close()
    except CleanupError:
        pass        # each leftover is in cleanup_errors
    return list(run.cleanup_errors)


def execute(spec: RunSpec, *, docker: Sequence[str] = DOCKER) -> Generator[bytes, None, int]:
    """Run *spec*, yielding its output; the generator's return value is the exit status.

    Everything the run created is removed when the generator finishes, is
    closed, or is thrown into. A caller that must read the workspace after the
    command (to pack outputs) uses `Run` directly instead. CleanupError is
    raised in place of the return when the run ended normally but left
    something behind.
    """
    with Run(spec, docker=docker) as run:
        yield from run.output()
        return run.exit_status
