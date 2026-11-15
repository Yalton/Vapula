"""The crash sweeper: remove what no live run owns (docs/compute-offload.md, "Pruning").

A run removes its own container and directory when it ends, whatever the
outcome. What that cannot cover is the runner itself dying mid-run
(`kill -9`, a power cut) and a clean-up that failed. The sweeper takes
those: at start-up and every `sweep_interval` seconds it removes

- every container carrying this runner's labels (`vapula.runner=1` and
  `vapula.runner.instance=<this work root's instance>`), and
- every run directory `<work root>/vrun-<run id>`,

that does not belong to a live run. Standard library only.

What it never touches:

- A live run's container, helper containers or directory. Live is what the
  Service's table says under the Service's lock, asked again for each run id
  just before anything of it is removed (`Service.sweep_claim`); while the
  sweeper holds an id, the Service accepts no run of that id. A listing of
  Docker or of the work root only says where to look.
- A finished run's retained outputs, `started.log`, or anything else in the
  work root that is not a `vrun-<run id>` directory.
- Volumes. It never runs `docker volume`, so cache volumes (`vrun-cache-*`)
  are beyond its reach.
- Another runner's containers. It lists by its own instance label, which is
  a hash of the work root, and a work root has one runner (the Service holds
  a lock on it). One container is removed by name and not from that listing:
  `vrun-<run id>`, when the run's marked directory is in this work root and
  the container carries a runner's label and the label of that run. That is
  what a runner from before the instance label leaves. A container of that
  name without those labels is not removed, and neither is the directory.
- Anything outside the work root. Only direct children of the work root
  that are real directories are looked at, each is checked again to resolve
  to itself, and the removal is `execute.reclaim`, which is the clean-up of
  an ordinary run: it follows no link and deletes only a directory that
  holds this runner's marker. A directory without a marker is removed only
  when it holds nothing but what a runner that died while making it leaves.

A leftover found in the first pass is removed at once: after a crash, one
sweep clears it. One first seen in a later pass is removed only when it has
been seen for `sweep_min_age` seconds. The table already makes that safe; the
wait is a second line, for the case that something creates a container or a
directory of this work root without going through the Service.

The containers of every leftover are removed before any directory, so a
directory that will not go away never keeps a container alive. Every docker
call is bounded in time, a pass gives up after a few failures of Docker,
and nothing here runs on a thread that serves the data port, so a Docker
that hangs or fails costs sweeps and nothing else.
"""

from __future__ import annotations

import logging
import os
import re
import stat
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

from . import execute as ex
from .server import Service

log = logging.getLogger("vapula_runner")

LIST_TIMEOUT = 30               # seconds the listing of this runner's containers may take
RETRY_SECONDS = 30              # until the next pass when Docker gave this one no listing
MAX_FAILURES = 3                # removals that may fail in one pass before it is given up
MAX_LISTED = 4096               # containers looked at in one pass
MAX_REPORTED = 1024             # run ids remembered as reported lost
LOST_REASON = "the runner stopped during the run; what the run left was removed when the runner started again"

# A container name as Docker allows one; a name that is not is never put on a command line.
_CONTAINER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}")
_LABELS = '{{.Label "' + ex.LABEL + '"}}\t{{.Label "' + ex.RUN_LABEL + '"}}'
_FORMAT = '{{.Names}}\t{{.Label "' + ex.RUN_LABEL + '"}}\t{{.Image}}'


@dataclass
class Swept:
    """What one pass did."""
    listed: bool = True                                 # False: Docker gave no listing, nothing was touched
    containers: List[str] = field(default_factory=list)     # names removed
    directories: List[str] = field(default_factory=list)    # run ids whose directory was removed
    failures: List[str] = field(default_factory=list)       # what could not be removed, one line each
    lost: List[str] = field(default_factory=list)           # run ids reported as lost to the controller


