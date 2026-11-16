"""The pruner: delete warm slots nobody uses any more (docs/compute-offload.md, "Pruning").

At start-up and every `prune_interval` seconds, and at once when the start of a run finds the
work root's disk short (`prune_min_free_bytes`), one pass of `warm.Slots.prune`:

- a slot not used for `prune_unused_seconds` (14 days) is deleted;
- a volume with this runner's labels that has no usable record is deleted, once a pass has seen
  it so for an hour, and a record whose volume is gone is forgotten;
- least recently used slots are deleted while all are over `warm_budget_bytes` together.

What it never touches is said, and kept, in `warm.Slots.prune`: only volumes Docker lists by this
runner's instance label and kind=warm, never one a run holds, never a cache volume, an image or
another runner's volume. Cache volumes and images are not pruned yet. Standard library only.

Like the sweeper it has a thread of its own, every docker call it makes is bounded in time
(`execute._docker_call`, which kills the command's whole process group at the limit), a pass
that fails is logged and the next one comes as usual, and `close()` stops a pass before its next
removal. A run that asks for a pass is never held up by it: asking sets a flag and returns.
What it logs is volume names of this runner's own making and numbers, nothing a client sent.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Optional

from . import warm
from .server import Service

log = logging.getLogger("vapula_runner")

RETRY_SECONDS = 60              # until the next pass when Docker gave this one no listing
ASKED_MIN_SECONDS = 60          # a pass asked for by a run comes no sooner than this after the last pass


class Pruner:
    """Prunes one Service's warm slots. `prune()` is one pass; `start()` runs a pass now and then
    one every `prune_interval` seconds in a thread of its own, until `close()`; `ask()` has the
    thread run one soon. *clock* is monotonic seconds; tests move it."""

    def __init__(self, service: Service, *, clock: Callable[[], float] = time.monotonic):
        self.slots = service.slots
        self.caches = getattr(service, "caches", None)
        self.budget_bytes = getattr(service.config, "warm_budget_bytes", 0)
        self.interval = float(service.config.prune_interval)
        self.max_age = float(service.config.prune_unused_seconds)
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
