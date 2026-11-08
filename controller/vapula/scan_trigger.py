"""Start the fleet's scan now, after the owner changes who runs work (vap-4l0m).

agent-fleet-scan.timer runs a scan every 15 minutes. When the owner hands a project
off, starts one, pins a bead, changes its usage gate or answers a bead's question,
waiting for that timer leaves the page saying nothing happens for up to 15 minutes.
ScanTrigger.request starts agent-fleet-scan.service (Type=oneshot) at once instead,
from Vapula's own user service manager.

- Requests coalesce. While one is being served, any number of further requests make
  exactly one more scan run after it.
- A scan already running (the timer's, or a manual one) is waited for, then one
  scan follows: `systemctl start` on an activating oneshot would only join it, and
  that scan may have read the labels before the owner's change.
- Nothing starts while the timer is not active: a stopped timer means the operator
  paused the fleet or a deploy is in progress, and a scan must not run against a
  half-installed controller.

status() is what the Projects page shows: "starting" from the request until the
scan it started ends, "queued" while it waits behind a running scan, "" otherwise.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

SERVICE = "agent-fleet-scan.service"
TIMER = "agent-fleet-scan.timer"
# A scan has a deadline of its own (FLEET_SCAN_DEADLINE); past this a wait gives up.
WAIT_LIMIT = 45 * 60
POLL = 5
# How long a started oneshot may take to read as activating before it counts as done.
START_GRACE = 15
RUNNING = ("activating", "deactivating", "reloading")
# agent-fleet-scan.py FULL_SWEEP_REQUEST in its STATE_DIR (vap-emhw.3): the next scan sweeps every
# repository, not only those with fleet work under way, so an owner's change is seen at once.
FULL_SWEEP_REQUEST = "full-sweep-requested"


def full_sweep_request_path() -> Path:
    return Path(os.environ.get("FLEET_STATE_DIR") or Path.home() / ".local/state/agent-fleet") / FULL_SWEEP_REQUEST


class ScanTrigger:
    def __init__(self, *, run=subprocess.run, sleep=time.sleep, clock=time.monotonic,
                 start_thread=None, full_request=None):
        self._run, self._sleep, self._clock = run, sleep, clock
        self._full_request = full_request or full_sweep_request_path
        self._start_thread = start_thread or (
            lambda work: threading.Thread(target=work, name="vapula-scan-trigger", daemon=True).start())
        self._lock = threading.Lock()
        self._busy = False
        self._again = False
        self._status = ""

    def status(self) -> str:
        with self._lock:
            return self._status

    def request(self, why: str, *, full: bool = True) -> str:
        """Ask for a scan now; returns the status the page should show. *full*: the owner
        changed something, so that scan sweeps every repository; a worker exit needs only
        the light pass over active ones."""
        if full:
            try:
                path = self._full_request()
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            except OSError as exc:  # the scan within 14 minutes is a full sweep anyway
                print(f"vapula: could not ask for a full sweep ({exc})", file=sys.stderr)
        with self._lock:
            if self._busy:
                self._again = True
                return self._status or "starting"
            self._busy, self._again, self._status = True, False, "starting"
        print(f"vapula: scan requested now ({why})", file=sys.stderr)
        try:
            self._start_thread(self._serve)
        except Exception as exc:  # noqa: BLE001 - the timer still scans later
            print(f"vapula: scan trigger not started ({exc})", file=sys.stderr)
            self._idle()
            return ""
        return "starting"

    def _idle(self):
        with self._lock:
            self._busy, self._again, self._status = False, False, ""

    def _state(self, unit: str) -> str:
        result = self._run(["systemctl", "--user", "is-active", unit], capture_output=True, text=True, timeout=10)
        return (result.stdout or "").strip()

    def _wait_while_running(self) -> bool:
        """Wait for a running scan to end; False when it outlasts WAIT_LIMIT."""
        deadline = self._clock() + WAIT_LIMIT
        while self._state(SERVICE) in RUNNING:
            if self._clock() >= deadline:
                return False
            self._sleep(POLL)
        return True

    def _serve(self):
        try:
            while True:
                if self._state(TIMER) != "active":
                    print(f"vapula: no scan started: {TIMER} is not active (a deploy may be running); "
                          "the timer scans once it is back", file=sys.stderr)
                    return
                if self._state(SERVICE) in RUNNING:
                    with self._lock:
                        self._status = "queued"
                    if not self._wait_while_running():
                        print("vapula: no scan started: the running scan outlasted the wait", file=sys.stderr)
                        return
                    continue  # check the timer again: a deploy may have begun meanwhile
                with self._lock:
                    self._status = "starting"
                    self._again = False
                self._run(["systemctl", "--user", "start", "--no-block", SERVICE],
                          capture_output=True, text=True, timeout=10, check=True)
                # The job may take a moment to show as activating; then wait for the scan to end.
                grace = self._clock() + START_GRACE
                while self._state(SERVICE) not in RUNNING and self._clock() < grace:
                    self._sleep(1)
                self._wait_while_running()
                with self._lock:
                    if not self._again:
                        return
        except Exception as exc:  # noqa: BLE001 - the timer still scans later
            print(f"vapula: scan trigger failed ({type(exc).__name__}: {exc})", file=sys.stderr)
        finally:
            self._idle()
