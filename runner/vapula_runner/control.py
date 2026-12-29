"""The runner's side of the control plane: register, heartbeat, obey stops, report results.

Only outbound calls to the controller, with the runner's own token
(docs/compute-offload.md, "Shape"; the routes are in controller/docs/job-api.md,
"Compute offload"). Standard library only.

    POST <controller_url>/api/v1/compute/hosts/register     at start, and again after a 409
    POST <controller_url>/api/v1/compute/hosts/heartbeat    every few seconds; the answer lists runs to stop
    POST <controller_url>/api/v1/compute/runs/<id>/result   once per run, repeated until it is answered

Nothing here can hold up or end a run. The loop has its own thread; a run's
end is noted in memory by a call that never waits, and every call to the
controller is bounded in time. A controller that is down, slow, restarted
or answering nonsense costs heartbeats and delays reports, nothing else.

The token is sent in the Authorization header of these calls and nowhere
else: it is never logged, never part of an error, and a redirect is not
followed, so it goes to the configured address only.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import socket
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from . import __version__, bundle, update
from . import execute as ex
from .cores import Elsewhere
from .server import Config, Record, Service, controller_address

log = logging.getLogger("vapula_runner")

PREFIX = "/api/v1/compute"
# Where the runner's code is installed (~/vapula-runner on a pool host, runner/ in a checkout).
CODE_DIR = Path(__file__).resolve().parent.parent
HEARTBEAT_SECONDS = 5.0         # until the controller says otherwise in its answer to register
MAX_HEARTBEAT_SECONDS = 15.0    # the controller forgets a host that is silent for longer
BACKOFF_CAP_SECONDS = 15.0      # the longest pause between tries while the controller does not answer
MAX_UNREPORTED = 256            # results kept for a controller that is away; the oldest goes first
MAX_LISTED_RUNS = 256           # the most run ids one heartbeat may carry (the controller's limit)
MAX_LISTED_SLOTS = 64           # the most warm slots one heartbeat may carry (the controller's limit)
MAX_ANSWER_BYTES = 64 << 10
MAX_REASON = 500                # the controller's limit on a failure reason
SHUTDOWN_REPORT_SECONDS = 5.0   # how long a stopping runner tries to report what is still unreported
PRESSURE_FILE = "/proc/pressure/cpu"
MAX_BUSY_REASON = 200           # the controller's limit on why a host is busy elsewhere
# What a controller is known to take. One from before a key refuses it (400), and is then told
# what it does know: everything, everything but the cores in use by other work (a controller from
# before vap-oq6f.58), not whether the host is busy elsewhere either (one from before
# vap-oq6f.54), none of these nor the warm slots (one from before vap-oq6f.45), or only the
# original registration fields without run limits (one from before vap-oq6f.34).
FULL, NOT_CORES, NOT_BUSY, BARE, PRE_LIMITS = 4, 3, 2, 1, 0
# What a heartbeat of each kind says that the next one down does not, for the log.
_SAYS = {FULL: "says how many cores are in use by other work",
         NOT_CORES: "says whether the host is busy with other work", NOT_BUSY: "lists warm slots"}
# How often a controller that refused the newer keys is offered them again. It may have been
# replaced by a newer one since, and nothing else tells a runner so: the host stays registered.
RETRY_NEWER_SECONDS = 300.0


class ControllerError(Exception):
    """The controller gave no usable answer. The message never holds the token."""


def data_url(address) -> str:
    """The address clients reach the data port at, from the listening socket's address."""
    host, port = address[:2]
    return f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"


def cpu_pressure(path: str = PRESSURE_FILE) -> Optional[float]:
    """The share of the last ten seconds in which some task waited for a CPU, in percent, or
    None where the kernel does not say (no pressure stall information, or not Linux)."""
    try:
        with open(path, "r") as handle:
            for line in handle.read(4096).splitlines():
                words = line.split()
                if words[:1] == ["some"]:
                    for word in words[1:]:
                        name, _, value = word.partition("=")
                        if name == "avg10":
                            found = float(value)
                            return found if 0 <= found <= 1000 else None
    except (OSError, ValueError):
        pass
    return None


