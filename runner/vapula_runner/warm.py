"""Warm build slots: build directories kept between runs (docs/compute-offload.md, "Warm build
directories"; runner/README.md, "Warm slots"). Standard library only.

A repository opts in with `[warm] paths` in `.vapula/run.toml`; the client sends them in the run
request as `warm` (so the ticket covers them), with a note of the repository and an identity of
the working tree. A slot is one Docker volume

    vrun-warm-<repository>-<key>        key = slot_key(client, repository, tree)

labelled `vapula.runner=1`, `vapula.runner.kind=warm`, this runner's instance, the repository,
the key and the image. The client's name comes from the ticket, never from the request, so a
client can name its own slots only.

How the paths reach the container. Each warm path has one directory directly in the volume's
top, named by a hash of the path, and that directory is mounted over the path in the workspace
(`volume-subpath`). The runner's own process never opens, lists or writes anything inside a
slot: only containers do. So whatever a run plants in a slot (a link, a device name, a tree a
million levels deep) is met by the next run's container and by nothing on the host. The
directories in the volume's top are made by a helper container and cannot be reached by a run,
which sees only what is beneath them.

What keeps a warm run correct. A build tool decides what to rebuild from modification times, so
the runner keeps, per slot, the list of the files of the last snapshot (`stamp`): a file that
is new, or whose time or size differs from last time, is given the runner's present time, later
than anything the earlier run built; a file that is the same keeps the time it was given
before. That holds whatever the client's clock says and whenever the file was edited, also
during the earlier run. A slot is used only when everything about it is known, and is deleted
instead of trusted otherwise: after a run that was killed (time limit, cancel, a runner that
died), when the image changed, when its records are missing, when it cannot be measured.

Bounds: `warm_max_slots` slots per repository (the least recently used free one is evicted),
`warm_max_slot_bytes` per slot (measured after each run; over it the slot is deleted),
`warm_budget_bytes` for all of them together. One run holds a slot at a time; a second run for
the same tree runs cold and does not wait.

Pruning (`Slots.prune`, run on a timer by prune.py). A slot not used for `prune_unused_seconds`
is deleted, a volume with this runner's labels that has no usable record is deleted once a pass
has seen it so for UNRECORDED_MIN_AGE seconds, a record whose volume is gone is forgotten, and
the budget is applied. Every decision is made under the lock that `acquire` makes a slot under,
and the volume's labels are read again just before it is removed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import execute as ex
from . import ticket

log = logging.getLogger("vapula_runner")

MAX_PATHS = 128
MIN_DOCKER = 26                         # the first with `volume-subpath`
STAMP_STEP = 0.001                      # seconds a changed file is stamped after the earlier run's end, at least
MAX_PATH_BYTES = 255
MAX_PATH_DEPTH = 16
MAX_REPO = 200

REPO_LABEL = "vapula.runner.warm.repo"
KEY_LABEL = "vapula.runner.warm.key"
IMAGE_LABEL = "vapula.runner.warm.image"
STATE_DIR = "warm"                  # in the work root; made when the first slot is
MEASURE_TIMEOUT = 120               # seconds the helper that measures a slot may take
WATCHDOG_INTERVAL = 15.0            # seconds between `du` checks while a run holds a slot
PREPARE_SCRIPT = 'cd /warm && for d in "$@"; do mkdir -p "$d" && chown ' \
                 f'{ex.RUN_UID}:{ex.RUN_UID} "$d" || exit 1; done'

# Pruning. All four numbers are mine, chosen and not measured.
UNRECORDED_MIN_AGE = 3600.0         # seconds a volume without a usable record is seen before it is deleted
CLOCK_SETTLE = 600.0                # seconds this host's clock must have run steadily before age counts
CLOCK_TOLERANCE = 60.0              # how far the clock may move against the monotonic one and count as steady
MAX_PRUNED = 16                     # volumes one pass deletes at most, whatever the reason
MAX_PRUNE_FAILURES = 3              # removals that may fail in one pass before it is given up
MAX_LISTED = 4096                   # volumes one pass looks at
MAX_REPORTED = 64           # slots one heartbeat lists (the controller's limit): the most lately used
KEY_LENGTH = 32             # hex digits of a slot's key, the end of its volume's name
_KEY = re.compile(r"[0-9a-f]{%d}" % KEY_LENGTH)
CANCELLED = "the run was cancelled while its slot was prepared"
CLOCK_BEHIND_RESET = 86400.0      # steady monotonic time before a future-dated last_used is clamped to now
CLOCK_BEHIND = "this host's clock is earlier than the latest use of a slot"
MAX_BYTES = 1 << 62                 # the most the heartbeat may report (the controller's limit)

_TREE = re.compile(r"[A-Za-z0-9._-]{1,64}")
_KEYS = {"paths", "repo", "tree", "clean"}
_NO_VOLUME = "no such volume"


class WarmError(ValueError):
    """The request's warm paths cannot be used with this snapshot; the run is refused."""


@dataclass(frozen=True)
class WarmRequest:
    """The `warm` object of a run request, checked."""
    paths: Tuple[str, ...]
    repo: str
    tree: str
    clean: bool = False


