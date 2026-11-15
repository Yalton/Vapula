"""How many of this host's cores are in use by work that is not this runner's own runs.

The controller keeps runs off a host whose cores other people's work is using
(docs/compute-offload.md, "Choosing a host"). CPU pressure does not say that:
ten threads on twelve cores wait for nothing, so the pressure stays near zero
while the host is almost fully used. What says it is /proc/stat: the share of
the time, over all cores, that was not idle, times the number of cores.

That figure counts everything, the runner's own runs included, and the
controller already counts those: it takes the cores it promised to its runs
off the host itself. So what the runner's runs used is taken off here, and
what is sent is the rest, `cores_in_use_elsewhere`.

What a run *used* is taken off, not what it *may* use. A run that is allowed
four cores and is using none (its command has not got going, or is waiting on
a disk) would otherwise hide four cores of somebody else's work, and a second
run would be started on top of that work. What a run used is read from its
container's cgroup (cpu.stat, usage_usec). Only where that cannot be read is
the run taken off for the cores it is allowed: a host that looks too idle for
a moment is the lesser fault, since counting a pool run as other work would
close the host to the very pool it serves. The same is done for the one span
in which a run ended, when its cgroup and the count in it are gone.

The figure is the mean over the last WINDOW_SECONDS, each span between two
samples weighted by its length, so that one spike or one quiet second between
two heartbeats does not flip a host from idle to busy or back.

Standard library only, Linux only. Where /proc/stat cannot be read nothing is
said, and the controller takes the host as it did before: all cores idle.
"""

from __future__ import annotations

import re
import time
from collections import deque
from typing import Callable, Dict, Iterable, Optional, Tuple

STAT_FILE = "/proc/stat"
CGROUP_ROOT = "/sys/fs/cgroup"
WINDOW_SECONDS = 30.0
MAX_STAT_BYTES = 1 << 20        # the cpu lines come first; a host of 4096 cores fits several times
# Where Docker puts a container's cgroup under cgroup v2: with the systemd driver (the default
# there) and with the cgroupfs driver. Any other layout is not found, and the run is then taken
# off for the cores it is allowed.
CGROUP_LAYOUTS = ("system.slice/docker-{}.scope", "docker/{}")
_CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
_CORE_LINE = re.compile(r"cpu[0-9]+")

Own = Iterable[Tuple[str, float, Optional[str]]]    # (run id, the cores it may use, its container's id)


def read_stat(path: str = STAT_FILE) -> Optional[str]:
    """The text of /proc/stat, or None where it cannot be read (not Linux, or a /proc that hides it)."""
    try:
        with open(path, "r") as handle:
            return handle.read(MAX_STAT_BYTES)
    except (OSError, ValueError):
        return None


def parse_stat(text: Optional[str]) -> Optional[Tuple[int, int, int]]:
    """(busy time, all time, the number of cores) from the text of /proc/stat, the times in the
    kernel's ticks summed over all cores since boot; None for text that does not say them.

    Busy is user, nice, system, irq, softirq and steal. Time of guests is already in user and
    nice. Idle and iowait are not busy: a core waiting for a disk can be given to a run.
    """
    if not isinstance(text, str):
        return None
    total, cores = None, 0
    for line in text.splitlines():
        words = line.split()
        if not words:
            continue
        if words[0] == "cpu":
            try:
                times = [int(word) for word in words[1:9]]
            except ValueError:
                return None
            if len(times) < 4 or min(times) < 0:
                return None
            times += [0] * (8 - len(times))
            user, nice, system, idle, iowait, irq, softirq, steal = times
            busy = user + nice + system + irq + softirq + steal
            total = (busy, busy + idle + iowait)
        elif _CORE_LINE.fullmatch(words[0]):
            cores += 1
    if total is None or cores == 0:
        return None
    return total[0], total[1], cores


