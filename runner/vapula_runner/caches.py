"""Cache volume tracking, measurement, and pruning (docs/compute-offload.md, "Pruning").

Design choices (vap-oq6f.43):
(a) Where last use and size are recorded: in `work_root/warm/caches.json`, per runner.
    With two runners on one host each knows only its own use; Docker itself refuses
    to remove a volume still mounted by a live container, which protects active runs.
(b) Instance label: cache volumes continue to carry `vapula.runner=1` and
    `vapula.runner.kind=cache` WITHOUT an instance label (`execute.labels(None, "cache")`)
    so existing `vrun-cache-*` volumes are not orphaned.
(c) Measurement: a cache volume is measured during a prune pass (not at the end of every
    run, because concurrent runs share caches) when it is not held by a live run, using
    `Slots.measure_argv` with the image of the last run that used it — only if that
    image is still on the runner's `allowed_images` list.
(d) Scoping: cache volume names are scoped per repository (`vrun-cache-<scope>-<name>`)
    when the signed ticket carries `repo` (`vap-oq6f.25`).

Standard library only.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Dict, Optional, Sequence, Tuple

from . import execute as ex
from . import warm

log = logging.getLogger("vapula_runner")

STATE_FILE = "caches.json"


class Caches:
    """Tracks, measures, and prunes `vrun-cache-*` Docker volumes for one Service."""

    def __init__(self, work_root: Path, *, docker: Sequence[str] = ex.DOCKER,
                 allowed_images: Sequence[str] = (), prefix: str = ex.CACHE_PREFIX,
                 budget_bytes: int = 40 << 30,
                 clock: Callable[[], float] = time.time, monotonic: Callable[[], float] = time.monotonic,
                 call: Optional[Callable[[Sequence[str], float], subprocess.CompletedProcess]] = None,
                 remove_container: Optional[Callable[[str], str]] = None):
        self.work_root = Path(work_root)
        self.docker = list(docker)
        self.allowed_images = set(allowed_images)
        self.prefix = prefix
        self.budget_bytes = budget_bytes
        self._clock = clock
        self._monotonic = monotonic
        self.unrecorded_age = warm.UNRECORDED_MIN_AGE
        self._unrecorded: Dict[str, float] = {}
        self._steady: Optional[Tuple[float, float]] = None
        self._behind_since: Optional[float] = None
        self._passing = threading.Lock()
        self._total = 0
        self._call = call or (lambda args, timeout: ex._docker_call(self.docker, args, timeout))
        self._call_for_run = (lambda args, timeout, cancelled: call(args, timeout)) if call else (
            lambda args, timeout, cancelled: ex._docker_call(self.docker, args, timeout, cancelled))
        self._remove_container = remove_container or (lambda name: ex.remove_container(self.docker, name))
        self._dir = self.work_root / warm.STATE_DIR
        self._lock = threading.Lock()
        self._held: Dict[str, int] = {}         # volume -> refcount of live runs using it
        self._state: Optional[dict] = None      # volume -> {"last_used", "bytes", "image", "needs_measure"}

    def total_bytes(self) -> int:
        """Total measured bytes of tracked cache volumes, read without the lock."""
        with self._lock:
            caches = self._caches()
            self._total = sum(int(entry.get("bytes") or 0) for entry in caches.values())
            return self._total

    def _caches(self) -> dict:
        if self._state is None:
            path = self._dir / STATE_FILE
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                inner = loaded.get("caches") if isinstance(loaded, dict) else None
                self._state = inner if isinstance(inner, dict) else {}
            except FileNotFoundError:
                self._state = {}
            except (OSError, ValueError):
                log.warning("caches: could not read %s; starting with empty cache state", path)
                self._state = {}
            self._total = sum(int(entry.get("bytes") or 0) for entry in self._state.values()
                              if isinstance(entry, dict))
        return self._state

    def _save(self) -> None:
        caches = self._caches()
        self._dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".caches.", suffix=".tmp", dir=self._dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"caches": caches}, handle, sort_keys=True)
            os.replace(tmp, self._dir / STATE_FILE)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        self._total = sum(int(entry.get("bytes") or 0) for entry in caches.values()
                          if isinstance(entry, dict))

    def hold(self, volumes: Sequence[str]) -> None:
        """Mark *volumes* as in use by a live run so a prune pass never removes them."""
        if not volumes:
            return
        with self._lock:
            for volume in volumes:
                self._held[volume] = self._held.get(volume, 0) + 1

    def release(self, volumes: Sequence[str], image: str, *, used: bool = True) -> None:
        """Release a run's hold on *volumes* and record last use, image, and measurement need."""
        if not volumes:
            return
        with self._lock:
            for volume in volumes:
                left = self._held.get(volume, 0) - 1
                if left <= 0:
                    self._held.pop(volume, None)
                else:
                    self._held[volume] = left
            if used:
                now = self._clock()
                caches = self._caches()
                for volume in volumes:
                    entry = caches.get(volume)
                    if not isinstance(entry, dict):
                        entry = {"bytes": 0}
                        caches[volume] = entry
                    entry["last_used"] = now
                    if image:
                        entry["image"] = image
                    entry["needs_measure"] = True
                self._save()

    def _mine(self, labels: dict) -> bool:
        return labels.get(ex.LABEL) == "1" and labels.get(ex.KIND_LABEL) == "cache"

    def _labels(self, volume: str) -> Optional[dict]:
        try:
            found = self._call(
                ["volume", "inspect", "--format", "{{json .Labels}}", volume], ex._CONTROL_TIMEOUT)
        except (subprocess.TimeoutExpired, OSError):
            return None
        if found.returncode != 0:
            if "no such volume" in found.stderr.lower():
                return {}
            return None
        try:
            parsed = json.loads(found.stdout.strip() or "{}")
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return None

    def _listed(self) -> Optional[list]:
        try:
            found = self._call([
                "volume", "ls",
                "--filter", f"label={ex.LABEL}=1",
                "--filter", f"label={ex.KIND_LABEL}=cache",
                "--format", "{{.Name}}",
            ], ex._CONTROL_TIMEOUT)
        except (subprocess.TimeoutExpired, OSError):
            return None
        if found.returncode != 0:
            return None
        return [line.strip() for line in found.stdout.splitlines() if line.strip().startswith(self.prefix)]

    def _measure(self, volume: str, image: str, cancelled: Optional[threading.Event] = None) -> Optional[int]:
        if not image or image not in self.allowed_images:
            return None
        helper = f"vrun-cache-measure-{os.getpid()}-{threading.get_ident()}"
        argv = [
            "run", "--rm", "--name", helper, *ex.labels(None, "helper"),
            "--network", "none", "--security-opt", "no-new-privileges", "--cap-drop", "ALL",
            *ex._HELPER_LIMITS, *warm.measure_argv(volume, image),
        ]
        try:
            ran = self._call_for_run(argv, warm.MEASURE_TIMEOUT, cancelled)
        except (subprocess.TimeoutExpired, OSError, ex.Interrupted):
            self._remove_container(helper)
            return None
        if ran.returncode != 0:
            return None
        first = (ran.stdout or "").strip().split()[:1]
        if not first:
            return None
        try:
            return int(first[0]) * 1024
        except ValueError:
            return None

    def _remove(self, volume: str) -> bool:
        if not volume.startswith(self.prefix):
            return False
        labels = self._labels(volume)
        if labels is None:
            return False
        if labels and not self._mine(labels):
            return False
        if labels:
            try:
                removed = self._call(["volume", "rm", volume], ex._CONTROL_TIMEOUT)
            except (subprocess.TimeoutExpired, OSError):
                return False
            if removed.returncode != 0 and "no such volume" not in removed.stderr.lower():
                log.warning("caches: could not remove %s: %s", volume, removed.stderr.strip()[:200])
                return False
        self._caches().pop(volume, None)
        self._save()
        return True

    def oldest_evictable(self, failed: Sequence[str] = ()) -> Optional[Tuple[str, float]]:
        """Least recently used unheld cache volume not in *failed*, as (volume, last_used)."""
        with self._lock:
            free = [
                (name, float(entry.get("last_used") or 0))
                for name, entry in self._caches().items()
                if isinstance(entry, dict) and name not in self._held and name not in failed
            ]
        if not free:
            return None
        return min(free, key=lambda item: (item[1], item[0]))

    def evict(self, volume: str) -> bool:
        """Evict one cache volume if still unheld. Returns True if removed."""
        with self._lock:
            if volume in self._held or volume not in self._caches():
                return False
            return self._remove(volume)

    def _clock_steady(self, now: float, seen_at: float) -> bool:
        offset = now - seen_at
        if self._steady is None or abs(offset - self._steady[0]) > warm.CLOCK_TOLERANCE:
            self._steady = (offset, seen_at)
        return seen_at - self._steady[1] >= warm.CLOCK_SETTLE

    def _due(self, volume: str, entry: Optional[dict], now: float, seen_at: float,
             max_age: Optional[float]) -> str:
        if entry is None:
            first = self._unrecorded.setdefault(volume, seen_at)
            if seen_at - first >= self.unrecorded_age:
                return "no usage record"
            return ""
        self._unrecorded.pop(volume, None)
        if max_age is None:
            return ""
        last_used = entry.get("last_used")
        if not warm._moment(last_used):
            return ""
        if now - last_used > max_age:
            return f"unused for {int(now - last_used)}s"
        return ""

    def prune(self, max_age: float, stop: Optional[Callable[[], bool]] = None) -> warm.Pruned:
        """One pruning pass over cache volumes: measure dirty unheld caches, forget missing
        volumes, and remove volumes unused for *max_age* seconds or unrecorded past grace."""
        done = warm.Pruned()
        if not self._passing.acquire(blocking=False):
            done.listed, done.by_age, done.why = False, False, "a pass is under way"
            return done
        try:
            self._prune(max_age, stop or (lambda: False), done)
        except Exception:
            log.exception("caches: the pruning pass failed")
            done.failures += 1
        finally:
            self._passing.release()
        return done

    def _prune(self, max_age: float, stop: Callable[[], bool], done: warm.Pruned) -> None:
        listed = self._listed()
        if listed is None:
            done.listed, done.by_age, done.why = False, False, "Docker did not list the caches"
            return
        names = set(listed[:warm.MAX_LISTED])
        now, seen_at = self._clock(), self._monotonic()
        steady = self._clock_steady(now, seen_at)
        with self._lock:
            used = {name: entry.get("last_used") for name, entry in self._caches().items()
                    if isinstance(entry, dict)}
            self._unrecorded = {name: first for name, first in self._unrecorded.items() if name in names}
        known = [moment for moment in used.values() if warm._moment(moment)]
        if not steady:
            self._behind_since = None
            done.by_age, done.why = False, f"this host's clock has not run steadily for {warm.CLOCK_SETTLE:g} seconds yet"
        elif known and now < max(known):
            if self._behind_since is None:
                self._behind_since = seen_at
            if seen_at - self._behind_since >= warm.CLOCK_BEHIND_RESET:
                with self._lock:
                    clamped = 0
                    for entry in self._caches().values():
                        if isinstance(entry, dict) and warm._moment(entry.get("last_used")) and entry["last_used"] > now:
                            entry["last_used"] = now
                            clamped += 1
                    if clamped:
                        self._save()
                self._behind_since = None
            else:
                done.by_age, done.why = False, warm.CLOCK_BEHIND
        else:
            self._behind_since = None

        # Measure dirty unheld caches whose last image is still allowed.
        with self._lock:
            to_measure = [
                (name, str(entry.get("image") or ""))
                for name, entry in self._caches().items()
                if isinstance(entry, dict) and name in names and name not in self._held
                and entry.get("needs_measure") and entry.get("image") in self.allowed_images
            ]
        for volume, image in to_measure:
            if stop():
                return
            size = self._measure(volume, image)
            if size is not None:
                with self._lock:
                    entry = self._caches().get(volume)
                    if isinstance(entry, dict) and volume not in self._held:
                        entry["bytes"] = size
                        entry["needs_measure"] = False
                        self._save()

        order = sorted(names | set(used), key=lambda name: (used[name] if warm._moment(used.get(name)) else 0, name))
        unanswered = 0
        for volume in order:
            if stop() or unanswered >= warm.MAX_PRUNE_FAILURES:
                return
            with self._lock:
                entry = self._caches().get(volume)
                if volume in self._held:
                    self._unrecorded.pop(volume, None)
                    continue
                if volume not in names:
                    labels = self._labels(volume) if entry is not None else {"": ""}
                    if labels is None:
                        done.failures += 1
                        unanswered += 1
                    elif not labels:
                        self._caches().pop(volume, None)
                        self._save()
                        done.forgotten.append(volume)
                    continue
                reason = self._due(volume, entry, now, seen_at, max_age if done.by_age else None)
                if not reason:
                    continue
                if done.tried >= warm.MAX_PRUNED:
                    done.more = True
                    continue
                done.tried += 1
                log.info("caches: volume %s is pruned: %s", volume, reason)
                if self._remove(volume):
                    self._unrecorded.pop(volume, None)
                    done.removed.append(volume)
                else:
                    done.failures += 1
                    unanswered += 1