def memory_mb() -> int:
    """This host's memory in megabytes; 0 when it cannot be read."""
    try:
        return max(0, os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // (1 << 20))
    except (OSError, ValueError, AttributeError):
        return 0


def _line(text: object, limit: int = 200) -> str:
    """*text* as one printable line, for a log or a reason sent to the controller."""
    return "".join(char if char.isprintable() else "?" for char in str(text))[:limit]


def result_of(record: Record) -> dict:
    """What the controller is told of a run that ended: the body of POST /runs/<id>/result."""
    end = record.finished_at if record.finished_at is not None else time.monotonic()
    timings = {}
    if record.executed_at is not None:
        timings = {"upload": round(max(0.0, record.executed_at - record.accepted_at), 3),
                   "run": round(max(0.0, end - record.executed_at), 3)}

    def failed(reason: str) -> dict:
        return {"state": "failed", "reason": _line(reason, MAX_REASON) or "the run failed", "timings": timings}

    if record.executed_at is None:
        # The upload was refused or broke off, or the run was stopped before the command began.
        if record.cancelled.is_set():
            return {"state": "cancelled", "timings": timings}
        return failed(f"not started: {record.error or 'the upload was not accepted'}")
    if record.error:
        return failed(record.error)
    if record.outcome == ex.CANCELLED:
        return {"state": "cancelled", "timings": timings}
    if record.outcome == ex.TIMED_OUT:
        return failed(f"the run reached its time limit of {record.request.timeout:g} seconds")
    status = record.exit_status
    if record.outcome != ex.EXITED or isinstance(status, bool) or not isinstance(status, int) \
            or not 0 <= status <= 255:
        return failed("the run ended without a usable exit status")
    return {"state": "finished", "exit_status": status, "timings": timings}


class Controller:
    """POSTs JSON to the controller with the runner's token: one connection per call, no
    redirect followed, and the whole call bounded by *timeout* seconds."""

    def __init__(self, url: str, token: str, timeout: float, clock: Callable[[], float] = time.monotonic):
        self._secure, self._host, self._port, self._prefix = controller_address(url)
        self._token = token
        self.timeout = timeout
        self._clock = clock

    def post(self, path: str, payload: dict, timeout: Optional[float] = None) -> Tuple[int, Optional[dict]]:
        """(status, the answer's JSON object or None). ControllerError when there is no answer
        in time. A redirect is an answer like any other: its status, and nothing is followed."""
        status, data = self._exchange("POST", path, json.dumps(payload).encode(), MAX_ANSWER_BYTES, timeout)
        try:
            answer = json.loads(bytes(data).decode("utf-8"))
        except (ValueError, RecursionError):
            answer = None
        return status, answer if isinstance(answer, dict) else None

    def fetch(self, path: str, limit: int, timeout: Optional[float] = None) -> bytes:
        """GET *path*'s body, at most *limit* bytes; ControllerError unless the answer is 200."""
        status, data = self._exchange("GET", path, None, limit, timeout)
        if status != 200:
            raise ControllerError(f"the controller answered {status}")
        return bytes(data)

    def _exchange(self, method: str, path: str, body: Optional[bytes], limit: int,
                  timeout: Optional[float]) -> Tuple[int, bytearray]:
        allowed = self.timeout if timeout is None else timeout
        deadline = self._clock() + allowed
        kind = http.client.HTTPSConnection if self._secure else http.client.HTTPConnection
        connection = kind(self._host, self._port, timeout=allowed)
        response = None
        try:
            connection.connect()
            link = connection.sock      # http.client lets go of it once the answer has begun

            def remaining() -> float:
                left = deadline - self._clock()
                if left <= 0:
                    raise ControllerError("the controller took too long to answer")
                link.settimeout(left)
                return left

            remaining()
            headers = {"Authorization": f"Bearer {self._token}", "Connection": "close"}
            if body is not None:
                headers.update({"Content-Type": "application/json", "Accept": "application/json"})
            connection.request(method, self._prefix + PREFIX + path, body=body, headers=headers)
            remaining()
            response = connection.getresponse()
            data = bytearray()
            while not response.isclosed():      # closed once the whole answer has been read
                remaining()
                block = response.read1(65536)
                if not block:
                    break
                data += block
                if len(data) > limit:
                    raise ControllerError("the controller's answer is too large")
            status = response.status
        except ControllerError:
            raise
        except socket.timeout:
            raise ControllerError("the controller took too long to answer") from None
        except (OSError, http.client.HTTPException, ValueError) as error:
            # The exception's kind and the system's words; never the request, which holds the token.
            raise ControllerError(f"the controller cannot be reached ({type(error).__name__}"
                                  f"{': ' + _line(error.strerror) if getattr(error, 'strerror', None) else ''})") \
                from None
        finally:
            for held in (response, connection):
                if held is not None:
                    try:
                        held.close()
                    except OSError:
                        pass
        return status, data


class Control:
    """Keeps the controller told about this runner and does what it asks.

    `step()` does whatever is due and returns how long to wait; `start()` runs
    it in a thread until `close()`. *clock* is monotonic seconds; tests move it
    and call `step()` themselves, so nothing here sleeps to let time pass.
    *heartbeat* fixes the interval; without it the controller's answer to
    register sets it.

    Unreported results are kept in memory only: at most MAX_UNREPORTED, for the
    life of this process. If the runner itself stops with some unreported, the
    controller ends those runs by its own rules ("runner lost", or "runner does
    not have the run" once a new runner's heartbeats no longer list them).
    """

    def __init__(self, config: Config, service: Service, address: str, *,
                 controller: Optional[Controller] = None, clock: Callable[[], float] = time.monotonic,
                 pressure: Callable[[], Optional[float]] = cpu_pressure, heartbeat: Optional[float] = None,
                 cores: Optional[Callable[[], Optional[Tuple[int, Optional[float]]]]] = None):
        self.config = config
        self.service = service
        self.address = address
        self.controller = controller or Controller(config.controller_url, config.runner_token,
                                                   config.controller_timeout, clock)
        self._token = config.runner_token
        self._clock = clock
        self._pressure = pressure
        # (the host's cores, the cores in use by work that is not this runner's runs), or None
        # where it cannot be measured: cores.py, sampled once with every heartbeat.
        self._cores = cores or Elsewhere(service.own_containers, clock=clock).sample
        self._in_use: dict = {}             # the last sample, as the keys a controller is sent
        self._fixed_interval = heartbeat
        self.interval = heartbeat or HEARTBEAT_SECONDS
        self._lock = threading.Lock()
        self._unreported_path = Path(config.work_root) / "unreported.json"
        self._unreported: "OrderedDict[str, dict]" = self._load_unreported()
        # The runner code this process runs, hashed once at start (vapula_runner.bundle).
        self._code_hash = bundle.code_hash(CODE_DIR)
        # A newer runner from the controller, when the configuration asks for it (update.py).
        self.updates = update.Updates(config.self_update, self._code_hash, bundle.built_images_hash(CODE_DIR))
        self.on_updated: Optional[Callable[[], None]] = None    # the new code is in place: stop
        self._registered = False
        self._registered_labels: list = []     # the labels the last registration offered
        self._was_missing: list = []            # the run images last found missing, for the log
        self._knows = FULL                  # what the controller takes, as far as its answers say
        self._retry_newer = clock()         # when a controller that takes less is next offered everything
        self._said_busy: Optional[str] = None   # the reason last sent to a controller that took it
        self._was_busy = ""                 # ... and the one last found, for the log
        self._beat_asked = False            # a heartbeat is wanted now (a run was refused for being busy)
        self._beat_failures = 0
        self._report_failures = 0
        self._next_beat = clock()
        self._next_report = clock()
        self._stopped: set = set()          # runs already cancelled on the controller's word
        self.on_prune: Optional[Callable[[bool], dict]] = None
        self._prune_seen: Optional[str] = None
        self._prune_result: Optional[dict] = None
        self._wake = threading.Event()
        self._closing = threading.Event()
        self._thread: Optional[threading.Thread] = None
        service.listener = self.run_ended
        service.busy_noticed = self.beat_soon

    # - called by the runs' own threads: never waits on the controller

    def run_ended(self, record: Record) -> None:
        """Note a run's result for the controller. Memory only; returns at once."""
        self._note(record.run_id, result_of(record))

    def run_lost(self, run_id: str, reason: str) -> None:
        """Note, for the controller, a run this process never held and whose leftovers the
        sweeper removed: it failed with the runner that held it. Memory only; returns at once.
        A result already waiting for that run stands. The controller keeps a result it has, so
        this replaces only its own guess ("runner lost") or ends a run it still takes for running."""
        self._note(run_id, {"state": "failed", "reason": _line(reason, MAX_REASON) or "the run was lost",
                            "timings": {}}, replace=False)

    def beat_soon(self) -> None:
        """The data port refused a run because the host is busy elsewhere. If the controller has
        not been told that yet, tell it with a heartbeat now and not when the next one is due, so
        that it sends no further run here. Never waits."""
        if self._said_busy:
            return
        self._beat_asked = True
        self._wake.set()

    def _load_unreported(self) -> "OrderedDict[str, dict]":
        loaded: "OrderedDict[str, dict]" = OrderedDict()
        if not self._unreported_path.exists():
            return loaded
        try:
            raw = json.loads(self._unreported_path.read_text(encoding="utf-8"))
            items = raw.items() if isinstance(raw, dict) else raw
            if not isinstance(items, (list, type({}.items()))):
                raise ValueError("unreported.json must be a list of pairs")
            for pair in items:
                if isinstance(pair, (list, tuple)) and len(pair) == 2:
                    run_id, result = pair
                    if isinstance(run_id, str) and isinstance(result, dict):
                        loaded[run_id] = result
            while len(loaded) > MAX_UNREPORTED:
                loaded.popitem(last=False)
        except (OSError, ValueError, TypeError) as exc:
            log.warning("could not read %s (%s); starting with no saved results", self._unreported_path, exc)
            return OrderedDict()
        return loaded

    def _save_unreported(self, items: List[Tuple[str, dict]]) -> None:
        if not items:
            try:
                self._unreported_path.unlink(missing_ok=True)
            except OSError as exc:
                log.warning("could not remove %s: %s", self._unreported_path, exc)
            return
        tmp = ""
        try:
            self._unreported_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".unreported.", dir=str(self._unreported_path.parent))
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(items, stream)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self._unreported_path)
            tmp = ""
        except OSError as exc:
            log.warning("could not save %s: %s", self._unreported_path, exc)
        finally:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def _note(self, run_id: str, result: dict, replace: bool = True) -> None:
        with self._lock:
            if not replace and run_id in self._unreported:
                return
            self._unreported[run_id] = result
            dropped = []
            while len(self._unreported) > MAX_UNREPORTED:
                dropped.append(self._unreported.popitem(last=False)[0])
            snapshot = list(self._unreported.items())
        self._save_unreported(snapshot)
        for run_id in dropped:
            log.warning("run %s: its result was never reported; more than %d are waiting for the controller",
                        run_id, MAX_UNREPORTED)
        self._wake.set()

    # - the loop

    def unreported(self) -> List[str]:
        with self._lock:
            return list(self._unreported)

    def running_runs(self) -> List[str]:
        """What a heartbeat lists: every run from its accepted upload until its result is reported."""
        live = self.service.live_run_ids()
        waiting = [run_id for run_id in self.unreported() if run_id not in live]
        return (live + waiting)[:MAX_LISTED_RUNS]

    def _backoff(self, failures: int) -> float:
        return min(BACKOFF_CAP_SECONDS, self.interval * 2 ** min(failures - 1, 10))

    def _shown(self, text: object) -> str:
        """A controller's words for the log: one line, and never this runner's token."""
        return _line(text).replace(self._token, "[token]") if self._token else _line(text)

    def _problem(self, what: str, failures: int, why: str) -> None:
        if failures == 1 or failures % 20 == 0:     # a controller that stays away is not a line every try
            log.warning("%s failed (%s); trying again%s", what, why,
                        "" if failures == 1 else f", {failures} tries so far")

    def _call(self, path: str, payload: dict, timeout: Optional[float] = None) -> Tuple[int, Optional[dict], str]:
        """(status, answer, why not): status 0 when the controller gave no answer at all."""
        try:
            status, answer = self.controller.post(path, payload, timeout)
        except ControllerError as error:
            return 0, None, self._shown(error)
        except Exception as error:      # whatever a transport does, the loop goes on
            return 0, None, f"the call failed ({type(error).__name__})"
        if status == 200 and answer is not None:
            return status, answer, ""
        said = answer.get("error") if answer is not None else None
        return status, answer, f"HTTP {status}" + (f": {self._shown(said)}" if isinstance(said, str) else "")

    def _busy(self) -> str:
        """Why this host takes no new run because of other work on it, as one line, or "". The
        change is said in the log once, not with every heartbeat."""
        try:
            why = _line(self.service.busy_elsewhere(), MAX_BUSY_REASON)
        except Exception:       # whatever the test of a lock file does, the heartbeat goes on
            log.exception("could not tell whether this host is busy with other work; it counts as busy")
            why = "the runner could not test its lock files"
        if why != self._was_busy:
            if why:
                log.info("this host is busy with other work (%s): no new run is taken until it is not", why)
            else:
                log.info("this host is no longer busy with other work: runs are taken again")
            self._was_busy = why
        return why

    def _measure(self) -> dict:
        """Sample the host's CPU use: {"host_cores": all its cores, "cores_in_use_elsewhere": how
        many of them work that is not this runner's runs is using, over about the last thirty
        seconds}. The second is missing until there are two samples to compare, and both where
        the kernel does not say. The controller reads a missing figure as every core idle."""
        try:
            found = self._cores()
        except Exception:       # whatever the measurement does, the heartbeat goes on
            log.exception("could not measure the cores in use on this host; nothing is said of them")
            found = None
        if found is None:
            return {}
        cores, elsewhere = found
        return {"host_cores": cores} if elsewhere is None else \
            {"host_cores": cores, "cores_in_use_elsewhere": elsewhere}

    @staticmethod
    def _each(forms):
        """*forms*, (what the controller must know, the body) from the most said to the least,
        without a body that is the same as the one before it: a refusal of that one says nothing
        new about this one."""
        tried = None
        for knows, body in forms:
            if body != tried:
                yield knows, body
            tried = body

    def _register(self) -> str:
        """Announce this host. "" when the controller took it, else why not."""
        # Two different numbers of cores: what the host gives the pool over all its runs, and
        # the most one run may ask for. With the limits of one run and the number of runs at
        # once, the controller sends here only what this runner will take.
        labels = self._offered_labels()
        self._registered_labels = labels
        # code_hash and images_hash tell the controller whether this host runs the runner it
        # deployed last (vap-mqap); runner_version is the key the Go controller reads.
        base = {"labels": labels, "cores": self.config.pool_cores,
                "memory_mb": memory_mb(), "version": __version__, "runner_version": __version__,
                "code_hash": self._code_hash, "images_hash": bundle.built_images_hash(CODE_DIR),
                "data_url": self.address}
        facts = {**base, "max_runs": self.config.max_runs, "max_run_cpus": self.config.cpu_limit,
                 "max_run_memory_bytes": self.config.memory_limit}
        busy = self._busy()
        # warm_slots: that this runner takes a request with `warm`; the router sends such a
        # request to a runner that does not say so only when no host says it. busy: that the host
        # is doing other work now and no run should be sent here. host_cores and
        # cores_in_use_elsewhere: all the host's cores (not only those it gives the pool) and how
        # many of them other work is using, so that no run is started on top of that work. A
        # controller from before a key refuses it (400); it is then told what it knows, and the
        # heartbeats leave the rest out.
        said = {**facts, "warm_slots": True, "busy": bool(busy), "busy_reason": busy}
        # Which repositories may keep a larger slot here, so that a run asking for one is sent
        # to a host that gives it.
        larger = dict(self.config.warm_repository_max_bytes)
        full = {**said, **self._in_use, **({"warm_repository_max_bytes": larger} if larger else {})}
        forms = ((FULL, full), (NOT_CORES, said),
                 (NOT_BUSY, {**facts, "warm_slots": True}), (BARE, facts), (PRE_LIMITS, base))
        first = ""
        for knows, body in self._each(forms):
            status, answer, why = self._call("/hosts/register", body)
            if status != 400:
                break
            first = first or why
        if why:
            return first or why     # refused every way: the first refusal says more
        self._knows, self._retry_newer = knows, self._clock() + RETRY_NEWER_SECONDS
        self._said_busy = busy if knows >= NOT_CORES else None
        if knows == NOT_CORES:
            log.warning("the controller does not know how many cores other work is using on a host (it "
                        "refused host_cores at registration); it may send a run here while they are in "
                        "use, and is offered the figure again every %g seconds", RETRY_NEWER_SECONDS)
        elif knows == PRE_LIMITS:
            log.warning("the controller is older (it refused max_runs at registration); registering "
                        "without run limits and offering them again every %g seconds", RETRY_NEWER_SECONDS)
        elif knows == BARE:
            log.warning("the controller does not know warm slots (it refused warm_slots at registration); "
                        "it is not told which slots this host holds, nor when the host is busy with other "
                        "work, until it takes them: it is asked again every %g seconds", RETRY_NEWER_SECONDS)
        elif knows == NOT_BUSY:
            log.warning("the controller does not know that a host can be busy with other work (it refused "
                        "busy at registration); this runner still refuses a run itself while it is, and "
                        "offers the controller the key again every %g seconds", RETRY_NEWER_SECONDS)
        self._registered = True
        if self._fixed_interval is None:
            seconds = answer.get("heartbeat_seconds")
            if not isinstance(seconds, bool) and isinstance(seconds, (int, float)) and seconds == seconds:
                self.interval = min(MAX_HEARTBEAT_SECONDS, max(1.0, float(seconds)))
        log.info("registered with the controller as %s%s; heartbeat every %g seconds",
                 self._shown(answer.get("name", "?")),
                 "" if answer.get("enabled", True) else " (disabled there: no runs will be sent)", self.interval)
        return ""

    def _offered_labels(self) -> list:
        """The configured labels less those whose run image is missing here (vap-ynq7): label X
        goes with image run-X:TAG, so a host without run-python:local is not offered for python
        runs. A change is said in the log once."""
        try:
            images = getattr(self.service, "images", None)
            missing = list(images.missing()) if images is not None else []
        except Exception:       # whatever Docker does, the host keeps its configured labels
            log.exception("could not tell which run images this host has")
            missing = []
        lost = {image.split(":", 1)[0][len("run-"):] for image in missing if image.startswith("run-")}
        labels = sorted(set(self.config.labels) - lost)
        if missing != self._was_missing:
            if missing:
                log.warning("run images missing on this host: %s; not offering the labels %s until they are "
                            "built (runner/install.sh --build-images)", ", ".join(missing),
                            ", ".join(sorted(lost & set(self.config.labels))) or "(none)")
            elif self._was_missing:
                log.info("every run image is on this host again; offering all its labels")
            self._was_missing = missing
        return labels

    def _heartbeat(self) -> str:
        """Register if needed, heartbeat, and cancel what the answer says to stop. "" or why not."""
        self._in_use = self._measure()
        # A run image that went missing, or came back, changes what the host offers: only a
        # registration says the labels, so register again.
        if self._registered and self._offered_labels() != self._registered_labels:
            self._registered = False
        for attempt in (1, 2):
            if not self._registered:
                why = self._register()
                if why:
                    return f"register: {why}"
            listed = self.running_runs()
            busy = self._busy()
            caches = getattr(self.service, "caches", None)
            beat = {"pressure": self._pressure(), "running_runs": listed,
                    # What the slots and caches held when last measured; never asks Docker and never waits.
                    "disk": {"warm_bytes": self.service.slots.total_bytes(),
                             "cache_bytes": caches.total_bytes() if caches is not None else 0}}
            if self.updates.error:
                beat["update_error"] = self.updates.error
            with self._lock:
                prune_result = self._prune_result
            if prune_result is not None:
                beat["prune_result"] = prune_result
            # A controller that took less than everything is offered everything again from time
            # to time: it may have been replaced by a newer one, which says nothing of it.
            again = self._knows < FULL and self._clock() >= self._retry_newer
            first = ""
            forms = []
            for knows in range(FULL if again else self._knows, PRE_LIMITS - 1, -1):
                body = dict(beat)
                if knows >= NOT_BUSY:
                    # Which trees would start warm here, for the router's choice of host.
                    body["slots"] = self.service.slots.reported()[:MAX_LISTED_SLOTS]
                if knows >= NOT_CORES:
                    body["busy"], body["busy_reason"] = bool(busy), busy
                if knows >= FULL:
                    body.update(self._in_use)
                forms.append((knows, body))
            for knows, body in self._each(forms):
                status, answer, why = self._call("/hosts/heartbeat", body)
                if status != 400:
                    break
                # A controller that was replaced by an older one while this runner ran refuses
                # the keys it does not know. Without them the heartbeat is one it takes.
                first = first or why
            if again:
                self._retry_newer = self._clock() + RETRY_NEWER_SECONDS
            if status == 409 and attempt == 1:      # the controller does not know this host: register again
                self._registered = False
                continue
            if why:
                return f"heartbeat: {first or why}"
            if knows < self._knows:
                log.warning("the controller refused a heartbeat that %s (%s) and took one without; that is "
                            "left out, and offered again every %g seconds", _SAYS[knows + 1], first,
                            RETRY_NEWER_SECONDS)
                self._retry_newer = self._clock() + RETRY_NEWER_SECONDS
            elif knows > self._knows:
                # A newer controller is there now. What only a registration says (that this
                # runner takes warm requests) it has not heard: register again at the next beat.
                log.info("the controller now takes what it refused before; registering again")
                self._registered = False
            self._knows = knows
            self._said_busy = busy if knows >= NOT_CORES else None
            stop = answer.get("stop")
            for run_id in stop if isinstance(stop, list) else ():
                if not isinstance(run_id, str) or run_id in self._stopped:
                    continue
                # A run this runner never had, or one that has ended, is not there to cancel.
                if self.service.cancel_run(run_id):
                    self._stopped.add(run_id)
                    log.info("run %s: stopped at the controller's request", _line(run_id, 64))
            self._stopped &= set(listed)
            if prune_result is not None:
                with self._lock:
                    if self._prune_result is prune_result:
                        self._prune_result = None
            self.updates.wanted(answer.get("runner"))
            prune_cmd = answer.get("prune")
            if (isinstance(prune_cmd, dict) and isinstance(prune_cmd.get("id"), str)
                    and prune_cmd["id"] != self._prune_seen and self.on_prune is not None):
                pid = prune_cmd["id"]
                all_volumes = bool(prune_cmd.get("all", False))
                self._prune_seen = pid
                cb = self.on_prune

                def _run_prune():
                    try:
                        counts = cb(all_volumes)
                    except Exception:  # noqa: BLE001
                        log.exception("on-demand prune %s failed", pid)
                        counts = {"slots_removed": 0, "caches_removed": 0, "images_removed": 0, "failures": 1}
                    with self._lock:
                        self._prune_result = {"id": pid, **counts}
                    self._wake.set()

                threading.Thread(target=_run_prune, name=f"vapula-prune-{pid}", daemon=True).start()
            return ""
        return "heartbeat: the controller does not keep this host registered"

    def _report(self, deadline: Optional[float] = None) -> str:
        """Report unreported results, oldest first, until one is not taken. "" or why not."""
        with self._lock:
            waiting = list(self._unreported.items())
        for run_id, result in waiting:
            timeout = None
            if deadline is not None:
                timeout = min(self.controller.timeout, deadline - self._clock())
                if timeout <= 0:
                    return "no time left"
            status, answer, why = self._call(f"/runs/{run_id}/result", result, timeout)
            if status in (400, 404):
                # Never to be taken: a run the controller does not know (a ticket signed
                # elsewhere), or a result it will not read. Repeating it changes nothing.
                log.warning("run %s: the controller refused its result for good (%s)", run_id, why)
            elif status != 200:     # any 200 ends it, whatever the answer says
                return why
            with self._lock:
                self._unreported.pop(run_id, None)
                snapshot = list(self._unreported.items())
            self._save_unreported(snapshot)
        return ""

    def step(self) -> float:
        """Do what is due now; the seconds until something is due again."""
        now = self._clock()
        # Asked for by the data port (beat_soon): at once, unless the controller is not answering
        # and the pauses between tries are what protect it.
        asked, self._beat_asked = self._beat_asked and not self._beat_failures, False
        if now >= self._next_beat or asked:
            why = self._heartbeat()
            if why:
                self._beat_failures += 1
                self._problem("the heartbeat", self._beat_failures, why)
                self._next_beat = self._clock() + self._backoff(self._beat_failures)
            else:
                if self._beat_failures:
                    log.info("the controller answers again after %d failed heartbeats", self._beat_failures)
                self._beat_failures = 0
                self._next_beat = now + self.interval
                self._consider_update()
        due = self._next_beat
        if self.unreported():
            if self._clock() >= self._next_report:
                why = self._report()
                if why:
                    self._report_failures += 1
                    self._problem("reporting a result", self._report_failures, why)
                    self._next_report = self._clock() + self._backoff(self._report_failures)
                else:
                    self._report_failures = 0
            if self.unreported():
                due = min(due, self._next_report)
        return max(0.0, due - self._clock())

    def _consider_update(self) -> None:
        """Start updating the runner if the controller has a newer one and no run is going. From the
        moment Service.updating is set no run is reserved (Service.reserve), and a run reserved
        before it is seen here, so the restart that follows an update cancels nothing."""
        if not self.updates.due() or self.on_updated is None or self.running_runs():
            return
        self.service.updating = "the runner is updating itself"
        if self.running_runs():         # a run was reserved just before: try again when it is over
            self.service.updating = ""
            return
        self.updates.running = True
        target = self.updates.target()
        threading.Thread(target=self._update, args=(target, self.updates.build_images()),
                         name="vapula-update", daemon=True).start()

    def _update(self, target: tuple, build_images: bool) -> None:
        u, (code, images) = self.updates, target
        try:
            update.apply(self.controller.fetch, code, images, build_images,
                         work_root=self.config.work_root, fence=self.config.docker_network == "vapula-run")
        except Exception as error:      # UpdateError says why; anything else is a bug, logged whole
            if not isinstance(error, update.UpdateError):
                log.exception("the runner update failed")
            why = self._shown(error)
            log.warning("runner %s not installed: %s; runs are taken again", code[:12], why)
            u.failed(target, why)
            u.running = False
            self.service.updating = ""
            self._wake.set()
            return
        log.info("runner %s installed; stopping so that systemd starts it", code[:12])
        self.on_updated()

    def flush(self, seconds: float = SHUTDOWN_REPORT_SECONDS) -> List[str]:
        """Try once more, for at most *seconds* in all, to report what is unreported; what is left."""
        if self.unreported():
            self._report(self._clock() + seconds)
        left = self.unreported()
        if left:
            log.warning("%d results were not reported to the controller before stopping: %s",
                        len(left), " ".join(left[:20]))
        return left

    def _loop(self) -> None:
        while not self._closing.is_set():
            self._wake.clear()
            try:
                delay = self.step()
            except Exception:       # a fault here must not end the loop: the runs go on regardless
                log.exception("the control loop failed; it goes on")
                delay = self.interval
            if self._closing.is_set():
                break
            self._wake.wait(delay)
        try:
            self.flush()
        except Exception:
            log.exception("the last reports failed")

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="vapula-runner-control", daemon=True)
        self._thread.start()

    def close(self, wait: float = SHUTDOWN_REPORT_SECONDS + 5) -> None:
        """Stop the loop; it reports what is unreported for SHUTDOWN_REPORT_SECONDS at most.

        Call it after the runs have been cancelled and cleaned up, so that their
        results are among what is reported. The thread is a daemon: a controller
        that never answers cannot keep the runner from exiting.
        """
        self._closing.set()
        self._wake.set()
        thread = self._thread
        if thread is not None:
            thread.join(wait)
            if thread.is_alive():
                log.warning("the control loop did not stop in time")