def container_cpu_seconds(container_id: object, root: str = CGROUP_ROOT) -> Optional[float]:
    """The CPU time container *container_id* has used since it started, in seconds, or None
    where its cgroup is not found or does not say. Only a full container id as `docker create`
    prints it is looked for, so that nothing else becomes part of a path."""
    if not isinstance(container_id, str) or not _CONTAINER_ID.fullmatch(container_id):
        return None
    for layout in CGROUP_LAYOUTS:
        try:
            with open(f"{root}/{layout.format(container_id)}/cpu.stat", "r") as handle:
                for line in handle.read(4096).splitlines():
                    words = line.split()
                    if words[:1] == ["usage_usec"] and len(words) == 2:
                        used = int(words[1])
                        return used / 1e6 if used >= 0 else None
        except (OSError, ValueError):
            continue
    return None


class Elsewhere:
    """Measures the cores in use by other work, one sample per call of `sample()`.

    *runs* gives the runner's runs whose commands are running: (run id, the cores the run may
    use, its container's id). *usage* gives the CPU seconds a container has used, or None;
    *own* the CPU seconds this process has used (unpacking snapshots and packing outputs are
    the runner's work, not somebody else's). *clock* is monotonic seconds. Tests give all of
    them, and *stat*, so that nothing of the machine they run on is read.

    Not safe to call from two threads at once: the control loop is its only caller.
    """

    def __init__(self, runs: Callable[[], Own], *, clock: Callable[[], float] = time.monotonic,
                 stat: Callable[[], Optional[str]] = read_stat,
                 usage: Callable[[Optional[str]], Optional[float]] = container_cpu_seconds,
                 own: Callable[[], float] = time.process_time, window: float = WINDOW_SECONDS):
        self._runs, self._clock, self._stat, self._usage, self._own = runs, clock, stat, usage, own
        self._window = window
        self._last: Optional[tuple] = None      # the sample before: what the next is compared with
        self._spans: deque = deque()            # (when it ended, its seconds, cores in use elsewhere in it)

    def _own_seconds(self) -> Optional[float]:
        try:
            return float(self._own())
        except Exception:       # what cannot be told is not taken off; the measurement goes on
            return None

    def sample(self) -> Optional[Tuple[int, Optional[float]]]:
        """(the host's cores, the cores in use by other work) as of now, or None where
        /proc/stat cannot be read. The second is None until there are two samples to compare."""
        parsed = parse_stat(self._stat())
        if parsed is None:
            self._last = None
            self._spans.clear()
            return None
        busy, total, cores = parsed
        now, mine = self._clock(), self._own_seconds()
        runs: Dict[str, Tuple[float, Optional[float]]] = {}
        for run_id, cpus, container in self._runs():
            runs[run_id] = (float(cpus), self._usage(container))
        last, self._last = self._last, (now, busy, total, cores, mine, runs)
        if last is not None and last[3] != cores:
            self._spans.clear()                 # cores went on or off line: the old spans are of another host
        elif last is not None:
            seconds, spent, passed = now - last[0], busy - last[1], total - last[2]
            # A counter that went back, or a span in which no time passed, is not a reading.
            if seconds > 0 and spent >= 0 and passed > 0:
                in_use = min(1.0, spent / passed) * cores
                taken = 0.0
                if mine is not None and last[4] is not None and mine >= last[4]:
                    taken += (mine - last[4]) / seconds
                before = last[5]
                for run_id in set(before) | set(runs):
                    cpus = (runs.get(run_id) or before[run_id])[0]
                    # A run that was not there at the last sample has used all it used since.
                    was = before[run_id][1] if run_id in before else 0.0
                    is_now = runs[run_id][1] if run_id in runs else None
                    if was is None or is_now is None or is_now < was:
                        taken += cpus           # not measurable, or ended in this span: what it may use
                    else:
                        taken += min(cpus, (is_now - was) / seconds)
                self._spans.append((now, seconds, min(float(cores), max(0.0, in_use - taken))))
        while self._spans and self._spans[0][0] <= now - self._window:
            self._spans.popleft()
        if not self._spans:
            return cores, None
        weight = sum(seconds for _, seconds, _ in self._spans)
        return cores, round(sum(seconds * used for _, seconds, used in self._spans) / weight, 2)