class Sweeper:
    """Removes the containers and run directories of one Service's work root that no live run owns.

    `sweep()` is one pass; `start()` runs a pass now and then one every
    `sweep_interval` seconds in a thread of its own, until `close()`.
    *clock* is monotonic seconds; tests move it. *on_lost*(run id, reason)
    is told of each run of an earlier process whose leftovers a pass removed
    (control.py reports it to the controller); it must not block.
    """

    def __init__(self, service: Service, *, docker: Optional[Sequence[str]] = None,
                 clock: Callable[[], float] = time.monotonic,
                 on_lost: Optional[Callable[[str, str], None]] = None):
        self.service = service
        self.docker = list(service.docker if docker is None else docker)
        self.work_root = service.work_root
        self.instance = ex.instance_id(self.work_root)
        self.interval = float(service.config.sweep_interval)
        self.min_age = float(service.config.sweep_min_age)
        self.on_lost = on_lost
        self._clock = clock
        self._first = True                      # until one pass has had a listing from Docker
        self._seen: Dict[str, float] = {}       # leftover -> when a pass first saw it as one
        self._reported: set = set()
        self._stuck: set = set()                # run ids whose directory would not go in the last pass
        self._warned: set = set()
        self._secrets = [text for text in (service.config.ticket_secret, service.config.runner_token) if text]
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # - what is there

    def _shown(self, text: object, limit: int = 300) -> str:
        """Words for the log: one printable line, and never one of the runner's secrets."""
        line = "".join(char if char.isprintable() else "?" for char in str(text))
        for secret in self._secrets:
            line = line.replace(secret, "[secret]")
        return line[:limit]

    def _warn_once(self, key: str, message: str, *args) -> None:
        if key not in self._warned:
            if len(self._warned) >= MAX_REPORTED:
                self._warned.clear()
            self._warned.add(key)
            log.warning(message, *args)

    def _containers(self) -> Optional[List[tuple]]:
        """(name, run id or "", image) of every container with this runner's labels, or None
        when Docker gave no usable answer in time."""
        try:
            listed = ex._docker_call(
                self.docker, ["ps", "--all", "--no-trunc", "--filter", f"label={ex.LABEL}=1",
                              "--filter", f"label={ex.INSTANCE_LABEL}={self.instance}", "--format", _FORMAT],
                LIST_TIMEOUT)
        except subprocess.TimeoutExpired:
            log.warning("sweep: docker did not list the containers within %d seconds; nothing was swept",
                        LIST_TIMEOUT)
            return None
        except (OSError, subprocess.SubprocessError) as error:
            log.warning("sweep: docker could not be run (%s); nothing was swept", self._shown(error))
            return None
        if listed.returncode != 0:
            log.warning("sweep: docker could not list the containers (%s); nothing was swept",
                        self._shown(listed.stderr.strip() or f"exit status {listed.returncode}"))
            return None
        found = []
        for line in listed.stdout.splitlines()[:MAX_LISTED]:
            name, _, rest = line.partition("\t")
            run_id, _, image = rest.partition("\t")
            if not _CONTAINER.fullmatch(name):
                continue        # nothing this runner named; never put on a command line
            found.append((name, run_id if ex._RUN_ID.fullmatch(run_id) else "", image))
        return found

    def _directories(self) -> Dict[str, Path]:
        """Run id -> its run directory, for every real directory `vrun-<run id>` directly in the
        work root. A link of that name, or a file, is left alone and said once."""
        found: Dict[str, Path] = {}
        try:
            entries = list(os.scandir(self.work_root))
        except OSError as error:
            log.warning("sweep: the work root cannot be read (%s)", error.strerror)
            return found
        for entry in entries:
            if not entry.name.startswith(ex.NAME_PREFIX):
                continue
            run_id = entry.name[len(ex.NAME_PREFIX):]
            if not ex._RUN_ID.fullmatch(run_id):
                continue
            try:
                real = not entry.is_symlink() and entry.is_dir(follow_symlinks=False)
            except OSError:
                real = False
            if real:
                found[run_id] = self.work_root / entry.name
            else:
                self._warn_once("entry " + entry.name, "sweep: %s in the work root is not a directory; left alone",
                                self._shown(entry.name))
        return found

    def _inside(self, path: Path) -> bool:
        """Whether *path* is, right now, a real directory that resolves to itself directly in
        the work root: no link on the way to it, and none in its place."""
        try:
            mode = os.lstat(path).st_mode
        except OSError:
            return False
        return stat.S_ISDIR(mode) and path.parent == self.work_root and os.path.realpath(path) == str(path)

    # - one pass

    def _due(self, key: str, now: float) -> bool:
        """Whether a leftover may be removed in this pass: one that a pass has seen for min_age
        seconds, which those of the first pass count as having been."""
        return now - self._seen[key] >= self.min_age

    def sweep(self) -> Swept:
        """One pass. Never raises for what Docker or the file system does."""
        done = Swept()
        containers = self._containers()
        if containers is None:
            # Without the listing nobody knows which containers are alive, and a directory is
            # not deleted from under a container that may still be running in it.
            done.listed = False
            return done
        directories = self._directories()
        first, now = self._first, self._clock()
        self._first = False
        by_run: Dict[str, List[tuple]] = {}
        for name, run_id, image in containers:
            by_run.setdefault(run_id, []).append((name, image))
        live = set(self.service.live_run_ids())
        leftovers = {run_id for run_id in set(by_run) | set(directories) if run_id not in live}
        # What the first pass finds was there before this runner sweeps: it is due at once, and
        # stays due in later passes if this one fails on it or ends before it gets there.
        self._seen = {key: self._seen.get(key, now - self.min_age if first else now) for key in leftovers}
        due = [run_id for run_id in sorted(leftovers) if self._due(run_id, now)]
        # The containers of every leftover first: one may still be running a command whose time
        # limit died with the runner that started it, and no directory that will not go away
        # may keep the pass from reaching it. Only Docker failing ends a pass early.
        quiet, failed = [], 0
        for run_id in due:
            if self._stop.is_set() or failed >= MAX_FAILURES:
                break
            names = [name for name, _ in by_run.get(run_id, [])]
            if run_id == "":
                # Labelled as this runner's and of no run: no run can be live in it.
                failed += [self._remove_container(name, done) for name in names].count(False)
                continue
            kind = self.service.sweep_claim(run_id)
            if kind is None:
                self._seen[run_id] = now        # live after all (or the runner is stopping)
                continue
            try:
                gone = [self._remove_container(name, done) for name in names]
            finally:
                self.service.sweep_release(run_id)
            failed += gone.count(False)
            if all(gone) and run_id in directories:
                quiet.append(run_id)    # else a container may still be alive in the directory
        # Then the directories, those that would not go last time after the others.
        stuck = set()
        for run_id in sorted(quiet, key=lambda run_id: (run_id in self._stuck, run_id)):
            if self._stop.is_set() or failed >= MAX_FAILURES:
                if run_id in self._stuck:
                    stuck.add(run_id)   # not tried in this pass: still to come last
                continue
            kind = self.service.sweep_claim(run_id)     # asked again: a run of this id may have come
            if kind is None:
                self._seen[run_id] = now
                continue
            before = len(done.failures)
            try:
                images = [image for _, image in by_run.get(run_id, [])]
                if self._reclaim(run_id, kind, images, directories[run_id], done) is False:
                    failed += 1         # Docker did not answer
            except Exception:       # one run's leftovers never end the pass
                log.exception("sweep: run %s: removing what it left failed", run_id)
                done.failures.append(f"run {run_id}: unexpected failure")
            finally:
                self.service.sweep_release(run_id)
            if len(done.failures) > before:
                stuck.add(run_id)
        self._stuck = stuck
        if done.containers or done.directories:
            log.warning("sweep: removed what no live run owned: containers %s; run directories of %s",
                        self._shown(" ".join(done.containers) or "none", 500),
                        self._shown(" ".join(done.directories) or "none", 500))
        return done

    def _remove_container(self, name: str, done: Swept) -> bool:
        error = ex.remove_container(self.docker, name)
        if error:
            done.failures.append(self._shown(error))
            log.warning("sweep: %s", self._shown(error))
            return False
        done.containers.append(name)
        return True

    def _named(self, name: str) -> Optional[str]:
        """Whose the container called *name* (`vrun-<run id>`) is: "absent" when there is none,
        "ours" when it carries a runner's label and the label of that run, "other" when it does
        not, and None when Docker did not say.

        The instance label is not asked for here. This is asked only for a run whose directory
        is in this work root, and a container made by a runner from before the instance label
        carries the other two: with its directory here, it is this runner's own leftover.
        """
        try:
            listed = ex._docker_call(self.docker, ["ps", "--all", "--no-trunc", "--filter", f"name=^{name}$",
                                                   "--format", _LABELS], LIST_TIMEOUT)
        except (OSError, subprocess.SubprocessError) as error:
            log.warning("sweep: docker did not say whose container %s is (%s)", name, self._shown(error))
            return None
        if listed.returncode != 0:
            log.warning("sweep: docker did not say whose container %s is (%s)", name,
                        self._shown(listed.stderr.strip() or f"exit status {listed.returncode}"))
            return None
        lines = [line for line in listed.stdout.split("\n") if line.strip("\r") != ""]
        if not lines:
            return "absent"
        ours = all(line.rstrip("\r").split("\t") == ["1", name[len(ex.NAME_PREFIX):]] for line in lines)
        return "ours" if ours else "other"

    def _image(self, marker: Optional[dict], images: Sequence[str]) -> str:
        """The image the clean helper may run in: the run's own if this runner still allows it,
        else the default image. Never an image off the allowlist."""
        allowed = set(self.service.config.images)
        wanted = [marker.get("image") if marker else None, *images, self.service.config.default_image]
        return next((image for image in wanted if isinstance(image, str) and image in allowed), "")

    def _reclaim(self, run_id: str, kind: str, images: Sequence[str], directory: Path,
                 done: Swept) -> Optional[bool]:
        """Remove the directory of claimed *run_id*, whose listed containers are gone. False
        when Docker did not answer; what could not be removed is in done.failures."""
        if not self._inside(directory):
            self._warn_once("outside " + run_id, "sweep: %s is not a directory of the work root any more; left alone",
                            self._shown(directory))
            return None
        # The removal below removes the container `vrun-<run id>` by name, and deletes files a
        # container of that name may be using. So the name must be free or this runner's.
        name = ex.container_name(run_id)
        whose = self._named(name)
        if whose is None:
            done.failures.append(f"run {run_id}: docker did not say whose container {name} is")
            return False
        if whose == "other":
            self._warn_once("foreign " + run_id, "sweep: a container named %s does not carry this runner's labels; "
                            "it and %s are left alone", name, self._shown(directory))
            return None
        marker = ex.read_marker(directory)
        if marker is None or marker.get(ex.RUN_LABEL) != run_id:
            if whose == "absent" and self._remove_unmarked(directory):
                done.directories.append(run_id)
            else:
                self._warn_once("unmarked " + run_id, "sweep: %s holds no marker of this runner and is not empty; "
                                "left alone", self._shown(directory))
            return None
        errors = ex.reclaim(self.work_root, run_id, self._image(marker, images), docker=self.docker)
        if errors or os.path.lexists(directory):
            for error in errors or [f"run directory {directory} could not be removed"]:
                done.failures.append(self._shown(error))
                log.warning("sweep: run %s: %s", run_id, self._shown(error))
            return None if not any(error.startswith("container ") for error in errors) else False
        done.directories.append(run_id)
        self._lost(run_id, kind, marker, done)
        return None

    def _remove_unmarked(self, directory: Path) -> bool:
        """Remove a run directory without a marker if it is what a runner that died while making
        it leaves, and nothing more: no entry but a marker file (whole, torn or still under its
        temporary name) and an empty `workspace`. Such a directory never held a run's files.
        Anything else in it, and a marker that is not a plain file, leaves it alone."""
        try:
            entries = os.listdir(directory)
            for entry in entries:
                mode = os.lstat(directory / entry).st_mode
                if entry in (ex.RUN_DIR_MARKER, ex.MARKER_TEMP):
                    if not stat.S_ISREG(mode):
                        return False
                elif entry != "workspace" or not stat.S_ISDIR(mode) or os.listdir(directory / entry):
                    return False
            for entry in entries:
                if entry == "workspace":
                    os.rmdir(directory / entry)
                else:
                    os.unlink(directory / entry)
            os.rmdir(directory)
        except OSError:
            return False
        return True

    def _lost(self, run_id: str, kind: str, marker: dict, done: Swept) -> None:
        """Tell the controller of a run an earlier process of this runner held when it died."""
        created = marker.get("created")
        # By the wall clock, which is all a marker has: a clock set back between the two
        # processes makes a lost run look like one of this process, and it is then not reported
        # here. The controller has failed such a run as "runner lost" by itself.
        earlier = (kind == "unknown" and isinstance(created, int) and not isinstance(created, bool)
                   and created < int(self.service.started_at))
        if not earlier or self.on_lost is None or run_id in self._reported:
            return
        if len(self._reported) >= MAX_REPORTED:
            self._reported.clear()
        self._reported.add(run_id)
        try:
            self.on_lost(run_id, LOST_REASON)
            done.lost.append(run_id)
        except Exception:
            log.exception("sweep: run %s: its loss could not be noted for the controller", run_id)

    # - the thread

    def _loop(self) -> None:
        while not self._stop.is_set():
            listed = True
            try:
                listed = self.sweep().listed
            except Exception:       # a fault here must not end the sweeper, and never the runner
                log.exception("sweep: the pass failed; it will be tried again")
            # Docker not answering yet (a host still booting) is asked again sooner.
            if self._stop.wait(self.interval if listed else min(self.interval, RETRY_SECONDS)):
                break

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="vapula-runner-sweep", daemon=True)
        self._thread.start()

    def close(self, wait: float = 10) -> None:
        """Stop sweeping. A pass under way stops before its next removal; the thread is a
        daemon, so a docker call that hangs cannot keep the runner from exiting."""
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(wait)
            if thread.is_alive():
                log.warning("sweep: the pass under way did not stop in time; it is left behind")
