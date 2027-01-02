"""The pruner: delete warm slots, cache volumes and run images nobody uses any more (docs/compute-offload.md, "Pruning").

At start-up and every `prune_interval` seconds, and at once when the start of a run finds the
work root's disk short (`prune_min_free_bytes`), one pass:

- a slot or cache volume not used for `prune_unused_seconds` (14 days) is deleted;
- a volume with this runner's labels that has no usable record is deleted, once a pass has seen
  it so for an hour, and a record whose volume is gone is forgotten;
- while slots and cache volumes are over `warm_budget_bytes` together, least recently used
  slots are deleted, and cache volumes only when no free slot is left;
- an allowed run image not used for `prune_image_unused_seconds` (30 days) is removed, unless a
  run uses it or another tag points at it.

What it never touches is said, and kept, in `warm.Slots.prune`, `caches.Caches.prune` and
`ImageUsage`: never a volume a run holds, as a slot only what Docker lists by this runner's
instance label and kind=warm, and never an image that is not allowed. Standard library only.

Like the sweeper it has a thread of its own, every docker call it makes is bounded in time
(`execute._docker_call`, which kills the command's whole process group at the limit), a pass
that fails is logged and the next one comes as usual, and `close()` stops a pass before its next
removal. A run that asks for a pass is never held up by it: asking sets a flag and returns.
What it logs is volume names of this runner's own making and numbers, nothing a client sent.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional, Sequence

from . import execute as ex
from . import warm
from .server import Service

log = logging.getLogger("vapula_runner")

RETRY_SECONDS = 60              # until the next pass when Docker gave this one no listing
ASKED_MIN_SECONDS = 60          # a pass asked for by a run comes no sooner than this after the last pass
IMAGE_INSPECT_TIMEOUT = 15
MISSING_IMAGES_TTL = 60.0     # how long ImageUsage.missing() reuses what Docker said
IMAGE_RM_TIMEOUT = 30
IMAGE_STATE_FILE = "image-usage.json"


@dataclass
class ImagesPruned:
    removed: list[str] = field(default_factory=list)
    failures: int = 0


class ImageUsage:
    """Tracks last-used wall-clock time per allowlisted run image and removes images unused
    for longer than *max_age* seconds.

    Safety invariants (docs/compute-offload.md, vap-oq6f.44):
    - Only images on *allowed_images* are ever considered.
    - First observation of a locally present allowlisted image seeds last_used = now so an
      existing image is never deleted before it has actually gone unused for *max_age*.
    - Never removes an image currently used by an active run, pointed at by another tag,
      or referenced by any container on the host (uses `docker image rm` without `-f`,
      never `docker image prune`).
    """

    def __init__(self, work_root: Path, *, docker: Sequence[str] = ex.DOCKER,
                 allowed_images: Sequence[str] = (),
                 active_images: Callable[[], set[str]] = lambda: set(),
                 wall_clock: Callable[[], float] = time.time):
        self.work_root = Path(work_root)
        self.docker = list(docker)
        self.allowed_images = tuple(dict.fromkeys(allowed_images))
        self._active_images = active_images
        self._wall = wall_clock
        self._state_path = self.work_root / IMAGE_STATE_FILE
        self._lock = threading.Lock()
        self._used: dict[str, float] = self._load()
        self._missing_at: Optional[float] = None    # when missing() last asked Docker
        self._missing: list[str] = []

    def _load(self) -> dict[str, float]:
        try:
            raw = json.loads(self._state_path.read_text())
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        loaded: dict[str, float] = {}
        for image, ts in raw.items():
            if isinstance(image, str) and isinstance(ts, (int, float)) and not isinstance(ts, bool):
                loaded[image] = float(ts)
        return loaded

    def _save_locked(self) -> None:
        tmp = self._state_path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(self._used, sort_keys=True) + "\n")
            os.replace(tmp, self._state_path)
        except OSError:
            pass

    def record(self, image: str) -> None:
        """Record that *image* was used for a run now."""
        if not image or image not in self.allowed_images:
            return
        with self._lock:
            self._used[image] = self._wall()
            self._save_locked()

    def _inspect(self, image: str) -> Optional[list[str]]:
        """Return RepoTags of locally present *image*, or None if absent or Docker failed."""
        try:
            done = ex._docker_call(self.docker, ["image", "inspect", "--format", "{{json .RepoTags}}", image],
                                   IMAGE_INSPECT_TIMEOUT)
        except Exception:  # noqa: BLE001
            return None
        if done.returncode != 0:
            return None
        try:
            tags = json.loads((done.stdout or "").strip())
        except ValueError:
            return None
        return [t for t in tags if isinstance(t, str)] if isinstance(tags, list) else []

    def missing(self) -> list[str]:
        """The allowed images Docker does not have here (vap-ynq7): a `NAME:local` image cannot
        be pulled, so a host without it cannot start a run that needs it. Asked of Docker at most
        once every MISSING_IMAGES_TTL seconds."""
        now = time.monotonic()
        with self._lock:
            if self._missing_at is not None and now - self._missing_at < MISSING_IMAGES_TTL:
                return list(self._missing)
        found = [image for image in self.allowed_images if not self._present(image)]
        with self._lock:
            self._missing_at, self._missing = now, found
        return list(found)

    def _present(self, image: str) -> bool:
        """Whether Docker has *image* here. A Docker that does not answer counts as having it:
        that is not a missing image, and the run itself then says what is wrong."""
        try:
            done = ex._docker_call(self.docker, ["image", "inspect", "--format", "{{.Id}}", image],
                                   IMAGE_INSPECT_TIMEOUT)
        except Exception:  # noqa: BLE001
            return True
        return done.returncode == 0 or "no such image" not in ((done.stderr or "") + (done.stdout or "")).lower()

    def prune(self, max_age: float, *, stop: Callable[[], bool] = lambda: False) -> ImagesPruned:
        result = ImagesPruned()
        if max_age <= 0 or not self.allowed_images:
            return result
        now = self._wall()
        active = self._active_images()
        for image in self.allowed_images:
            if stop():
                break
            if image in active:
                self.record(image)
                continue
            tags = self._inspect(image)
            if tags is None:
                continue
            with self._lock:
                last_used = self._used.get(image)
                if last_used is None:
                    self._used[image] = now
                    self._save_locked()
                    continue
            if now < last_used or now - last_used <= max_age:
                continue
            # Never remove an image while another tag points at the same image ID.
            other_tags = [t for t in tags if t != image]
            if other_tags:
                continue
            # Re-check active runs right before removal.
            if image in self._active_images():
                continue
            try:
                done = ex._docker_call(self.docker, ["image", "rm", image], IMAGE_RM_TIMEOUT)
            except Exception:  # noqa: BLE001
                result.failures += 1
                continue
            if done.returncode == 0:
                result.removed.append(image)
                with self._lock:
                    self._used.pop(image, None)
                    self._save_locked()
            else:
                result.failures += 1
        return result


class Pruner:
    """Prunes one Service's warm slots, caches, and unused run images. `prune()` is one pass;
    `start()` runs a pass now and then one every `prune_interval` seconds in a thread of its
    own, until `close()`; `ask()` has the thread run one soon. *clock* is monotonic seconds;
    tests move it."""

    def __init__(self, service: Service, *, clock: Callable[[], float] = time.monotonic):
        self.slots = service.slots
        self.caches = getattr(service, "caches", None)
        self.images = getattr(service, "images", None)
        self.budget_bytes = getattr(service.config, "warm_budget_bytes", 0)
        self.interval = float(service.config.prune_interval)
        self.max_age = float(service.config.prune_unused_seconds)
        self.image_max_age = float(getattr(service.config, "prune_image_unused_seconds", 0))
        self._clock = clock
        self._last: Optional[float] = None      # when the last pass began
        self._said = ""                         # why the last pass judged nothing by age, as logged
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _prune_budget(self, slots_done: warm.Pruned, caches_done: warm.Pruned) -> None:
        if self.budget_bytes <= 0 or self.caches is None:
            return
        failed_slots: list = []
        failed_caches: list = []
        tried = 0
        while (not self._stop.is_set() and tried < warm.MAX_PRUNED
               and len(failed_slots) + len(failed_caches) < warm.MAX_PRUNE_FAILURES
               and self.slots.total_bytes() + self.caches.total_bytes() > self.budget_bytes):
            slot_cand = self.slots.oldest_evictable(failed_slots)
            cache_cand = self.caches.oldest_evictable(failed_caches)
            if slot_cand is None and cache_cand is None:
                break
            pick_cache = cache_cand is not None and (slot_cand is None or cache_cand[1] < slot_cand[1])
            tried += 1
            if pick_cache:
                vol = cache_cand[0]
                if self.caches.evict(vol):
                    caches_done.removed.append(vol)
                else:
                    failed_caches.append(vol)
                    caches_done.failures += 1
            else:
                vol = slot_cand[0]
                if self.slots.evict(vol):
                    slots_done.removed.append(vol)
                else:
                    failed_slots.append(vol)
                    slots_done.failures += 1

    def prune(self) -> warm.Pruned:
        """One pass. Never raises for what Docker does."""
        self._last = self._clock()
        done = self.slots.prune(self.max_age, stop=self._stop.is_set)
        cache_done = self.caches.prune(self.max_age, stop=self._stop.is_set) if self.caches is not None else warm.Pruned()
        self._prune_budget(done, cache_done)
        images_done = (self.images.prune(self.image_max_age, stop=self._stop.is_set)
                       if self.images is not None and self.image_max_age > 0 else ImagesPruned())
        if done.removed or done.forgotten or done.failures or done.more:
            log.warning("prune: deleted %d warm slots (%s), forgot %d records, %d failures%s%s",
                        len(done.removed), " ".join(done.removed[:warm.MAX_PRUNED]) or "none",
                        len(done.forgotten), done.failures,
                        "; more are due and wait for the next pass" if done.more else "",
                        f"; no slot was judged by its age: {done.why}" if not done.by_age else "")
        if cache_done.removed or cache_done.forgotten or cache_done.failures or cache_done.more:
            log.warning("prune: deleted %d cache volumes (%s), forgot %d records, %d failures%s%s",
                        len(cache_done.removed), " ".join(cache_done.removed[:warm.MAX_PRUNED]) or "none",
                        len(cache_done.forgotten), cache_done.failures,
                        "; more are due and wait for the next pass" if cache_done.more else "",
                        f"; no cache was judged by its age: {cache_done.why}" if not cache_done.by_age else "")
        if images_done.removed or images_done.failures:
            log.warning("prune: deleted %d unused run images (%s), %d failures",
                        len(images_done.removed), " ".join(images_done.removed) or "none",
                        images_done.failures)
        done.listed = done.listed and cache_done.listed
        # Said once, not every pass: with the clock earlier than a slot's last use
        # (it was once set ahead and a slot was used then), no slot goes by age until that slot
        # is used again or evicted, and somebody should know.
        why = done.why if done.why == warm.CLOCK_BEHIND else ""
        if why != self._said:
            self._said = why
            if why:
                log.warning("prune: no slot is judged by its age: %s", why)
        return done

    def ask(self) -> None:
        """Have the thread run a pass soon. Returns at once; a run calls this (the disk is
        short) and goes on. Asked again and again, a pass still comes at most every
        ASKED_MIN_SECONDS."""
        self._wake.set()

    def prune_now(self, *, all_volumes: bool = False) -> dict:
        """Run an on-demand prune pass (vap-oq6f.46) and return counts of removed volumes.

        With *all_volumes* true, removes every unheld warm slot and cache volume regardless of
        age (never touching any volume held by a live run, and only this runner's own labelled
        volumes). Never raises for Docker errors.
        """
        age = 0 if all_volumes else self.max_age
        self._last = self._clock()
        done = self.slots.prune(age, stop=self._stop.is_set)
        cache_done = self.caches.prune(age, stop=self._stop.is_set) if self.caches is not None else warm.Pruned()
        if not all_volumes:
            self._prune_budget(done, cache_done)
        images_done = (self.images.prune(self.image_max_age, stop=self._stop.is_set)
                       if self.images is not None and self.image_max_age > 0 else ImagesPruned())
        return {
            "slots_removed": len(done.removed),
            "caches_removed": len(cache_done.removed),
            "images_removed": len(images_done.removed),
            "failures": done.failures + cache_done.failures + images_done.failures,
        }

    def _loop(self) -> None:
        while not self._stop.is_set():
            listed = True
            try:
                listed = self.prune().listed
            except Exception:       # a fault here must not end the pruner, and never the runner
                log.exception("prune: the pass failed; it will be tried again")
            due = self._clock() + (self.interval if listed else min(self.interval, RETRY_SECONDS))
            self._wake.clear()
            while not self._stop.is_set():
                left = due - self._clock()
                if left <= 0:
                    break
                if self._wake.wait(left):
                    if self._stop.is_set():
                        break
                    # Asked for by a run: not at once if a pass has just been.
                    wait = (self._last or 0) + min(ASKED_MIN_SECONDS, self.interval) - self._clock()
                    if wait > 0 and self._stop.wait(wait):
                        break
                    log.info("prune: a pass was asked for: the work root's disk is short")
                    break

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="vapula-runner-warm-prune", daemon=True)
        self._thread.start()

    def close(self, wait: float = 10) -> None:
        """Stop pruning. A pass under way stops before its next removal; the thread is a daemon,
        so a docker call that hangs cannot keep the runner from exiting."""
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None:
            thread.join(wait)
            if thread.is_alive():
                log.warning("prune: the pass under way did not stop in time; it is left behind")