def check(raw: object) -> WarmRequest:
    """The request's `warm` object as a WarmRequest, or ValueError with what is wrong.

    A warm path is as strict as a declared output and stricter: relative to the tree's top,
    names of letters, digits, `.`, `_` and `-` only, no `.` or `..`, no `.git`, no wildcard
    (the path is a mount point, which must be known before the command runs), and no path
    inside another.
    """
    if not isinstance(raw, dict) or set(raw) - _KEYS:
        raise ValueError("warm must be an object with paths, repo, tree and clean")
    paths = raw.get("paths")
    if not isinstance(paths, list) or not 1 <= len(paths) <= MAX_PATHS:
        raise ValueError(f"warm.paths must be a list of 1 to {MAX_PATHS} paths")
    seen: List[List[str]] = []
    for path in paths:
        if not isinstance(path, str) or not ex._WARM_TARGET.fullmatch(path) or len(path) > MAX_PATH_BYTES:
            raise ValueError("a warm path must be a relative path of plain names (letters, digits, . _ -), "
                             f"at most {MAX_PATH_BYTES} characters, without wildcards")
        parts = path.split("/")
        if len(parts) > MAX_PATH_DEPTH or any(part in (".", "..") or part.lower() == ".git" for part in parts):
            raise ValueError(f"warm path {path!r} must stay inside the tree, outside .git, and be at most "
                             f"{MAX_PATH_DEPTH} directories deep")
        for other in seen:
            if parts[:len(other)] == other or other[:len(parts)] == parts:
                raise ValueError(f"warm path {path!r} is declared twice or lies inside another warm path")
        seen.append(parts)
    repo, tree, clean = raw.get("repo"), raw.get("tree"), raw.get("clean", False)
    if not isinstance(repo, str) or not 0 < len(repo) <= MAX_REPO or not repo.isprintable():
        raise ValueError(f"warm.repo must be a printable name of at most {MAX_REPO} characters")
    if not isinstance(tree, str) or not _TREE.fullmatch(tree):
        raise ValueError("warm.tree must be 1 to 64 letters, digits, dots, dashes or underscores")
    if not isinstance(clean, bool):
        raise ValueError("warm.clean must be true or false")
    return WarmRequest(tuple(paths), repo, tree, clean)


def repo_slug(repo: str) -> str:
    """The repository's name as it appears in a volume name and a label: for people to read.
    Two repositories may share a slug; their slots still differ by key."""
    slug = re.sub(r"[^a-z0-9_.-]+", "-", repo.lower()).strip("-._")[:40].rstrip("-._")
    return slug or "repo"


# What names one tree's slot: a hash over the client (from the ticket), the repository and the
# tree's identity (both from the request). It lives in ticket.py, the module the controller
# carries a copy of, because the router computes the same key to prefer a host that holds it.
slot_key = ticket.slot_key


def volume_name(repo: str, key: str) -> str:
    return f"{ex.WARM_PREFIX}{repo_slug(repo)}-{key}"


def subdir(path: str) -> str:
    """The directory in the volume's top that holds warm path *path*."""
    return hashlib.sha256(path.encode()).hexdigest()[:16]


def mount_points(workspace: Path, paths: Sequence[str], workdir: str = "") -> None:
    """Make every warm path a real, empty directory of the unpacked *workspace*, or WarmError.

    Called once the snapshot is unpacked and before any container exists, so nothing else
    writes here. A warm path the snapshot already holds files under is refused: mounted over,
    those files would silently be missing from the run. So is one that goes through a link or
    a file of the snapshot, and a working directory beneath a warm path (it may not exist in
    the slot, and Docker would make it there as root).
    """
    try:
        inside = Path(ex.workdir_in_container(workspace, workdir)).relative_to(ex.WORKSPACE_MOUNT).parts
    except ex.SpecError as error:
        raise WarmError(str(error)) from None
    for path in paths:
        parts = tuple(path.split("/"))
        if len(inside) > len(parts) and inside[:len(parts)] == parts:
            raise WarmError(f"the working directory is inside the warm path {path!r}; run from the path "
                            "itself or from outside it")
    root = str(workspace)
    for path in paths:
        at = root
        for part in path.split("/"):
            at = os.path.join(at, part)
            try:
                mode = os.lstat(at).st_mode
            except FileNotFoundError:
                # The directory it is made in keeps the time the client sent: some build
                # tools compare those as well.
                above = os.path.dirname(at)
                before = os.lstat(above)
                os.mkdir(at)
                os.utime(above, ns=(before.st_atime_ns, before.st_mtime_ns))
                continue
            if not stat.S_ISDIR(mode):
                raise WarmError(f"warm path {path!r} goes through a file or a link of the snapshot")
        with os.scandir(at) as entries:
            if next(entries, None) is not None:
                raise WarmError(f"warm path {path!r} holds files in the snapshot; a warm path is build output, "
                                "which belongs in .gitignore or under [snapshot] exclude")


def stamp(workspace: Path, files: Sequence[tuple], previous: Optional[dict], now: float) -> dict:
    """Give the snapshot's files the modification times a build over this slot must see, and
    return the list to keep for the next run: path -> [time in the snapshot, size, time given].

    *files* are (path, time, size) of the regular files just unpacked. Without *previous* (a new
    slot) every file keeps the time the client sent. With it, a file whose time and size are
    those of last time gets the time it was given then, and any other file gets *now*: later
    than everything the earlier run wrote into the slot, by this host's clock alone.
    """
    kept = {}
    for path, mtime, size in files:
        given = mtime
        if previous is not None:
            old = previous.get(path)
            same = isinstance(old, list) and len(old) == 3 and old[0] == mtime and old[1] == size
            given = old[2] if same and isinstance(old[2], (int, float)) else now
        if given != mtime:
            os.utime(os.path.join(str(workspace), path), (given, given), follow_symlinks=False)
        kept[path] = [mtime, size, given]
    return kept


@dataclass
class Lease:
    """One run's hold on a slot, from acquire() to release()."""
    volume: str
    run_id: str
    image: str
    mounts: Tuple[ex.WarmMount, ...]
    files: dict                         # what stamp() returned: kept for the next run
    fresh: bool                         # made for this run; it held nothing before
    why: str = ""                       # why an earlier slot of the tree was replaced, if one was
    image_id: str = ""                  # the image's ID as Docker gave it before the run; "" when it gave none
    stamped: float = 0                  # the time this run's changed files were given


