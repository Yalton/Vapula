"""Start a scan as soon as a fleet worker container exits (vap-emhw.2).

Every step of a bead's life (verify, review, repair, publish) is taken by a scan, and
agent-fleet-scan.timer runs one every 15 minutes, so a finished worker used to wait up
to that long for the next step. This watches Docker's event stream for the exit of a
scan-owned container (fleet-worker-*, which covers workers, reviews and repairs; see
fleet/isolation.py) and asks ScanTrigger for a scan. ScanTrigger coalesces: any number
of exits while a scan runs make exactly one more scan after it, and nothing starts
while the timer is stopped.

The stream is a best-effort shortcut. When Docker cannot be watched, the watcher
retries after RETRY seconds and the timer still scans on its own; an exit missed while
it reconnects only waits for the next scan, as before.
"""

from __future__ import annotations

import re
import subprocess
import sys
import time

from fleet import isolation

WORKER = re.compile(r"^fleet-worker-[0-9a-f]+$")
RETRY = 30
COMMAND = ["events", "--filter", "type=container", "--filter", "event=die",
           "--format", "{{.Actor.Attributes.name}}"]


def exited_workers(lines):
    """The worker names among *lines* of `docker events` output, in order."""
    for line in lines:
        name = line.strip()
        if WORKER.match(name):
            yield name


def watch_once(trigger, *, popen=subprocess.Popen):
    """Follow one `docker events` stream until it ends, asking for a scan per worker exit."""
    with popen([isolation.DOCKER, *COMMAND], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
               text=True) as events:
        for name in exited_workers(events.stdout):
            trigger.request(f"worker {name} exited", full=False)
        return events.wait()


def watch(trigger, *, popen=subprocess.Popen, sleep=time.sleep, forever=True):
    """watch_once again and again, RETRY seconds apart; for a daemon thread."""
    while True:
        try:
            code = watch_once(trigger, popen=popen)
            print(f"vapula: docker events ended ({code}); watching worker exits again in {RETRY}s",
                  file=sys.stderr)
        except Exception as exc:  # noqa: BLE001 - the timer still scans
            print(f"vapula: cannot watch worker exits ({type(exc).__name__}: {exc}); "
                  f"retrying in {RETRY}s", file=sys.stderr)
        if not forever:
            return
        sleep(RETRY)
