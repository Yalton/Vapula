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
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import execute as ex

log = logging.getLogger("vapula_runner")

MAX_PATHS = 16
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
PREPARE_SCRIPT = 'cd /warm && for d in "$@"; do mkdir -p "$d" && chown ' \
                 f'{ex.RUN_UID}:{ex.RUN_UID} "$d" || exit 1; done'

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


def slot_key(client: str, repo: str, tree: str) -> str:
    """What names one tree's slot: a hash over the client (from the ticket), the repository and
    the tree's identity (both from the request). The controller computes the same for the
    router's affinity; keep the two in step."""
    return hashlib.sha256(json.dumps([client, repo, tree], separators=(",", ":")).encode()).hexdigest()[:16]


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


class Slots:
    """The warm slots of one runner: which exist, which run holds which, and their bounds.

    *clock* is seconds since the epoch; tests move it. *call*(args, timeout) runs one docker
    command and returns a CompletedProcess, and *remove_container*(name) removes a helper that
    did not end by itself; tests replace both. Nothing here raises for what
    Docker does: a slot that cannot be had is a cold run with the reason, never a failed one.

    Only volumes that carry this runner's instance label are ever listed or removed, and a
    slot held by a run is never removed.
    """

    def __init__(self, work_root: Path, *, docker: Sequence[str] = ex.DOCKER, max_slots: int = 3,
                 max_slot_bytes: int = 5 << 30, budget_bytes: int = 40 << 30,
                 clock: Callable[[], float] = time.time,
                 call: Optional[Callable[[Sequence[str], float], subprocess.CompletedProcess]] = None,
                 remove_container: Optional[Callable[[str], str]] = None):
        self.work_root = Path(work_root)
        self.instance = ex.instance_id(self.work_root)
        self.docker = list(docker)
        self.max_slots, self.max_slot_bytes, self.budget_bytes = max_slots, max_slot_bytes, budget_bytes
        self._clock = clock
        self._call = call or (lambda args, timeout: ex._docker_call(self.docker, args, timeout))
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

    def _save(self) -> None:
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

    def _docker(self, args: Sequence[str], timeout: float = ex._CONTROL_TIMEOUT) -> Optional[subprocess.CompletedProcess]:
        """One docker command; None when Docker could not be run or did not answer in time."""
        try:
            return self._call(args, timeout)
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
                log.warning("warm: slot %s could not be removed%s", volume,
                            f" ({done.stderr.strip()[:200]})" if done is not None else "")
                return False
        self._forget(volume)
        self._save()
        return True

    def _image_id(self, image: str) -> str:
        done = self._docker(["image", "inspect", "--format", "{{.Id}}", image])
        found = done.stdout.strip() if done is not None and done.returncode == 0 else ""
        return found if re.fullmatch(r"[A-Za-z0-9:]{1,100}", found) else ""

    def _helper(self, run_id: str, suffix: str, flags: Sequence[str], timeout: float) -> Optional[subprocess.CompletedProcess]:
        """One helper container of a run, removed again whatever became of it."""
        name = f"{ex.container_name(run_id)}_{suffix}"
        done = self._docker(["run", "--rm", "--name", name, *ex.labels(run_id, "helper", self.instance),
                             "--network", "none", "--security-opt", "no-new-privileges", "--cap-drop", "ALL",
                             *ex._HELPER_LIMITS, *flags], timeout)
        if done is None:
            # Killed at its time limit, or never run: `docker run` going away does not stop the
            # container. One that ended took itself away (--rm).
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
        return ["--user", "0:0", "--cap-add", "DAC_READ_SEARCH", "--read-only",
                "--mount", f"type=volume,src={volume},dst=/warm,readonly,volume-nocopy",
                "--entrypoint", "du", image, "-sxk", "/warm"]

    def measure(self, volume: str, run_id: str, image: str) -> Optional[int]:
        """The bytes the slot takes on disk, or None when that could not be found out in time."""
        done = self._helper(run_id, "measure", self.measure_argv(volume, image), MEASURE_TIMEOUT)
        if done is None or done.returncode != 0:
            return None
        found = re.fullmatch(r"(\d{1,15})\s+/warm\s*", done.stdout)
        return int(found.group(1)) * 1024 if found else None

    # - a run's hold on a slot

    def acquire(self, run_id: str, client: str, image: str, workspace: Path, wanted: WarmRequest,
                files: Sequence[tuple] = (), create_timeout: float = 900) -> Tuple[Optional[Lease], dict]:
        """A slot for this run's tree, and what to tell the client: (lease, info). No lease is
        a cold run; info["reason"] says why. Never raises for what Docker does."""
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
            why = ""
            if labels:
                if wanted.clean:
                    why = "--clean"
                elif entry is None or entry.get("busy") or entry.get("spoiled"):
                    why = "its records are missing or a run in it was cut off"
                elif labels.get(IMAGE_LABEL) != image or not entry.get("image_id") \
                        or entry.get("image_id") != self._image_id(image):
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
            missing = [name for name in wanted_dirs if name not in entry.get("dirs", [])]
            if missing:
                done = self._helper(run_id, "warm", self.prepare_argv(volume, image, missing), create_timeout)
                if done is None or done.returncode != 0:
                    raise RuntimeError("the slot's directories could not be made")
                entry["dirs"] = sorted(set(entry.get("dirs", [])) | set(missing))
            # Later than the end of the earlier run even if this host's clock went back since.
            # Only just later: a time ahead of the clock would be newer than what this run is
            # about to build as well, and the changed files would be built again next time.
            now = max(self._clock(), (floor if isinstance(floor, (int, float)) else 0) + STAMP_STEP)
            kept = stamp(workspace, files, previous, now)
        except (OSError, RuntimeError, ValueError) as error:
            reason = str(error) if isinstance(error, RuntimeError) else "the snapshot's files could not be stamped"
            with self._lock:
                self._held.pop(volume, None)
                self._remove(volume)
            return cold(reason)
        mounts = tuple(ex.WarmMount(volume, name, path) for name, path in zip(wanted_dirs, wanted.paths))
        return (Lease(volume, run_id, image, mounts, kept, fresh, why),
                {"state": "new" if fresh else "warm", "kept": False, "bytes": None, "reason": why})

    def _previous(self, volume: str) -> Optional[dict]:
        try:
            found = json.loads(self._files_path(volume).read_text())
        except (OSError, ValueError, RecursionError):
            return None
        return found if isinstance(found, dict) else None

    def _make_room(self, repo: str) -> str:
        """Evict least recently used free slots of *repo* until one more fits. "" or why not."""
        listed = self._listed(repo)
        if listed is None:
            return "Docker did not list the repository's slots"
        while len(listed) >= self.max_slots:
            free = sorted((name for name in listed if name not in self._held), key=self._last_used)
            if not free:
                return f"all {self.max_slots} slots of this repository are in use"
            log.info("warm: slot %s is evicted: the repository has %d slots, the most it may have",
                     free[0], len(listed))
            if not self._remove(free[0]):
                return "the least recently used slot could not be removed"
            listed.remove(free[0])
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
            image_id = self._image_id(lease.image) if keep else ""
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
                    entry.update(bytes=size, image_id=image_id, last_used=now, last_end=now)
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

    def _within_budget(self, just_used: str) -> bool:
        """Evict least recently used free slots while they are over the host's budget together.
        Whether *just_used* survived."""
        def total() -> int:
            return sum(entry.get("bytes", 0) for entry in self._slots().values()
                       if isinstance(entry.get("bytes"), int))

        while total() > self.budget_bytes:
            free = sorted((name for name in self._slots() if name not in self._held), key=self._last_used)
            if not free:
                break
            log.info("warm: slot %s is evicted: the slots hold %d bytes, over the budget of %d",
                     free[0], total(), self.budget_bytes)
            if not self._remove(free[0]):
                break       # still over; the next release tries again
        return just_used in self._slots() and not self._slots()[just_used].get("spoiled")

    def held(self) -> Dict[str, str]:
        with self._lock:
            return dict(self._held)