@dataclass
class Pruned:
    """What one pass of Slots.prune did."""
    listed: bool = True                                 # False: Docker gave no listing (or a pass was under way); nothing was touched
    removed: List[str] = field(default_factory=list)    # volumes deleted
    forgotten: List[str] = field(default_factory=list)  # records dropped because their volume was gone
    failures: int = 0                                   # removals, or questions to Docker, that failed
    tried: int = 0                                      # removals tried, whether they worked or not
    by_age: bool = True                                 # False: no slot was judged by its age in this pass
    why: str = ""                                       # ... and why not
    more: bool = False                                  # the pass stopped at MAX_PRUNED; the rest is for the next


def _moment(value: object) -> bool:
    """Whether *value* is a time a record may hold: a finite number, and not true or false."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value \
        and abs(value) != float("inf")


def measure_argv(volume: str, image: str) -> List[str]:
    """What follows the common flags of the helper that measures a volume with `du -sxk`."""
    return ["--user", "0:0", "--cap-add", "DAC_READ_SEARCH", "--read-only",
            "--mount", f"type=volume,src={volume},dst=/warm,readonly,volume-nocopy",
            "--entrypoint", "du", image, "-sxk", "/warm"]


class Slots:
    """The warm slots of one runner: which exist, which run holds which, and their bounds.

    *clock* is seconds since the epoch and *monotonic* seconds that only go forward; tests move
    both. *call*(args, timeout) runs one docker
    command and returns a CompletedProcess, and *remove_container*(name) removes a helper that
    did not end by itself; tests replace both. Nothing here raises for what
    Docker does: a slot that cannot be had is a cold run with the reason, never a failed one.

    Only volumes that carry this runner's instance label are ever listed or removed, and a
    slot held by a run is never removed.
    """

    def __init__(self, work_root: Path, *, docker: Sequence[str] = ex.DOCKER, max_slots: int = 3,
                 max_slot_bytes: int = 5 << 30, budget_bytes: int = 40 << 30, max_total_slots: int = 64,
                 clock: Callable[[], float] = time.time, monotonic: Callable[[], float] = time.monotonic,
                 call: Optional[Callable[[Sequence[str], float], subprocess.CompletedProcess]] = None,
                 remove_container: Optional[Callable[[str], str]] = None,
                 watch_interval: float = WATCHDOG_INTERVAL,
                 other_bytes: Callable[[], int] = lambda: 0):
        self.work_root = Path(work_root)
        self.instance = ex.instance_id(self.work_root)
        self.docker = list(docker)
        self.max_slots, self.max_slot_bytes, self.budget_bytes = max_slots, max_slot_bytes, budget_bytes
        self.max_total_slots = max_total_slots      # of all repositories together: a repository's name is the client's text
        self.watch_interval = watch_interval
        self._other_bytes = other_bytes
        self._clock = clock
        self._monotonic = monotonic
        self.unrecorded_age = UNRECORDED_MIN_AGE
        self._unrecorded: Dict[str, float] = {}     # volume without a usable record -> when a pass first saw it
        self._steady: Optional[Tuple[float, float]] = None  # the clocks' difference, and since when it holds
        self._behind_since: Optional[float] = None
        self._passing = threading.Lock()    # one pruning pass at a time
        self._total = 0                     # the slots' bytes as last summed; read without the lock
        self._shown: List[dict] = []        # the slots as last listed for a heartbeat; likewise
        self._call = call or (lambda args, timeout: ex._docker_call(self.docker, args, timeout))
        # The same, ended early when the run's cancel event is set. A stand-in given as *call*
        # is not interrupted: tests that need that give a stand-in docker program instead.
        self._call_for_run = (lambda args, timeout, cancelled: call(args, timeout)) if call else (
            lambda args, timeout, cancelled: ex._docker_call(self.docker, args, timeout, cancelled))
        self._remove_container = remove_container or (lambda name: ex.remove_container(self.docker, name))
        self._dir = self.work_root / STATE_DIR
        self._lock = threading.Lock()       # the table below, and every decision that reads it and then acts
        self._held: Dict[str, str] = {}     # volume -> the run that holds it
        self._state: Optional[dict] = None  # volume -> what is known of it; on disk in state.json
        self._mounts_one_directory = False  # Docker here is known to take volume-subpath

    # - what is remembered between runs and across restarts

    def _slots(self) -> dict:
        if self._state is None:
            try:
                found = json.loads((self._dir / "state.json").read_text())
                slots = found.get("slots") if isinstance(found, dict) else None
            except (OSError, ValueError, RecursionError):
                slots = None
            self._state = {name: entry for name, entry in (slots if isinstance(slots, dict) else {}).items()
                           if ex._WARM_VOLUME.fullmatch(name) and isinstance(entry, dict)}
        return self._state

    def _write(self, name: str, payload: object) -> None:
        self._dir.mkdir(mode=0o700, exist_ok=True)
        scratch = self._dir / (name + ".new")
        descriptor = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            json.dump(payload, handle, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(scratch, self._dir / name)

    def _sum(self) -> int:
        """The bytes all recorded slots hold, as measured after their last runs. What a damaged
        record says (a negative size, a size that is no whole number) counts as nothing."""
        return min(MAX_BYTES, sum(entry["bytes"] for entry in self._slots().values()
                                  if isinstance(entry.get("bytes"), int) and not isinstance(entry["bytes"], bool)
                                  and 0 <= entry["bytes"] <= MAX_BYTES))

    def total_bytes(self) -> int:
        """The bytes this runner's slots hold, for the heartbeat. Never waits and never asks
        Docker: `acquire` holds the lock across docker calls, and a heartbeat must not wait for
        those. When the lock is taken, this is the sum as of the last change to the records."""
        if self._lock.acquire(blocking=False):
            try:
                self._total = self._sum()
            finally:
                self._lock.release()
        return self._total

    def _list(self) -> List[dict]:
        """The slots as a heartbeat lists them, the most lately used first, at most
        MAX_REPORTED: {"key": the slot's key, "free": whether no run holds it}."""
        slots = self._slots()
        names = sorted(slots, key=self._last_used, reverse=True)[:MAX_REPORTED]
        return [{"key": name[-KEY_LENGTH:], "free": name not in self._held} for name in names
                if _KEY.fullmatch(name[-KEY_LENGTH:])]

    def reported(self) -> List[dict]:
        """The slots this runner holds, for the heartbeat: which trees would start warm here.
        Like `total_bytes`, it never waits and never asks Docker. When the lock is taken (a
        slot is being made, measured or removed) it is the list as of the last change to the
        records, in which a slot that has been given to a run is already not free."""
        if self._lock.acquire(blocking=False):
            try:
                self._shown = self._list()
            finally:
                self._lock.release()
        return [dict(entry) for entry in self._shown]

    def _save(self) -> None:
        self._total = self._sum()
        self._shown = self._list()
        try:
            self._write("state.json", {"version": 1, "slots": self._slots()})
        except OSError as error:
            # Not fatal: a slot whose records are missing is deleted, not trusted, the next time.
            log.warning("warm: the slot records could not be written (%s)", error.strerror)

    def _files_path(self, volume: str) -> Path:
        return self._dir / f"{volume}.files.json"

    def _forget(self, volume: str) -> None:
        self._slots().pop(volume, None)
        try:
            os.unlink(self._files_path(volume))
        except OSError:
            pass

    # - docker

    def _docker(self, args: Sequence[str], timeout: float = ex._CONTROL_TIMEOUT,
                cancelled: Optional[threading.Event] = None) -> Optional[subprocess.CompletedProcess]:
        """One docker command; None when Docker could not be run, did not answer in time, or
        the command was ended because *cancelled* was set."""
        try:
            return self._call(args, timeout) if cancelled is None else self._call_for_run(args, timeout, cancelled)
        except ex.Interrupted:
            return None
        except (OSError, subprocess.SubprocessError) as error:
            log.warning("warm: docker %s did not answer (%s)", " ".join(args[:2]), type(error).__name__)
            return None

    def _labels(self, volume: str) -> Optional[dict]:
        """The volume's labels; {} when there is no such volume; None when Docker did not say."""
        done = self._docker(["volume", "inspect", "--format", "{{json .Labels}}", volume])
        if done is None:
            return None
        if done.returncode != 0:
            return {} if _NO_VOLUME in done.stderr.lower() else None
        try:
            found = json.loads(done.stdout)
        except ValueError:
            return None
        # A volume without labels prints null. It is there, and not this runner's.
        return found if isinstance(found, dict) and found else {"": ""}

    def _too_old(self) -> str:
        """Why this host's Docker cannot mount one directory of a volume, or "". Asked until it
        has once said that it can: a create with a mount option Docker does not know would fail
        the run, and a slot is never worth that."""
        if self._mounts_one_directory:
            return ""
        done = self._docker(["version", "--format", "{{.Server.Version}}"])
        if done is None or done.returncode != 0:
            return "Docker did not say which version it is"
        found = re.match(r"(\d{1,6})\.", done.stdout.strip())
        if not found or int(found.group(1)) < MIN_DOCKER:
            return f"warm slots need Docker {MIN_DOCKER} or later on the host"
        self._mounts_one_directory = True
        return ""

    def _mine(self, labels: dict) -> bool:
        return (labels.get(ex.LABEL) == "1" and labels.get(ex.KIND_LABEL) == "warm"
                and labels.get(ex.INSTANCE_LABEL) == self.instance)

    def _listed(self, repo: str = "") -> Optional[List[str]]:
        """The names of this runner's slots (of one repository, with *repo*), or None."""
        filters = ["--filter", f"label={ex.LABEL}=1", "--filter", f"label={ex.KIND_LABEL}=warm",
                   "--filter", f"label={ex.INSTANCE_LABEL}={self.instance}"]
        if repo:
            filters += ["--filter", f"label={REPO_LABEL}={repo}"]
        done = self._docker(["volume", "ls", "--quiet", *filters])
        if done is None or done.returncode != 0:
            return None
        return [name for name in done.stdout.split() if ex._WARM_VOLUME.fullmatch(name)]

    def _remove(self, volume: str) -> bool:
        """Delete a slot of this runner that no run holds, and what is recorded of it. False
        when the volume is still there: its record then says it must not be used as it is."""
        if volume in self._held:
            return False
        labels = self._labels(volume)
        if labels is None or (labels and not self._mine(labels)):
            return False        # Docker did not say whose it is, or it is not this runner's
        if labels:
            done = self._docker(["volume", "rm", volume])
            if done is None or (done.returncode != 0 and _NO_VOLUME not in done.stderr.lower()):
                entry = self._slots().get(volume)
                if entry is not None:
                    entry["spoiled"] = True
                    self._save()
                said = "".join(char if char.isprintable() else "?" for char in done.stderr.strip())[:200] \
                    if done is not None else ""
                log.warning("warm: slot %s could not be removed%s", volume, f" ({said})" if said else "")
                return False
        self._forget(volume)
        self._save()
        return True

    def _image_id(self, image: str) -> str:
        done = self._docker(["image", "inspect", "--format", "{{.Id}}", image])
        found = done.stdout.strip() if done is not None and done.returncode == 0 else ""
        return found if re.fullmatch(r"[A-Za-z0-9:]{1,100}", found) else ""

    def _helper(self, run_id: str, suffix: str, flags: Sequence[str], timeout: float,
                cancelled: Optional[threading.Event] = None) -> Optional[subprocess.CompletedProcess]:
        """One helper container of a run, removed again whatever became of it. With *cancelled*
        it is not waited for once that event is set: the command is ended, the container
        removed by name, and None returned."""
        name = f"{ex.container_name(run_id)}_{suffix}"
        done = self._docker(["run", "--rm", "--name", name, *ex.labels(run_id, "helper", self.instance),
                             "--network", "none", "--security-opt", "no-new-privileges", "--cap-drop", "ALL",
                             *ex._HELPER_LIMITS, *flags], timeout, cancelled)
        if done is None:
            # Killed at its time limit or at a cancel, or never run: `docker run` going away
            # does not stop the container. One that ended took itself away (--rm). A container
            # Docker makes only after this removal (the command was ended just as it asked for
            # one) is never started; it carries the run's labels and the sweeper takes it.
            error = self._remove_container(name)
            if error:
                log.warning("warm: %s", error)
        return done

    def prepare_argv(self, volume: str, image: str, subdirs: Sequence[str]) -> List[str]:
        """What follows the common flags of the helper that makes a slot's directories.

        Root with CAP_CHOWN and nothing else, no network, and only the volume: it makes each
        directory in the volume's top and hands it to the run user. The top itself stays
        root's; no run ever sees it.
        """
        return ["--user", "0:0", "--cap-add", "CHOWN", "--mount", f"type=volume,src={volume},dst=/warm,volume-nocopy",
                "--entrypoint", "sh", image, "-c", PREPARE_SCRIPT, "sh", *subdirs]

    def measure_argv(self, volume: str, image: str) -> List[str]:
        """What follows the common flags of the helper that measures a slot.

        `du` inside a container, never on the host: links are not followed, and whatever the
        tree holds stays in the container. Root with CAP_DAC_READ_SEARCH and nothing else,
        because the run user's own `du` skips every directory a run closed to itself
        (chmod 000) and would report a slot of any size as small. The volume and the root
        file system are read-only, there is no network, and the caller bounds the time.
        """
        return measure_argv(volume, image)

    def measure(self, volume: str, run_id: str, image: str, *, suffix: str = "measure",
                cancelled: Optional[threading.Event] = None) -> Optional[int]:
        """The bytes the slot takes on disk, or None when that could not be found out in time."""
        done = self._helper(run_id, suffix, self.measure_argv(volume, image), MEASURE_TIMEOUT, cancelled=cancelled)
        if done is None or done.returncode != 0:
            return None
        found = re.fullmatch(r"(\d{1,15})\s+/warm\s*", done.stdout)
        return int(found.group(1)) * 1024 if found else None

    def watch(self, lease: Lease, stop: threading.Event, on_exceeded: Callable[[int], None]) -> None:
        """Poll a held slot's size while its run writes; call *on_exceeded(bytes)* once over cap."""
        if self.watch_interval <= 0 or self.max_slot_bytes <= 0:
            return
        while not stop.wait(self.watch_interval):
            size = self.measure(lease.volume, lease.run_id, lease.image, suffix="watch", cancelled=stop)
            if stop.is_set():
                return
            if size is not None and size > self.max_slot_bytes:
                log.warning("run %s: warm slot %s exceeded %d bytes (%d bytes); stopping run",
                            lease.run_id, lease.volume, self.max_slot_bytes, size)
                on_exceeded(size)
                return

    # - a run's hold on a slot

    def acquire(self, run_id: str, client: str, image: str, workspace: Path, wanted: WarmRequest,
                files: Sequence[tuple] = (), create_timeout: float = 900,
                cancelled: Optional[threading.Event] = None) -> Tuple[Optional[Lease], dict]:
        """A slot for this run's tree, and what to tell the client: (lease, info). No lease is
        a cold run; info["reason"] says why. Never raises for what Docker does.

        *cancelled* is the run's cancel event. The helper that makes the slot's directories may
        take as long as pulling the image takes; once the event is set it is not waited for,
        and the slot is deleted, as after any run that was cut off."""
        def cold(reason: str) -> Tuple[None, dict]:
            log.info("run %s: runs cold: %s", run_id, reason)
            return None, {"state": "cold", "kept": False, "bytes": None, "reason": reason}

        if self.max_slots < 1:
            return cold("warm slots are off on this runner")
        repo = repo_slug(wanted.repo)
        key = slot_key(client, wanted.repo, wanted.tree)
        volume = volume_name(wanted.repo, key)
        wanted_dirs = [subdir(path) for path in wanted.paths]
        with self._lock:
            if volume in self._held:
                return cold("another run holds this tree's slot")
            old = self._too_old()
            if old:
                return cold(old)
            labels = self._labels(volume)
            if labels is None:
                return cold("Docker did not say whether the slot exists")
            if labels and not self._mine(labels):
                return cold("a volume with the slot's name is not this runner's")
            entry = self._slots().get(volume)
            # Which image the name stands for now, before the run: what the run builds is
            # recorded as built with this one, even if the name is given to another meanwhile.
            image_id = self._image_id(image)
            why = ""
            if labels:
                if wanted.clean:
                    why = "--clean"
                elif entry is None or entry.get("busy") or entry.get("spoiled"):
                    why = "its records are missing or a run in it was cut off"
                elif labels.get(IMAGE_LABEL) != image or not entry.get("image_id") \
                        or entry.get("image_id") != image_id:
                    why = "the run image changed"
                elif self._previous(volume) is None:
                    why = "its list of files is missing"
                if why:
                    log.info("run %s: slot %s is replaced: %s", run_id, volume, why)
                    if not self._remove(volume):
                        return cold("the slot must be replaced and could not be removed")
                    labels = {}
            elif entry is not None:
                self._forget(volume)        # the volume was removed by someone else
            fresh = not labels
            if fresh:
                reason = self._make_room(repo)
                if reason:
                    return cold(reason)
                made = self._docker(["volume", "create", *ex.labels(None, "warm", self.instance),
                                     "--label", f"{REPO_LABEL}={repo}", "--label", f"{KEY_LABEL}={key}",
                                     "--label", f"{IMAGE_LABEL}={image}", volume])
                if made is None or made.returncode != 0:
                    return cold("the slot's volume could not be created")
                self._slots()[volume] = {"repo": repo, "key": key, "image": image, "image_id": "", "dirs": [],
                                         "bytes": 0, "last_used": self._clock(), "last_end": 0}
            entry = self._slots()[volume]
            entry["busy"] = run_id      # until release(): a runner that dies in between leaves it set
            previous = None if fresh else self._previous(volume)
            floor = entry.get("last_end", 0)
            self._held[volume] = run_id
            self._save()
        try:
            had = entry.get("dirs")
            if not isinstance(had, list) or not all(isinstance(name, str) for name in had):
                raise RuntimeError("the slot's records are damaged")
            missing = [name for name in wanted_dirs if name not in had]
            if missing:
                done = None
                if cancelled is None or not cancelled.is_set():
                    done = self._helper(run_id, "warm", self.prepare_argv(volume, image, missing), create_timeout,
                                        cancelled)
                if cancelled is not None and cancelled.is_set():
                    raise RuntimeError(CANCELLED)
                if done is None or done.returncode != 0:
                    raise RuntimeError("the slot's directories could not be made")
                entry["dirs"] = sorted(set(had) | set(missing))
            # Later than the end of the earlier run, and than every time an earlier run gave a
            # changed file, even if this host's clock went back since (`release` never lets
            # last_end go back). Only just later: a time ahead of the clock would be newer than
            # what this run is about to build as well, and the changed files would be built
            # again next time.
            now = max(self._clock(), (floor if _moment(floor) else 0) + STAMP_STEP)
            kept = stamp(workspace, files, previous, now)
        except BaseException as error:
            # Whatever it was, a hold that no lease answers for would keep the tree cold, and
            # its slot from every eviction, until the runner is restarted.
            with self._lock:
                self._held.pop(volume, None)
                self._remove(volume)
            if not isinstance(error, Exception):
                raise
            if isinstance(error, RuntimeError):
                return cold(str(error))
            if isinstance(error, (OSError, ValueError)):
                return cold("the snapshot's files could not be stamped")
            log.exception("warm: slot %s could not be prepared", volume)
            return cold("the slot could not be prepared")
        mounts = tuple(ex.WarmMount(volume, name, path) for name, path in zip(wanted_dirs, wanted.paths))
        return (Lease(volume, run_id, image, mounts, kept, fresh, why, image_id, now),
                {"state": "new" if fresh else "warm", "kept": False, "bytes": None, "reason": why})

    def _previous(self, volume: str) -> Optional[dict]:
        try:
            found = json.loads(self._files_path(volume).read_text())
        except (OSError, ValueError, RecursionError):
            return None
        return found if isinstance(found, dict) else None

    def _make_room(self, repo: str) -> str:
        """Evict least recently used free slots until one more fits: of *repo* while it has
        its `max_slots`, then of any repository while the runner has its `max_total_slots`.
        "" or why not. A slot that cannot be removed is passed over for the next one, and at
        most MAX_PRUNED removals are tried for one run."""
        tried = 0
        for cap, of, listed in ((self.max_slots, "repository", self._listed(repo)),
                                (self.max_total_slots, "runner", None)):
            if listed is None:
                listed = self._listed()         # after the repository's turn: what it removed is gone
            if listed is None:
                return f"Docker did not list the {of}'s slots"
            failed: set = set()
            while len(listed) >= cap:
                free = sorted((name for name in listed if name not in self._held and name not in failed),
                              key=self._last_used)
                if not free:
                    if failed:
                        return "the least recently used slot could not be removed"
                    return (f"all {cap} slots of this repository are in use" if of == "repository" else
                            f"all {cap} warm slots of this runner are in use")
                if tried >= MAX_PRUNED:
                    return "this runner holds more warm slots than it may keep"
                tried += 1
                log.info("warm: slot %s is evicted: the %s has %d slots, the most it may have is %d",
                         free[0], of, len(listed), cap)
                if self._remove(free[0]):
                    listed.remove(free[0])
                else:
                    failed.add(free[0])
        return ""

    def _last_used(self, volume: str) -> tuple:
        used = self._slots().get(volume, {}).get("last_used", 0)
        return (used if isinstance(used, (int, float)) else 0, volume)

    def release(self, lease: Lease, keep: bool, why: str = "") -> dict:
        """End a run's hold on its slot, once the run's container is gone, and say what became
        of the slot. With *keep* false (the run did not end by itself) the slot is deleted:
        what a killed build left may be half-written and look finished. Never raises."""
        volume = lease.volume
        info = {"state": "new" if lease.fresh else "warm", "kept": False, "bytes": None,
                "reason": why or lease.why}
        try:
            size = self.measure(volume, lease.run_id, lease.image) if keep else None
            image_id = lease.image_id       # as found before the run, never asked again after it
            with self._lock:
                self._held.pop(volume, None)
                entry = self._slots().get(volume)
                if keep and size is None:
                    keep, info["reason"] = False, "the slot's size could not be measured"
                elif keep and size > self.max_slot_bytes:
                    keep, info["reason"] = False, (f"the slot holds {size} bytes, more than this runner's "
                                                   f"limit of {self.max_slot_bytes}")
                elif keep and (entry is None or not image_id):
                    keep, info["reason"] = False, "the slot's records could not be kept"
                info["bytes"] = size
                if keep:
                    try:
                        self._write(self._files_path(volume).name, lease.files)
                    except OSError:
                        keep, info["reason"] = False, "the slot's records could not be kept"
                if keep:
                    now = self._clock()
                    # The end of a run never moves back, whatever the clock did: the next run's
                    # changed files are stamped later than it, and so later than all this run
                    # built and than the time this run gave its own changed files.
                    before = entry.get("last_end")
                    ended = max(now, lease.stamped, before if _moment(before) else 0)
                    entry.update(bytes=size, image_id=image_id, last_used=now, last_end=ended)
                    entry.pop("busy", None)
                    self._save()
                    keep = self._within_budget(volume)
                    if not keep:
                        info["reason"] = "this host is over its budget for kept build directories"
                else:
                    self._remove(volume)
                info["kept"] = keep
        except Exception:
            log.exception("warm: slot %s: its release failed", volume)
            info["kept"], info["reason"] = False, "the slot could not be kept"
        finally:
            with self._lock:
                self._held.pop(volume, None)
        if not info["kept"]:
            log.info("run %s: slot %s was deleted: %s", lease.run_id, volume, info["reason"])
        return info

    def _over_budget(self, failed: Sequence[str] = ()) -> Optional[str]:
        """The slot to evict next because the slots and caches are over the host's budget together:
        the least recently used one no run holds and that is not in *failed* (those that could
        not be removed just now). None when they are within it; "" when they are over it and
        there is no such slot."""
        total = self._sum() + self._other_bytes()
        if total <= self.budget_bytes:
            return None
        free = sorted((name for name in self._slots() if name not in self._held and name not in failed),
                      key=self._last_used)
        if free:
            log.info("warm: slot %s is evicted: warm and cache hold %d bytes, over the budget of %d",
                     free[0], total, self.budget_bytes)
        return free[0] if free else ""

    def oldest_evictable(self, failed: Sequence[str] = ()) -> Optional[Tuple[str, float]]:
        """Least recently used unheld slot not in *failed*, as (volume, last_used)."""
        with self._lock:
            free = [
                (name, float((self._slots()[name].get("last_used")) or 0))
                for name in self._slots()
                if name not in self._held and name not in failed
            ]
        if not free:
            return None
        return min(free, key=lambda item: (item[1], item[0]))

    def evict(self, volume: str) -> bool:
        """Evict one slot if still unheld. Returns True if removed."""
        with self._lock:
            if volume in self._held or volume not in self._slots():
                return False
            return self._remove(volume)

    def _within_budget(self, just_used: str) -> bool:
        """Evict least recently used free slots while they are over the host's budget together.
        Whether *just_used* survived."""
        failed: List[str] = []
        while len(failed) < MAX_PRUNE_FAILURES:
            victim = self._over_budget(failed)
            if not victim:
                break       # within it, or nothing left that can go: the next release tries again
            if not self._remove(victim):
                failed.append(victim)       # passed over: the next least recently used one goes
        return just_used in self._slots() and not self._slots()[just_used].get("spoiled")

    # - pruning (prune.py runs it on a timer)

    def _clock_steady(self, now: float, seen_at: float) -> bool:
        """Whether this host's clock has kept step with the monotonic one for CLOCK_SETTLE
        seconds of this process. A clock that was set (at boot, by hand, by a time server
        correcting a large error) starts the count again: until then no slot is old."""
        offset = now - seen_at
        if self._steady is None or abs(offset - self._steady[0]) > CLOCK_TOLERANCE:
            self._steady = (offset, seen_at)
        return seen_at - self._steady[1] >= CLOCK_SETTLE

    def prune(self, max_age: float, stop: Optional[Callable[[], bool]] = None) -> Pruned:
        """One pruning pass over this runner's slots. Never raises for what Docker does.

        Deleted: a slot whose last use is more than *max_age* seconds ago; a volume with this
        runner's labels and no usable record, once a pass has seen it so for `unrecorded_age`
        seconds (the next run of its tree would replace it, not use it); and least recently
        used slots while all are over the budget together. Forgotten: a record whose volume
        is gone. At most MAX_PRUNED volumes go in one pass, and *stop*() is asked before each.

        What is never deleted. A volume that is not in Docker's listing by this runner's
        instance label and kind=warm, or not named `vrun-warm-*`: so no cache volume, no
        volume of another runner, nothing unlabelled. A slot a run holds. A slot being made:
        `acquire` creates the volume, writes its record and takes the hold in one stretch
        under the lock, and every decision here is made under that lock, so a volume this
        pass listed has, by the time it is judged, either its record and its hold or neither;
        the wait of `unrecorded_age` is a second line behind that. Each removal reads the
        volume's labels again first (`_remove`).

        The clock. Age is judged by the wall clock, which is all a record that outlives the
        process can hold. No slot is judged by age when that clock is earlier than the latest
        use on record (it went back), nor until it has run steadily for CLOCK_SETTLE seconds
        of this process (so not in the pass at start-up, and not just after it was set). A
        clock that stays years ahead is not noticed; MAX_PRUNED per pass is what bounds that.

        Lost records. With `state.json` missing or unreadable every slot is a volume without
        a record: nothing goes in the pass that first sees them, and they go after
        `unrecorded_age`, MAX_PRUNED a pass, unless a run has taken (and so replaced) them.
        """
        done = Pruned()
        if not self._passing.acquire(blocking=False):
            done.listed, done.by_age, done.why = False, False, "a pass is under way"
            return done
        try:
            self._prune(max_age, stop or (lambda: False), done)
        except Exception:       # a fault here is this pass's alone
            log.exception("warm: the pruning pass failed")
            done.failures += 1
        finally:
            self._passing.release()
        return done

    def _prune(self, max_age: float, stop: Callable[[], bool], done: Pruned) -> None:
        listed = self._listed()         # not under the lock: it only says where to look
        if listed is None:
            done.listed, done.by_age, done.why = False, False, "Docker did not list the slots"
            return
        names = set(listed[:MAX_LISTED])
        now, seen_at = self._clock(), self._monotonic()
        steady = self._clock_steady(now, seen_at)
        with self._lock:
            used = {name: entry.get("last_used") for name, entry in self._slots().items()}
            self._unrecorded = {name: first for name, first in self._unrecorded.items() if name in names}
        known = [moment for moment in used.values() if _moment(moment)]
        if not steady:
            self._behind_since = None
            done.by_age, done.why = False, f"this host's clock has not run steadily for {CLOCK_SETTLE:g} seconds yet"
        elif known and now < max(known):
            if self._behind_since is None:
                self._behind_since = seen_at
            if seen_at - self._behind_since >= CLOCK_BEHIND_RESET:
                with self._lock:
                    slots = self._slots()
                    clamped = 0
                    for entry in slots.values():
                        if _moment(entry.get("last_used")) and entry["last_used"] > now:
                            entry["last_used"] = now
                            clamped += 1
                    if clamped:
                        self._save()
                        log.warning("warm: clamped %d future-dated slot last_used timestamp(s) to now", clamped)
                self._behind_since = None
            else:
                done.by_age, done.why = False, CLOCK_BEHIND
        else:
            self._behind_since = None
        # Longest unused first, so that what a pass has room for is what is oldest.
        order = sorted(names | set(used), key=lambda name: (used[name] if _moment(used.get(name)) else 0, name))
        unanswered = 0
        for volume in order:
            if stop() or unanswered >= MAX_PRUNE_FAILURES:
                return
            with self._lock:
                entry = self._slots().get(volume)
                if volume in self._held:
                    self._unrecorded.pop(volume, None)
                    continue
                if volume not in names:
                    # A record without a listed volume. Asked again by name: the slot may have
                    # been made after the listing.
                    labels = self._labels(volume) if entry is not None else {"": ""}
                    if labels is None:
                        done.failures += 1
                        unanswered += 1
                    elif not labels:
                        self._forget(volume)
                        self._save()
                        done.forgotten.append(volume)
                    continue
                reason = self._due(volume, entry, now, seen_at, max_age if done.by_age else None)
                if not reason:
                    continue
                # A removal that fails counts toward the pass's bound like one that works, and
                # the pass goes on to the next slot: one that cannot be removed (a container
                # still uses it) must not shield the others.
                if done.tried >= MAX_PRUNED:
                    done.more = True
                    continue
                done.tried += 1
                log.info("warm: slot %s is pruned: %s", volume, reason)
                if self._remove(volume):
                    self._unrecorded.pop(volume, None)
                    done.removed.append(volume)
                else:
                    done.failures += 1
        failed: List[str] = []
        while not stop():
            with self._lock:
                victim = self._over_budget(failed)
                if not victim:
                    return
                if done.tried >= MAX_PRUNED:
                    done.more = True
                    return
                done.tried += 1
                if self._remove(victim):
                    done.removed.append(victim)
                else:
                    done.failures += 1
                    failed.append(victim)

    def _due(self, volume: str, entry: Optional[dict], now: float, seen_at: float, max_age: Optional[float]) -> str:
        """Why a listed slot no run holds is to be deleted in this pass, or "". Under the lock."""
        if entry is not None and (entry.get("busy") or entry.get("spoiled")):
            # No run holds it (the caller looked, under the lock that `acquire` and `release`
            # set and clear both under), so the run that had it was cut off, or its removal
            # failed. No run would use it as it is: it only takes room.
            return "a run in it was cut off or it could not be removed"
        if entry is None or not _moment(entry.get("last_used")):
            first = self._unrecorded.setdefault(volume, seen_at)
            if seen_at - first >= self.unrecorded_age:
                return f"it has had no usable record for {self.unrecorded_age:g} seconds"
            return ""
        self._unrecorded.pop(volume, None)
        if max_age is not None and now - entry["last_used"] > max_age:
            return f"it was not used for {max_age:g} seconds"
        return ""

    def recover(self) -> List[str]:
        """At start-up, before any run is admitted: delete the slots whose records say a run
        holds them or that they could not be removed. No run of this process holds anything
        yet, so those are what a runner that died left; no run would use them as they are, and
        until they went they would count with the size of before their last run. Each removal
        reads the volume's labels first, like every other. Returns the volumes deleted; gives
        up after MAX_PRUNE_FAILURES removals that fail (a Docker that does not answer must
        not hold up the start), and what is left goes in a pruning pass. Never raises."""
        removed: List[str] = []
        try:
            with self._lock:
                left = sorted(name for name, entry in self._slots().items()
                              if (entry.get("busy") or entry.get("spoiled")) and name not in self._held)
                failures = 0
                for volume in left[:MAX_PRUNED]:
                    if failures >= MAX_PRUNE_FAILURES:
                        break
                    if self._remove(volume):
                        removed.append(volume)
                    else:
                        failures += 1
                self._total, self._shown = self._sum(), self._list()
        except Exception:
            log.exception("warm: the slots a dead runner left could not be looked through")
        if removed:
            log.info("warm: deleted %d slots left in use by a runner that stopped (%s)", len(removed),
                     ", ".join(removed))
        return removed

    def held(self) -> Dict[str, str]:
        with self._lock:
            return dict(self._held)
