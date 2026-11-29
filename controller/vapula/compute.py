"""The compute router: pool hosts, host choice, the queue and run tickets (docs/compute-offload.md,
"Router", "Choosing a host", "API", "Trust"). Experimental: every route here exists only while
config.json has compute.enabled true; with it off, job_api's table has none of them and a request
for one is answered exactly as any unknown /api/v1 path.

Two kinds of caller, told apart by their token:

- A pool host's runner (config.ComputeRunner, token prefix vaprun_) registers, heartbeats and
  reports results, for its own host and its own runs only. Its token opens these three routes and
  nothing else: anywhere else it is no token at all (401).
- An API client with may_run_compute creates, reads and stops its own runs and reads the pool.

The router is the control plane only. A client's snapshot and output go straight to the runner's
data port, let in by a ticket signed here with that runner's ticket_secret (vapula/run_ticket.py)
over the run request the router approved.

Nothing here runs on a timer. Lost runners and expired queue places are found by `Router.sweep`,
which every compute route runs first, and which a waiting `POST /runs` runs once a second.

Never log or return a ticket_secret. A ticket is returned in two answers only, both to a POST by
the run's own client: the one that creates the run, and POST /runs/ID/ticket, which signs a fresh
ticket that cannot start a run. No ticket is stored, logged or put in any other answer.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import http.client
import io
import ipaddress
import json
import math
import os
import re
import secrets
import socket
import tarfile
import tempfile
import threading
import time
import tomllib
from collections import Counter, deque
from pathlib import Path
from urllib.parse import urlsplit

# The runner's ticket code. deploy.sh ships controller/ only, so the controller cannot import the
# runner package where it runs; run_ticket.py is a copy of runner/vapula_runner/ticket.py, and
# tests/test_compute_router.py fails unless the two files are the same bytes.
from vapula import run_ticket as ticket
from vapula.config import COMPUTE_HIGH_PRESSURE, ApiClient, ComputeRunner
from vapula.gitea import GiteaError
from vapula.http_errors import BadInput
from vapula.store import COMPUTE_ATTEMPT_SECONDS as ATTEMPT_WINDOW_SECONDS
from vapula.store import ComputeLimit

PREFIX = "/api/v1/compute"
RUN_ID = r"[a-z0-9][a-z0-9-]{0,62}"         # the runner's rule (runner/vapula_runner/server.py)
RUNNER_ROUTES = (                           # the only requests a runner token is a token for
    ("POST", re.compile(PREFIX + r"/hosts/register")),
    ("POST", re.compile(PREFIX + r"/hosts/heartbeat")),
    ("POST", re.compile(PREFIX + rf"/runs/({RUN_ID})/result")),
)

HEARTBEAT_FRESH_SECONDS = 15    # spec: a host is chosen only if it heartbeated within this
RUNNER_LOST_SECONDS = 30        # spec: a run whose runner is silent this long has failed
# Give the runner time to list an assigned run before the controller releases its cores.
START_GRACE_SECONDS = ticket.DEFAULT_LIFETIME + 30
MAX_WAIT_SECONDS = 600          # the longest a POST /runs may queue for a host (and hold a thread)
QUEUE_POLL_SECONDS = 1.0        # how often a queued POST /runs looks again and checks its client
QUEUE_GRACE_SECONDS = 10        # a queued run this far past its deadline has no request waiting
LIMIT_RETRY_SECONDS = 60
NO_HOST_RETRY_SECONDS = 30
RUN_LIST_LIMIT = 100
# A fresh ticket is signed for an ended run this long after its end. The runner keeps a finished
# run's state and outputs for its own retain_seconds (default 900), which the router is not told;
# an hour covers that default four times over, and a ticket for a run the runner has forgotten
# opens nothing there (404).
TICKET_AFTER_END_SECONDS = 3600
RUN_RETENTION_SECONDS = 7 * 86400   # longer than hourly/attempt caps and TICKET_AFTER_END_SECONDS
TICKETS_PER_MINUTE = 30         # fresh tickets one client may be signed in any 60 seconds
TICKET_WINDOW_SECONDS = 60
MAX_REQUEST_BYTES = 45000       # the request travels base64url in one header line of about 64 kB
REFERENCE_WAIT = 120
MAX_ARCHIVE_BYTES = 1 << 30
MAX_ARCHIVE_TAR_BYTES = 9 << 30  # payload and tar overhead before the runner applies its own limits
MAX_STATUS_BYTES = 512 << 10
RUNNER_IO_TIMEOUT = 10
MAX_LABELS = 32
MAX_RUNNING_RUNS = 256
MAX_REASON = 500
MAX_TIMINGS = 16
MAX_DATA_URL = 200
EVERY_RUN = 100000              # a limit above any number of live runs

# Why the router failed a run. The first two are provisional: the runner may still hold the run,
# so its own result, when it comes, replaces them.
RUNNER_LOST = "runner lost"
RUN_MISSING = "runner does not have the run"
NO_HOST = "no host free"
NO_FIT = "no host can take the run"
CLIENT_GONE = "client went away while queued"
PROVISIONAL = (RUNNER_LOST, RUN_MISSING)
# Why POST /runs/ID/ticket signed nothing (409, in "reason").
TICKET_QUEUED = "run is queued"
TICKET_NO_HOST = "run never had a host"
TICKET_NO_RUNNER = "host is not a configured pool host"
TICKET_TOO_OLD = "run ended too long ago"

_LABEL = re.compile(r"[a-z0-9][a-z0-9_.-]{0,39}")
_HOST_NAME = re.compile(r"[a-z0-9-]{1,40}")
_RUN_ID = re.compile(RUN_ID)
_REPO_PART = re.compile(r"[A-Za-z0-9_.-]+")
_COMMIT_ID = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})")
_DISK_KEYS = ("warm_bytes", "cache_bytes")
MAX_SLOTS = 64                  # warm slots one heartbeat may list (runner/vapula_runner/warm.py, MAX_REPORTED)
_SLOT_KEY = re.compile(r"[0-9a-f]{32}")         # ticket.slot_key
# The CPU pressure above which a host is given no run, unless config.json sets another
# (compute.high_pressure, or high_pressure in one runner's entry). What is measured: the "some
# avg10" line of the host's /proc/pressure/cpu, the percent of the last ten seconds in which at
# least one task waited for a CPU. It is a share of time from 0 to 100, not a load figure that
# grows with the number of tasks, so it is compared as it is on hosts of any size and is not
# divided by the host's cores. The default is the guess the warm-slot rule used before
# vap-oq6f.32; no pool host has been measured.
HIGH_PRESSURE = COMPUTE_HIGH_PRESSURE
MAX_BUSY_REASON = 200           # of a runner's one line on why its host is busy elsewhere
# Other work of up to this many cores keeps no run off a host: a run of N cores is given to a
# host with N - IDLE_SLACK cores idle. No host is ever wholly idle (its own daemons, the runner
# taking a snapshot), and without the slack a host that gives the pool all its cores could never
# be filled: its last run would always find a tenth of a core missing.
IDLE_SLACK = 0.5
MAX_HOST_CORES = 4096
# A size as the runner reads a request's memory (runner/vapula_runner/server.py, _SIZE).
_SIZE = re.compile(r"([1-9][0-9]*)([bkmg]?)")
_UNITS = {"": 1, "b": 1, "k": 1 << 10, "m": 1 << 20, "g": 1 << 30}


class Refused(Exception):
    """A request the caller may not make; the route answers *status* {"error": message}."""

    def __init__(self, status, message, headers=None, **more):
        super().__init__(message)
        self.status, self.message, self.headers, self.more = status, message, headers or {}, more


# -- input checks

def _object(payload, field, allowed, required=()):
    if not isinstance(payload, dict):
        raise BadInput(field, f"{field} must be a JSON object")
    unknown = sorted(set(payload) - set(allowed))
    if unknown:
        raise BadInput(field, f"{field} has unknown key {unknown[0][:40]!r}")
    for key in required:
        if key not in payload:
            raise BadInput(key, f"{key} is required")
    return payload


def _whole(value, field, low, high):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise BadInput(field, f"{field} must be a whole number from {low} to {high}")
    return value


def _number(value, field, low, high):
    if (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
            or not low <= value <= high):
        raise BadInput(field, f"{field} must be a number from {low} to {high}")
    return value


def _labels(value, field):
    if (not isinstance(value, list) or len(value) > MAX_LABELS
            or any(not isinstance(label, str) or not _LABEL.fullmatch(label) for label in value)):
        raise BadInput(field, f"{field} must be a list of at most {MAX_LABELS} labels "
                              f"(a lower-case letter or digit, then up to 39 of a-z 0-9 _ . -)")
    return sorted(set(value))


def _line(value, field, limit):
    if not isinstance(value, str) or len(value) > limit or not value.isprintable():
        raise BadInput(field, f"{field} must be a printable string of at most {limit} characters")
    return value


def _busy(body):
    """(busy, reason) as a runner's registration or heartbeat says them: whether its host is busy
    with work Vapula did not start, and its one line on why. (None, "") from a runner that does
    not say (one from before vap-oq6f.54), which the router reads as not busy. The reason is the
    runner's own words about its own host, shown with the pool and used for nothing."""
    busy = body.get("busy")
    if busy is not None and not isinstance(busy, bool):
        raise BadInput("busy", "busy must be true or false")
    reason = _line(body.get("busy_reason", ""), "busy_reason", MAX_BUSY_REASON)
    return busy, reason if busy else ""


def _in_use(body):
    """(host_cores, cores_in_use_elsewhere) as a runner's registration or heartbeat says them: all
    the cores of its host, and how many of them work that is not its own runs is using (averaged
    over about thirty seconds, runner/vapula_runner/cores.py). None for each one it does not say:
    a runner from before vap-oq6f.58, one whose kernel does not tell, or one that has only just
    started and has no figure yet. The router then takes every core of the host as idle."""
    cores, used = body.get("host_cores"), body.get("cores_in_use_elsewhere")
    if cores is not None:
        cores = _whole(cores, "host_cores", 1, MAX_HOST_CORES)
    if used is not None:
        used = _number(used, "cores_in_use_elsewhere", 0, MAX_HOST_CORES)
    return cores, used


def data_url(value):
    """*value* as a runner's data URL, or BadInput: http://host:port, nothing more.

    The data port is plain HTTP (runner/README.md). A client uploads its working tree to this
    address, so it must name one host and one port outright: no credentials, no path, query or
    fragment, and not a wildcard or multicast address.
    """
    def bad(why):
        return BadInput("data_url", f"data_url must be http://host:port ({why})")

    if not isinstance(value, str) or not 0 < len(value) <= MAX_DATA_URL or not value.isascii() \
            or not value.isprintable() or any(ch.isspace() or ch == "\\" for ch in value):
        raise bad("a short printable address")
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        raise bad("not a valid address") from None
    if url.scheme != "http":
        raise bad("the scheme must be http")
    if url.username is not None or url.password is not None or "@" in url.netloc:
        raise bad("no credentials")
    if not url.hostname:
        raise bad("no host")
    if port is None or port == 0:
        raise bad("the port must be given")
    if url.path not in ("", "/") or url.query or url.fragment or "?" in value or "#" in value:
        raise bad("no path, query or fragment")
    host = url.hostname
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
        if not re.fullmatch(r"[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?", host):
            raise bad("not a host name") from None
    if address is not None and (address.is_unspecified or address.is_multicast):
        raise bad("not an address a client can reach")
    shown = f"[{host}]" if address is not None and address.version == 6 else host
    return f"http://{shown}:{port}"


# -- host choice

def takes(host, *, cores, labels=(), pinned="", cpus=None, memory=None):
    """Whether *host* could run such a run at all, whatever it is doing now: it carries every
    label (and is *pinned*, when the client named one), gives the pool at least *cores* cores, and
    its runner takes one run of *cpus* cpus (*cores* when not given) and *memory* bytes (None: the
    request names none). A limit its runner did not register (None, or no such key) is no limit.
    """
    if pinned and host["name"] != pinned:
        return False
    if not set(labels) <= set(host["labels"]) or cores > host["cores"]:
        return False
    most = host.get("max_run_cpus")
    if most is not None and (cores if cpus is None else cpus) > most:
        return False
    most = host.get("max_run_memory_bytes")
    return most is None or memory is None or memory <= most


def live(host, now):
    """Whether *host* is one a run can be given now: enabled by the owner, heard from lately, and
    not busy with other work by its runner's own word. A row without that word (a runner from
    before it, vap-oq6f.54) is not busy."""
    return bool(host["enabled"] and now - host["last_heartbeat_at"] <= HEARTBEAT_FRESH_SECONDS
                and not host.get("busy"))


def holds(host, key, busy=()):
    """Whether *host* holds the warm slot *key* with no run on it: its runner takes warm
    requests, its last heartbeat listed the slot as free, and no run the router gave the host
    since is using it (*busy*: the keys of those runs, which a heartbeat may not show yet)."""
    return bool(key) and bool(host.get("warm_slots")) and key not in busy and any(
        slot["key"] == key and slot["free"] for slot in host.get("slots") or ())


def calm(host, high=HIGH_PRESSURE):
    """Whether *host*'s CPU pressure is not above *high*. A host that reports none (a kernel
    without pressure information) is not known to be busy, and counts as calm."""
    return host["pressure"] is None or host["pressure"] <= high


def idle_cores(host, promised=0):
    """The cores idle on the whole of *host*: all its cores, less those in use by work that is not
    the pool's (as its runner measured), less *promised*, the cores of the pool runs the router
    has given it. Never below 0. None when the runner does not say how many cores the host has or
    how many are in use: an older runner, and then nothing is known to be in use.

    The runner takes what its own runs used off its figure, so a pool run is counted once, here,
    for the cores it may use and whether or not it is using them yet."""
    total, used = host.get("host_cores"), host.get("cores_in_use_elsewhere")
    if total is None or used is None:
        return None
    return max(0.0, round(total - used - promised, 2))


def room(host, cores, promised=0):
    """Whether *host* has *cores* cores idle for one more run, within IDLE_SLACK. A host whose
    idle cores are not known has room."""
    idle = idle_cores(host, promised)
    return idle is None or idle + IDLE_SLACK >= cores


def choose_host(hosts, free, *, cores, labels=(), pinned="", now, cpus=None, memory=None, slots=None,
                exclusive=False, running=None, locked=(), key="", busy=None, high=HIGH_PRESSURE, highs=None):
    """The host for a run of *cores* cores needing *labels*, or None (spec, "Choosing a host").

    *hosts* are compute_hosts rows, *free* maps a host's name to its free cores (cores minus
    those promised to running runs) and *slots* maps it to the runs it can still take (its
    runner's max_runs minus its running runs; a host not in it has no such limit). *exclusive*
    says the run takes its whole host (it requires an exclusive label), *running* maps a host's
    name to the runs it holds and *locked* names the hosts holding an exclusive run. In order:
    keep hosts that are enabled, heartbeated within HEARTBEAT_FRESH_SECONDS, do not say they
    are busy with other work, and could take the run at all (`takes`: labels, the pin, and the
    runner's limits for one run); drop those with fewer free cores than asked or no run slot
    left; drop those holding an exclusive run, and for an exclusive run those holding any run;
    drop those without *cores* cores idle on the whole host (`room`: all its cores, less those
    other work is using, less those of the pool runs it has), pinned or not;
    drop those whose CPU pressure is above the threshold (*high*, or the host's own in *highs*,
    which maps a name to one), unless the run is pinned; prefer a host that holds the run's warm
    slot free; then take the lowest CPU pressure (a host that has reported none yet ranks last);
    break ties by most free cores, then by name.

    A host above the threshold is dropped, not ranked last (vap-oq6f.32): when no host is below
    it the answer is None and the run waits, as it does for a full pool, and is not started on a
    host that is already short of CPU. A pinned run is the exception: its client named the host,
    which is how a loaded host is looked into, so the threshold does not keep it out. Being
    disabled or busy with other work does: those are the owner's and the host's own word.

    The idle cores are what keeps a run off a host that other people are using (vap-oq6f.58).
    The pressure does not: it is the time tasks spend waiting for a CPU, and ten threads on twelve
    cores wait for nothing. A pinned run obeys the idle cores too. The rule is there so that a
    run does not slow down work the pool does not own, and naming the host does not make that
    work matter less; a client that wants to look into a loaded host can ask for fewer cores.
    A host whose runner does not say how many cores are in use has all of them idle.

    *key* is the key of the warm slot of the run's tree ("" for a run without `warm`) and *busy*
    maps a host's name to the slot keys its running runs use. The slot is a preference among the
    hosts that fit and nothing else: it never brings in a host a rule above dropped, and a run
    never waits for the host that has its slot while another host fits (it starts cold there).

    A run with `warm` is not given to a host whose runner did not register that it takes one
    (a runner from before warm slots refuses such a request) while some host that is live and
    could take the run did register it: the run waits for that one, as for any busy host. When
    no such host did, the run is placed as any other and that runner refuses it.
    """
    slots, running, busy, highs = slots or {}, running or {}, busy or {}, highs or {}
    able = [host for host in hosts
            if live(host, now)
            and takes(host, cores=cores, labels=labels, pinned=pinned, cpus=cpus, memory=memory)]
    if key and any(host.get("warm_slots") for host in able):
        able = [host for host in able if host.get("warm_slots")]
    fit = [host for host in able
           if free.get(host["name"], 0) >= cores and slots.get(host["name"], 1) >= 1
           and host["name"] not in locked and not (exclusive and running.get(host["name"], 0))
           and room(host, cores, host["cores"] - free[host["name"]])
           and (pinned or calm(host, highs.get(host["name"], high)))]
    if not fit:
        return None
    def rank_idle(host):
        idle = idle_cores(host, host["cores"] - free[host["name"]])
        return (idle is None, -(idle or 0.0))

    return min(fit, key=lambda host: (not holds(host, key, busy.get(host["name"], ())),
                                      *rank_idle(host),
                                      math.inf if host["pressure"] is None else host["pressure"],
                                      -free[host["name"]], host["name"]))


class _BoundedArchive:
    """Keep the file within its reservation, including writes when gzip closes."""

    def __init__(self, file, limit):
        self.file = file
        self.limit = limit

    def write(self, data):
        if self.file.tell() + len(data) > self.limit:
            raise Refused(413, "commit archive is too large")
        return self.file.write(data)


class Router:
    """Host registry, host choice, the queue and tickets, over the Store's compute tables.

    *config* returns the current Config. *clock* gives seconds since the epoch and *pause* sleeps
    a queued request (tests replace both, so no test waits). One lock serialises every decision
    that reads the pool and then writes, so two requests cannot be promised the same cores; no
    database transaction is held across it or across a wait.
    """

    def __init__(self, config, store, *, clock=time.time):
        self.config, self.store, self.clock = config, store, clock
        # Heartbeats older than the router itself say nothing: after a restart every runner gets
        # RUNNER_LOST_SECONDS to be heard from before its runs are called lost.
        self.started = clock()
        # Seconds a ticket signed here lasts. Tests shorten it; the runner refuses a ticket that
        # expires more than its ticket_max_lifetime (600 s) ahead.
        self.ticket_lifetime = ticket.DEFAULT_LIFETIME
        self._reissued = {}     # client name -> when its recent fresh tickets were signed
        self._lock = threading.RLock()
        self._reference_archive_reserved = 0
        self._changed = threading.Condition()
        self.pause = self._pause
        self._prune_requests = {}
        self._prune_results = {}

    def _pause(self, seconds):
        with self._changed:
            self._changed.wait(seconds)

    def _wake(self):
        """Capacity may have changed: let queued requests look again now."""
        with self._changed:
            self._changed.notify_all()

    # -- what every route does first
    def sweep(self):
        """Fail the runs of lost runners and the queued runs nobody waits for any more.

        Called at the start of every compute route and by each queued request while it waits, so
        it needs no thread of its own: a lost runner is noticed by whoever next asks.
        """
        with self._lock:
            now, ended = self.clock(), False
            heard = {host["name"]: host["last_heartbeat_at"] for host in self.store.compute_hosts()}
            for run in self.store.compute_runs(states=("running",), limit=EVERY_RUN):
                if now - max(heard.get(run["host"], 0), self.started) > RUNNER_LOST_SECONDS:
                    ended |= self.store.compute_end_run(run["id"], "failed", failure_reason=RUNNER_LOST,
                                                        clock=self.clock)
            for run in self.store.compute_runs(states=("queued",), limit=EVERY_RUN):
                if run["queue_until"] is not None and now - run["queue_until"] > QUEUE_GRACE_SECONDS:
                    ended |= self.store.compute_end_run(run["id"], "failed", failure_reason=NO_HOST,
                                                        clock=self.clock)
            self.store.compute_prune_runs(RUN_RETENTION_SECONDS, clock=self.clock)
        if ended:
            self._wake()

    # -- the pool
    def _signable(self):
        """Host names that have a runner in the configuration, and so a secret to sign with."""
        return {runner.name: runner for runner in self.config().compute.runners}

    def _exclusive(self, labels):
        """Whether a run requiring *labels* takes its whole host: one of them is in
        compute.exclusive_labels now. Read from the configuration each time, so a label made
        exclusive applies to the runs already there, and one no longer exclusive frees its host."""
        return bool(set(labels) & set(self.config().compute.exclusive_labels))

    def _highs(self):
        """(the pool's CPU pressure threshold, {host name: its own}) from the configuration as it
        is now: compute.high_pressure, and high_pressure of the runners that set one."""
        settings = self.config().compute
        return settings.high_pressure, {runner.name: runner.high_pressure for runner in settings.runners
                                        if runner.high_pressure is not None}

    def _capacity(self, hosts):
        """What each of *hosts* has left: ({name: free cores}, {name: free run slots}, {name: runs},
        {names of hosts holding an exclusive run}, {name: the warm slot keys its runs use}).

        Counted from the router's own record: every run it gave the host that has not ended,
        whether or not it has reached the runner yet. A heartbeat's running_runs is seconds old
        and misses a run still on its way, so it is not what is counted. A host whose runner
        registered no max_runs is not in the slots: it has no such limit.
        """
        promised, running, locked, busy = Counter(), Counter(), set(), {}
        for run in self.store.compute_runs(states=("running",), limit=EVERY_RUN):
            promised[run["host"]] += run["cores"]
            running[run["host"]] += 1
            if run["warm_key"]:
                busy.setdefault(run["host"], set()).add(run["warm_key"])
            if self._exclusive(run["labels"]):
                locked.add(run["host"])
        free = {host["name"]: host["cores"] - promised[host["name"]] for host in hosts}
        slots = {host["name"]: host["max_runs"] - running[host["name"]] for host in hosts
                 if host["max_runs"] is not None}
        return free, slots, running, locked, busy

    def pool(self, key=""):
        """GET /pool. *key*: the warm slot key of a tree the client asks about ("" none); each
        host then says under `slot` whether it holds that slot with no run on it."""
        now, known = self.clock(), self._signable()
        hosts = self.store.compute_hosts()
        free, _, running, locked, busy = self._capacity(hosts)
        high, highs = self._highs()
        return {"hosts": [{"name": host["name"], "labels": host["labels"], "cores": host["cores"],
                           "free_cores": max(free[host["name"]], 0), "memory_mb": host["memory_mb"],
                           "pressure": host["pressure"], "running": running[host["name"]],
                           "exclusive": host["name"] in locked,
                           "max_runs": host["max_runs"], "max_run_cpus": host["max_run_cpus"],
                           "max_run_memory_bytes": host["max_run_memory_bytes"],
                           "enabled": host["enabled"] and host["name"] in known,
                           # Why it is not given runs now, when it is not: the owner's words for
                           # disabling it, its runner's for being busy with other work, and
                           # whether its CPU pressure is above its threshold.
                           "disabled_reason": host["disabled_reason"],
                           "busy": host["busy"], "busy_reason": host["busy_reason"],
                           "high_pressure": highs.get(host["name"], high),
                           "over_pressure": not calm(host, highs.get(host["name"], high)),
                           # ... and how many cores are idle on the whole host: all of them
                           # (host_cores, not the `cores` it gives the pool), less those other
                           # work is using, less those of its pool runs. A run of N cores needs
                           # N - idle_slack of them. null: its runner does not say.
                           "host_cores": host["host_cores"],
                           "cores_in_use_elsewhere": host["cores_in_use_elsewhere"],
                           "idle_cores": idle_cores(host, host["cores"] - free[host["name"]]),
                           "live": now - host["last_heartbeat_at"] <= HEARTBEAT_FRESH_SECONDS,
                           "runner_version": host["runner_version"], "disk": host["disk"],
                           "warm_slots": host["warm_slots"],
                           **({"slot": holds(host, key, busy.get(host["name"], ()))} if key else {})}
                          for host in hosts],
                "exclusive_labels": list(self.config().compute.exclusive_labels),
                "high_pressure": high, "idle_slack": IDLE_SLACK,
                "queue": len(self.store.compute_runs(states=("queued",), limit=EVERY_RUN))}

    def _place(self, run):
        """The host queued *run* may start on now, or None.

        Arrival order: the queued runs that came before it are placed first, on paper, and what
        they would take is not offered to this one. A run that fits nowhere holds nothing back,
        with one exception: an earlier exclusive run that finds no empty host holds one back, the
        live host it could take that has the fewest runs (then by name). The runs behind it are
        not offered that host, so it empties; otherwise a host that always has some run on it
        would never be free for a run that needs it whole. It holds none back while a host it
        could take has no run on it and is only promised, on paper, to a run ahead in the queue:
        the pool has an empty host then, and closing a second one would cost more than it gains.
        """
        now, known = self.clock(), self._signable()
        hosts = [host for host in self.store.compute_hosts() if host["name"] in known]
        free, slots, running, locked, busy = self._capacity(hosts)
        high, highs = self._highs()
        held = set()    # hosts kept for an earlier exclusive run that waits for one to empty
        empty = {host["name"] for host in hosts if not running[host["name"]]}   # before anything on paper

        def choose(wanted):
            return choose_host([host for host in hosts if host["name"] not in held], free,
                               cores=wanted["cores"], labels=wanted["labels"],
                               pinned=wanted["pinned_host"], now=now, cpus=wanted["cpus"],
                               memory=wanted["memory_bytes"], slots=slots,
                               exclusive=self._exclusive(wanted["labels"]), running=running, locked=locked,
                               key=wanted["warm_key"], busy=busy, high=high, highs=highs)

        for other in reversed(self.store.compute_runs(states=("queued",), limit=EVERY_RUN)):
            if other["id"] == run["id"]:
                break
            if other["queue_until"] is not None and other["queue_until"] < now:
                continue  # its wait is over; it is about to be answered "no host"
            taken = choose(other)
            if taken is not None:
                free[taken["name"]] -= other["cores"]
                running[taken["name"]] += 1
                if taken["name"] in slots:
                    slots[taken["name"]] -= 1
                if self._exclusive(other["labels"]):
                    locked.add(taken["name"])
                if other["warm_key"]:
                    busy.setdefault(taken["name"], set()).add(other["warm_key"])
            elif self._exclusive(other["labels"]):
                hold_cap = self.config().compute.exclusive_hold_seconds
                if hold_cap > 0 and (now - other["queued_at"]) <= hold_cap:
                    could = [host for host in hosts if host["name"] not in held and live(host, now)
                             and takes(host, cores=other["cores"], labels=other["labels"],
                                       pinned=other["pinned_host"], cpus=other["cpus"], memory=other["memory_bytes"])]
                    if could and not any(host["name"] in empty for host in could):
                        held.add(min(could, key=lambda host: (running[host["name"]], host["name"]))["name"])
        return choose(run)

    def _unplaceable(self, *, cores, labels, pinned, cpus, memory):
        """Why no host could ever take such a run, or "" when one could.

        Judged against the hosts that are registered, enabled and in compute.runners at this
        moment, whether or not they are heard from, full, busy with other work, short of CPU or
        with their cores in use by other work:
        those are the hosts a run can wait for. A host that registers, is enabled or is given more
        room later is not waited for; the client asks again. Whether the run is exclusive changes
        nothing here: a host that is busy now can be empty later, so an exclusive run waits for it
        like any other.
        """
        known = self._signable()
        hosts = [host for host in self.store.compute_hosts() if host["enabled"] and host["name"] in known]
        if any(takes(host, cores=cores, labels=labels, pinned=pinned, cpus=cpus, memory=memory) for host in hosts):
            return ""
        if not hosts:
            return "no pool host is registered and enabled"
        if pinned:
            hosts = [host for host in hosts if host["name"] == pinned]
            if not hosts:
                return f"{pinned} is not an enabled pool host"
        which = pinned or "no enabled pool host"
        if not any(set(labels) <= set(host["labels"]) for host in hosts):
            return f"{which} {'does not have' if pinned else 'has'} the labels {', '.join(labels)}"
        return (f"{which} {'does not take' if pinned else 'with those labels takes'} a run of this size "
                f"(request.cpus is above its cores or its limit for one run, or request.memory is above its limit)")

    # -- runner side
    def register(self, runner, payload):
        body = _object(payload, "body", ("name", "labels", "cores", "memory_mb", "version", "data_url",
                                         "max_runs", "max_run_cpus", "max_run_memory_bytes", "warm_slots",
                                         "busy", "busy_reason", "host_cores", "cores_in_use_elsewhere"),
                       ("labels", "cores", "memory_mb", "version", "data_url"))
        if body.get("name", runner.name) != runner.name:
            raise Refused(403, "a runner registers only the host its token was minted for")
        facts = {"labels": _labels(body["labels"], "labels"), "cores": _whole(body["cores"], "cores", 1, 4096),
                 "memory_mb": _whole(body["memory_mb"], "memory_mb", 0, 2 ** 40),
                 "runner_version": _line(body["version"], "version", 64), "data_url": data_url(body["data_url"])}
        # What the runner takes. A runner from before these says none of them: no limit is known,
        # and the host is chosen by its cores alone, as it was.
        if body.get("max_runs") is not None:
            facts["max_runs"] = _whole(body["max_runs"], "max_runs", 1, 4096)
        if body.get("max_run_cpus") is not None:
            facts["max_run_cpus"] = _number(body["max_run_cpus"], "max_run_cpus", 0.01, 4096)
        if body.get("max_run_memory_bytes") is not None:
            facts["max_run_memory_bytes"] = _whole(body["max_run_memory_bytes"], "max_run_memory_bytes", 1, 2 ** 62)
        # Whether it takes a request with `warm`. A runner from before warm slots does not say,
        # and is sent such a request only when no host says it does.
        if body.get("warm_slots") is not None:
            if not isinstance(body["warm_slots"], bool):
                raise BadInput("warm_slots", "warm_slots must be true or false")
            facts["warm_slots"] = body["warm_slots"]
        facts["busy"], facts["busy_reason"] = _busy(body)
        facts["host_cores"], facts["cores_in_use_elsewhere"] = _in_use(body)
        with self._lock:
            self.store.compute_register_host(runner.name, clock=self.clock, **facts)
            host = self.store.compute_host(runner.name)
        self._wake()
        return {"name": runner.name, "enabled": host["enabled"], "data_url": host["data_url"],
                "heartbeat_seconds": HEARTBEAT_FRESH_SECONDS // 3}

    def heartbeat(self, runner, payload):
        body = _object(payload, "body", ("pressure", "running_runs", "disk", "slots", "busy", "busy_reason",
                                         "host_cores", "cores_in_use_elsewhere", "prune_result"),
                       ("pressure", "running_runs"))
        busy, busy_reason = _busy(body)
        host_cores, in_use = _in_use(body)
        pressure = None if body["pressure"] is None else _number(body["pressure"], "pressure", 0, 1000)
        listed = body["running_runs"]
        if (not isinstance(listed, list) or len(listed) > MAX_RUNNING_RUNS
                or any(not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id) for run_id in listed)):
            raise BadInput("running_runs", f"running_runs must be a list of at most {MAX_RUNNING_RUNS} run ids")
        disk = None
        if body.get("disk") is not None:
            disk = {key: _whole(value, f"disk.{key}", 0, 2 ** 62)
                    for key, value in _object(body["disk"], "disk", _DISK_KEYS).items()}
        # The warm slots the runner holds: what it says of itself, kept with its own row and
        # read for its own host only. Nothing in it names another host or a run.
        slots = None
        if body.get("slots") is not None:
            said, slots = body["slots"], {}
            if not isinstance(said, list) or len(said) > MAX_SLOTS:
                raise BadInput("slots", f"slots must be a list of at most {MAX_SLOTS} warm slots")
            for slot in said:
                slot = _object(slot, "slots", ("key", "free"), ("key", "free"))
                if (not isinstance(slot["key"], str) or not _SLOT_KEY.fullmatch(slot["key"])
                        or not isinstance(slot["free"], bool) or slot["key"] in slots):
                    raise BadInput("slots", "a slot is {\"key\": 32 hex digits, \"free\": true or false}, "
                                            "each key once")
                slots[slot["key"]] = slot["free"]
            slots = [{"key": key, "free": slots[key]} for key in sorted(slots)]
        listed, stop, ended = set(listed), [], False
        with self._lock:
            if not self.store.compute_heartbeat(runner.name, pressure=pressure, running_runs=sorted(listed),
                                                disk=disk, slots=slots, busy=busy, busy_reason=busy_reason,
                                                host_cores=host_cores, cores_in_use_elsewhere=in_use,
                                                clock=self.clock):
                raise Refused(409, "this host is not registered; register first")
            now = self.clock()
            mine = [run for run in self.store.compute_runs(states=("running",), limit=EVERY_RUN)
                    if run["host"] == runner.name]
            for run in mine:
                if run["id"] in listed:
                    if run["stop_requested_at"] is not None:
                        stop.append(run["id"])
                elif run["stop_requested_at"] is not None:  # stopped before it reached the runner
                    ended |= self.store.compute_end_run(run["id"], "cancelled", clock=self.clock)
                elif now - run["started_at"] > START_GRACE_SECONDS:
                    ended |= self.store.compute_end_run(run["id"], "failed", failure_reason=RUN_MISSING,
                                                        clock=self.clock)
            # The runner can list a run after the controller has already ended it.
            for run_id in listed - {run["id"] for run in mine}:
                run = self.store.compute_run(run_id)
                if run is not None and run["host"] == runner.name and run["state"] in ("cancelled", "failed"):
                    stop.append(run_id)
            prune_res = body.get("prune_result")
            if isinstance(prune_res, dict) and isinstance(prune_res.get("id"), str):
                self._prune_results[runner.name] = prune_res
                pending = self._prune_requests.get(runner.name)
                if pending is not None and pending["id"] == prune_res["id"]:
                    self._prune_requests.pop(runner.name, None)
            pending_prune = self._prune_requests.get(runner.name)
        self._wake()
        answer = {"stop": sorted(stop)}
        if pending_prune is not None:
            answer["prune"] = {"id": pending_prune["id"], "all": pending_prune["all"]}
        return answer

    def request_prune(self, host=None, *, all_volumes=False):
        """Queue an on-demand prune on *host* (or every registered host); delivered on next heartbeat."""
        if host is not None:
            if not isinstance(host, str) or not _HOST_NAME.fullmatch(host):
                raise BadInput("host", "host must be a pool host's name")
            if self.store.compute_host(host) is None:
                raise Refused(404, f"no such pool host: {host}")
            targets = [host]
        else:
            targets = [row["name"] for row in self.store.compute_hosts()]
        queued = []
        with self._lock:
            for name in targets:
                pid = secrets.token_hex(6)
                entry = {"id": pid, "all": bool(all_volumes), "requested_at": self.clock()}
                self._prune_requests[name] = entry
                queued.append({"host": name, "id": pid, "all": entry["all"]})
        return {"queued": queued}

    def result(self, runner, run_id, payload):
        body = _object(payload, "body", ("state", "exit_status", "reason", "timings"), ("state",))
        state = body["state"]
        if state not in ("finished", "failed", "cancelled"):
            raise BadInput("state", "state must be finished, failed or cancelled")
        exit_status = None
        if state == "finished":
            if "exit_status" not in body:
                raise BadInput("exit_status", "a finished run needs its exit_status")
            exit_status = _whole(body["exit_status"], "exit_status", 0, 255)
        elif body.get("exit_status") is not None:
            raise BadInput("exit_status", "exit_status goes with state finished")
        reason = _line(body.get("reason", ""), "reason", MAX_REASON)
        if state == "failed" and not reason:
            raise BadInput("reason", "a failed run needs its reason")
        timings = _object(body.get("timings", {}), "timings", body.get("timings", {}))
        if len(timings) > MAX_TIMINGS or any(len(name) > 40 or not name.isprintable() for name in timings):
            raise BadInput("timings", f"timings must have at most {MAX_TIMINGS} short names")
        timings = {name: _number(value, f"timings.{name}", 0, 10 ** 12) for name, value in timings.items()}
        with self._lock:
            run = self.store.compute_run(run_id)
            # Another host's run, a run still queued and an unknown id all read the same.
            if run is None or run["host"] != runner.name:
                raise Refused(404, "no such run")
            recorded = self.store.compute_end_run(run_id, state, exit_status=exit_status,
                                                  failure_reason=reason if state == "failed" else "",
                                                  timings=timings, replace_failures=PROVISIONAL, clock=self.clock)
            run = self.store.compute_run(run_id)
        self._wake()
        return {"recorded": recorded, "state": run["state"]}

    # -- client side
    def view(self, run, hosts=None):
        """A run as its own client sees it. Never a ticket."""
        host = None
        if run["host"]:
            host = self.store.compute_host(run["host"]) if hosts is None else hosts.get(run["host"])
        found = {"id": run["id"], "state": run["state"], "host": run["host"],
                 "data_url": host["data_url"] if host else "", "command": run["command"],
                 "requires": run["labels"], "cores": run["cores"], "pinned_host": run["pinned_host"],
                 "repo": run["repo_hint"], "queued_at": run["queued_at"], "started_at": run["started_at"],
                 "finished_at": run["finished_at"], "exit_status": run["exit_status"],
                 "failure_reason": run["failure_reason"], "stop_requested": run["stop_requested_at"] is not None,
                 "timings": run["timings"]}
        if run["state"] == "queued":
            pos = self.store.compute_queue_position(run["id"])
            if pos is not None:
                found["queue_position"] = pos
        return found

    def owned(self, client, run_id):
        """The client's own run, or None: another client's run reads as missing."""
        run = self.store.compute_run(run_id)
        return run if run is not None and run["client"] == client.name else None

    def runs(self, client, limit):
        hosts = {host["name"]: host for host in self.store.compute_hosts()}
        return [self.view(run, hosts) for run in self.store.compute_runs(client=client.name, limit=limit)]

    def approve(self, client, payload):
        """Check a POST /runs body against what *client* may ask for: (request, labels, wait,
        pinned host, repository hint, cores, cpus, memory in bytes or None, warm slot key).
        Nothing is chosen or stored before this passes.

        The request is approved as it stands and signed as it stands: no default is filled in,
        since the runner refuses a request that differs by one byte from the one signed. What
        the router does not rely on (workdir, timeout, network, caches, outputs, detach) is left
        to the runner's own checks, which hold beneath every ticket. A memory that reads as a
        size is used in host choice; one that does not is the runner's to refuse. The same holds
        for `warm`: with a repository and a tree that are text, the key of the tree's slot is
        computed as the runner will compute it, from this client's name as the ticket will carry
        it; any other `warm` gives no key and is the runner's to refuse.
        """
        body = _object(payload, "body", ("request", "requires", "wait", "host", "repo", "continue"), ("request",))
        request = body["request"]
        if not isinstance(request, dict):
            raise BadInput("request", "request must be a JSON object")
        try:
            encoded = ticket.canonical_request(request)
        except ValueError as exc:
            raise BadInput("request", str(exc)) from None
        if len(encoded) > MAX_REQUEST_BYTES:
            raise BadInput("request", f"request must be at most {MAX_REQUEST_BYTES} bytes")
        command = request.get("command")
        if (not isinstance(command, list) or not command
                or any(not isinstance(part, str) for part in command)):
            raise BadInput("request.command", "request.command must be a non-empty list of strings")
        if "cpus" not in request:
            # The runner's default is not known here, and the client's cores cap must hold.
            raise BadInput("request.cpus", "request.cpus is required: the router counts a run's cores")
        cpus = _number(request["cpus"], "request.cpus", 0.01, 4096)
        cores = math.ceil(cpus)
        size = _SIZE.fullmatch(request["memory"]) if isinstance(request.get("memory"), str) else None
        memory = int(size.group(1)) * _UNITS[size.group(2)] if size else None
        labels = _labels(body.get("requires", []), "requires")
        wait = _number(body.get("wait", 0), "wait", 0, MAX_WAIT_SECONDS)
        pinned = body.get("host", "")
        if not isinstance(pinned, str) or (pinned and not _HOST_NAME.fullmatch(pinned)):
            raise BadInput("host", "host must be a pool host's name")
        repo = _line(body.get("repo", ""), "repo", 200)
        if "image" in request:
            image = request["image"]
            if not isinstance(image, str) or image not in self.config().compute.images:
                raise Refused(403, "request.image is not on the controller's image allowlist (compute.images)")
        if cores > client.max_compute_cores:
            raise Refused(403, f"request.cpus is above this client's max_compute_cores "
                               f"({client.max_compute_cores})")
        if self._exclusive(labels) and not client.may_require_exclusive:
            raise Refused(403, "exclusive labels require may_require_exclusive")
        return request, labels, wait, pinned, repo, cores, cpus, memory, self.slot_key(client, request.get("warm"))

    @staticmethod
    def slot_key(client, warm):
        """The key of the warm slot a run of *client* with the request's `warm` object *warm*
        has on any runner, or "" when there is none to name."""
        if isinstance(warm, dict) and isinstance(warm.get("repo"), str) and isinstance(warm.get("tree"), str) \
                and warm["repo"] and warm["tree"]:
            return ticket.slot_key(client.name, warm["repo"], warm["tree"])
        return ""

    def create(self, client, payload, connected=None):
        """POST /runs: (status, body, headers). 201 with host, data URL and ticket; else why not.

        The request's own thread waits for a host, as wait_for_job's does: it sleeps between
        looks, holds no transaction and no lock while asleep, for at most MAX_WAIT_SECONDS. Each
        waiting request is one of its client's live runs, so max_compute_runs bounds how many
        threads a client can hold. *connected*() says whether the client is still there.
        """
        approved = self.approve(client, payload)
        cont = _line(payload.get("continue", ""), "continue", 64) if isinstance(payload, dict) else ""
        run_id, deadline = self._enqueue(client, approved, cont)
        status, body, headers = self._assign(run_id, deadline, connected)
        if status == 201:
            expires = int(self.clock()) + self.ticket_lifetime
            request, _, _, _, repo, *_ = approved
            body.update(ticket=self._start_ticket(client, run_id, body["host"], expires, request, repo),
                        ticket_expires=expires)
        return status, body, headers

    def _enqueue(self, client, approved, cont=""):
        request, labels, wait, pinned, repo, cores, cpus, memory, key = approved
        queued_at = None
        if cont:
            prev = self.owned(client, cont)
            if prev is not None and prev["state"] == "failed" and prev["failure_reason"] == NO_HOST \
                    and prev["started_at"] is None:
                queued_at = prev["queued_at"]
        deadline = self.clock() + wait
        try:
            run_id = self.store.compute_create_run(
                client.name, request["command"], cores=cores, labels=labels, repo_hint=repo,
                max_concurrent=client.max_compute_runs, max_per_hour=client.max_compute_runs_per_hour,
                queue_until=deadline, pinned_host=pinned, cpus=cpus, memory_bytes=memory, warm_key=key,
                queued_at=queued_at, clock=self.clock)
        except ComputeLimit as exc:
            if exc.limit == "attempts":
                # Not a cap the owner sets: what keeps a client that asks in a loop from filling
                # the table with runs that never had a host, now that those are not in its hour.
                raise Refused(429, f"this client has had {exc.cap} requests end without a host within "
                                   f"{ATTEMPT_WINDOW_SECONDS} seconds; ask less often",
                              {"Retry-After": str(LIMIT_RETRY_SECONDS)}, limit=exc.limit) from None
            which = {"concurrent": "max_compute_runs", "hourly": "max_compute_runs_per_hour"}[exc.limit]
            raise Refused(429, f"this client is at its {exc.limit} run limit ({which} {exc.cap})",
                          {"Retry-After": str(LIMIT_RETRY_SECONDS)}, limit=exc.limit) from None
        return run_id, deadline

    def _assign(self, run_id, deadline, connected=None):
        # A run no host could ever take is answered now: waiting would not find it a host.
        run = self.store.compute_run(run_id)
        why = self._unplaceable(cores=run["cores"], labels=run["labels"], pinned=run["pinned_host"],
                                cpus=run["cpus"], memory=run["memory_bytes"])
        if why:
            self.store.compute_end_run(run_id, "failed", failure_reason=NO_FIT, clock=self.clock)
            self._wake()
            return 503, {"error": why, "reason": NO_FIT, "run": self.view(self.store.compute_run(run_id))}, {}
        last_pos = None
        try:
            host, last_pos = self._queue(run_id, deadline, connected)
        except BaseException:
            self.store.compute_end_run(run_id, "cancelled", clock=self.clock)
            self._wake()
            raise
        run = self.store.compute_run(run_id)
        if host is None:
            self._wake()
            if run["state"] == "cancelled":
                return 409, {"error": "the run was stopped while it was queued", "run": self.view(run)}, {}
            body = {"error": "no host was free within the wait", "reason": NO_HOST, "run": self.view(run)}
            if last_pos is not None:
                body["queue_position"] = last_pos
            return 503, body, {"Retry-After": str(NO_HOST_RETRY_SECONDS)}
        return 201, {"run": self.view(run), "host": host["name"], "data_url": host["data_url"]}, {}

    def _start_ticket(self, client, run_id, host, expires, request, repo):
        return ticket.sign(self._signable()[host].ticket_secret, run_id, client.name, expires,
                           ticket.canonical_request(request), repo=repo)

    def submit_reference(self, client, payload, gitea):
        body = _object(payload, "body", ("repository", "commit", "command"),
                       ("repository", "commit", "command"))
        repo = _line(body["repository"], "repository", 200)
        parts = repo.split("/")
        if len(parts) != 2 or any(not _REPO_PART.fullmatch(part) or part in (".", "..") for part in parts):
            raise BadInput("repository", "repository must be owner/name")
        if not client.may_use_repo(repo):
            raise Refused(403, "repository is outside this client's scope")
        commit = body["commit"]
        if not isinstance(commit, str) or not _COMMIT_ID.fullmatch(commit):
            raise BadInput("commit", "commit must be a full Git commit ID (40 or 64 hexadecimal characters)")
        request = {"command": body["command"], "cpus": 1, "detach": True, "workdir": parts[1]}
        approved = self.approve(client, {"request": request, "repo": repo, "wait": REFERENCE_WAIT})
        # Reserve before enqueueing so the caller gets an immediate refusal and no run is created.
        with self._lock:
            budget = self.config().compute.reference_archive_budget_bytes
            reservation = min(MAX_ARCHIVE_BYTES, budget)
            if self._reference_archive_reserved + reservation > budget:
                raise Refused(429, "the controller's reference archive budget is busy",
                              {"Retry-After": str(LIMIT_RETRY_SECONDS)}, limit="reference_archive_budget")
            self._reference_archive_reserved += reservation
        try:
            run_id, deadline = self._enqueue(client, approved)
            try:
                worker = threading.Thread(target=self._dispatch_reference, name=f"vapula-compute-{run_id}",
                                          daemon=True,
                                          args=(client, run_id, deadline, repo, commit.lower(), request,
                                                gitea, reservation))
                worker.start()
            except RuntimeError:
                self._reference_failed(run_id, "could not start the reference run dispatcher")
                raise Refused(503, "could not start the reference run dispatcher") from None
        except BaseException:
            self._release_reference_archive(reservation)
            raise
        return {"run_id": run_id}

    def _release_reference_archive(self, reservation):
        with self._lock:
            self._reference_archive_reserved -= reservation

    def _dispatch_reference(self, client, run_id, deadline, repo, commit, request, gitea, reservation):
        try:
            status, host, _ = self._assign(run_id, deadline)
            if status != 201:
                return
            expires = int(self.clock()) + self.ticket_lifetime
            with tempfile.TemporaryFile() as archive:
                with gitea.open_commit_archive(repo, commit) as source:
                    request["workdir"] = self._prepare_archive(source, archive, repo_name=request["workdir"],
                                                               commit=commit, expires=expires, limit=reservation)
                size = archive.tell()
                archive.seek(0)
                with self._lock:
                    run = self.store.compute_run(run_id)
                    if run["state"] != "running" or run["stop_requested_at"] is not None:
                        return
                    if self.clock() >= expires:
                        raise Refused(502, "commit archive did not arrive before the start ticket expired")
                    signed = self._start_ticket(client, run_id, host["host"], expires, request, repo)
                self._upload_reference(host["data_url"], run_id, signed, request, archive, size, expires)
        except Refused as exc:
            self._reference_failed(run_id, exc.message)
        except GiteaError as exc:
            self._reference_failed(run_id, f"could not fetch the commit archive (Gitea status {exc.status})")
        except (OSError, ValueError, tarfile.TarError, EOFError, http.client.HTTPException):
            self._reference_failed(run_id, "could not prepare the commit archive")
        except Exception:  # a background failure must release the recorded run
            self._reference_failed(run_id, "could not dispatch the reference run")
        finally:
            self._release_reference_archive(reservation)

    def _prepare_archive(self, source, destination, *, repo_name, commit, expires, limit=MAX_ARCHIVE_BYTES):
        """Verify the Git commit and strip its global PAX metadata, which the runner rejects."""
        with gzip.GzipFile(fileobj=source) as incoming:
            # The global commit comment and the root directory fit in the first few tar blocks.
            # Parse only a bounded prefix. The runner validates every member at extraction.
            prefix = incoming.read(1 << 16)
            with tarfile.open(fileobj=io.BytesIO(prefix), mode="r:") as tar:
                root = tar.next()
                if tar.pax_headers != {"comment": commit}:
                    raise Refused(502, "commit archive does not match the requested commit")
            name = root.name.rstrip("/") if root and root.isdir() else ""
            if name.lower() != repo_name.lower() or not name.isascii():
                raise Refused(502, "commit archive has no repository directory")

            chunk = prefix[root.offset:]
            size = len(prefix) - len(chunk)
            with gzip.GzipFile(fileobj=_BoundedArchive(destination, limit), mode="wb", compresslevel=1) as outgoing:
                while chunk:
                    size += len(chunk)
                    if size > MAX_ARCHIVE_TAR_BYTES:
                        raise Refused(413, "commit archive is too large")
                    if self.clock() >= expires:
                        raise Refused(502, "commit archive did not arrive before the start ticket expired")
                    outgoing.write(chunk)
                    chunk = incoming.read1(1 << 16)
        return name

    def _reference_failed(self, run_id, reason):
        with self._lock:
            run = self.store.compute_run(run_id)
            if run["stop_requested_at"] is not None:
                self.store.compute_end_run(run_id, "cancelled", clock=self.clock)
            else:
                self.store.compute_end_run(run_id, "failed", failure_reason=reason, clock=self.clock)
        self._wake()

    @staticmethod
    def _runner_connection(url):
        address = urlsplit(url)
        return http.client.HTTPConnection(address.hostname, address.port, timeout=RUNNER_IO_TIMEOUT)

    def _upload_reference(self, url, run_id, signed, request, archive, size, expires):
        headers = {"Authorization": f"Vapula-Ticket {signed}", "Content-Length": str(size),
                   "Content-Type": "application/gzip",
                   "Vapula-Run": base64.urlsafe_b64encode(ticket.canonical_request(request)).rstrip(b"=").decode()}
        deadline = time.monotonic() + (expires - self.clock())

        def upload_timeout():
            remaining = min(expires - self.clock(), deadline - time.monotonic())
            if remaining <= 0:
                raise Refused(502, "commit archive upload exceeded the start ticket deadline")
            return min(remaining, RUNNER_IO_TIMEOUT)

        connection = self._runner_connection(url)
        try:
            connection.timeout = upload_timeout()
            try:
                connection.connect()
            except (OSError, http.client.HTTPException):
                upload_timeout()
                raise Refused(502, "could not connect to the runner") from None

            sent = False
            try:
                connection.sock.settimeout(upload_timeout())
                # Send the body separately to apply the remaining budget before each write.
                connection.request("POST", f"/v1/runs/{run_id}", headers=headers)
                while chunk := archive.read(1 << 16):
                    connection.sock.settimeout(upload_timeout())
                    connection.send(chunk)
                sent = True
            except OSError:
                # An early refusal can close the write side while its response is still readable.
                pass

            try:
                connection.sock.settimeout(RUNNER_IO_TIMEOUT if sent else upload_timeout())
                with connection.getresponse() as response:
                    if 400 <= response.status < 500:
                        raise self._runner_upload_refusal(response)
                    if sent and response.status != 202:
                        raise Refused(502, f"runner refused the commit archive (HTTP {response.status})")
            except (OSError, http.client.HTTPException):
                if not sent:
                    upload_timeout()
                # Without a response the runner may already have accepted the upload.
                # Its result or the heartbeat's missing-run check will settle the reservation.
        finally:
            connection.close()

    @staticmethod
    def _runner_upload_refusal(response):
        message = f"runner refused the commit archive (HTTP {response.status})"
        try:
            body = json.loads(response.read(4096))
        except (OSError, ValueError, RecursionError, http.client.HTTPException):
            body = None
        detail = body.get("error") if isinstance(body, dict) else None
        if isinstance(detail, str) and detail.isprintable():
            message = f"{message}: {detail}"[:MAX_REASON]
        return Refused(response.status, message)

    def output_tail_fields(self, client, run_id):
        missing = {"output_tail": None}
        try:
            issued = self.reissue(client, run_id)
            if issued is None:
                return missing
            connection = self._runner_connection(issued["data_url"])
            try:
                connection.request("GET", f"/v1/runs/{run_id}",
                                   headers={"Authorization": f"Vapula-Ticket {issued['ticket']}"})
                with connection.getresponse() as response:
                    if response.status != 200:
                        return missing
                    raw = response.read(MAX_STATUS_BYTES + 1)
                    if len(raw) > MAX_STATUS_BYTES:
                        return missing
                    status = json.loads(raw)
                    tail = status.get("output_tail") if isinstance(status, dict) else None
                    return {"output_tail": tail} if isinstance(tail, str) else missing
            finally:
                connection.close()
        except Refused as exc:
            if exc.status == 429:
                return {**missing, "output_tail_unavailable": "rate limited"}
            return missing
        except (OSError, ValueError, http.client.HTTPException):
            return missing

    def reissue(self, client, run_id):
        """POST /runs/ID/ticket: a fresh ticket for the client's own run, or None for a run not
        its own. Refused (409, with a reason) when there is nothing to sign for or with.

        The ticket is signed without a run request, so the runner takes it for status, outputs
        and cancel and never for a start. It is signed for a run that has a host whose runner is
        still in the configuration: while it runs, and for TICKET_AFTER_END_SECONDS after it
        ended, however it ended (a run the router failed as "runner lost" may still be at its
        runner). Each client is held to TICKETS_PER_MINUTE; the count is kept in memory only.
        """
        with self._lock:
            run = self.owned(client, run_id)
            if run is None:
                return None
            now = self.clock()
            if run["state"] == "queued":
                raise Refused(409, "the run is queued: it has no host yet", reason=TICKET_QUEUED)
            if not run["host"]:
                raise Refused(409, "the run ended without ever having a host", reason=TICKET_NO_HOST)
            runner, host = self._signable().get(run["host"]), self.store.compute_host(run["host"])
            if runner is None or host is None:
                raise Refused(409, "the run's host is no longer a pool host of this controller",
                              reason=TICKET_NO_RUNNER)
            if run["finished_at"] is not None and now - run["finished_at"] > TICKET_AFTER_END_SECONDS:
                raise Refused(409, f"the run ended more than {TICKET_AFTER_END_SECONDS} seconds ago; its "
                                   f"runner no longer keeps it", reason=TICKET_TOO_OLD)
            recent = self._reissued.setdefault(client.name, deque())
            while recent and now - recent[0] >= TICKET_WINDOW_SECONDS:
                recent.popleft()
            if len(recent) >= TICKETS_PER_MINUTE:
                again = max(1, math.ceil(TICKET_WINDOW_SECONDS - (now - recent[0])))
                raise Refused(429, f"this client has been given {TICKETS_PER_MINUTE} fresh tickets within "
                                   f"{TICKET_WINDOW_SECONDS} seconds", {"Retry-After": str(again)},
                              limit="tickets")
            recent.append(now)
            expires = int(now) + self.ticket_lifetime
            signed = ticket.sign(runner.ticket_secret, run_id, client.name, expires)
        return {"id": run_id, "state": run["state"], "host": run["host"], "data_url": host["data_url"],
                "ticket": signed, "ticket_expires": expires}

    def _queue(self, run_id, deadline, connected):
        """Wait until queued *run_id* has a host and start it there: (host, None), or
        (None, last_queue_position) when the run ended first."""
        while True:
            with self._lock:
                self.sweep()
                run = self.store.compute_run(run_id)
                if run["state"] != "queued":
                    return None, None
                host = self._place(run)
                if host is not None and self.store.compute_start_run(run_id, host["name"], clock=self.clock):
                    return host, None
            left = deadline - self.clock()
            if left <= 0:
                pos = self.store.compute_queue_position(run_id)
                self.store.compute_end_run(run_id, "failed", failure_reason=NO_HOST, clock=self.clock)
                return None, pos
            if connected is not None and not connected():
                self.store.compute_end_run(run_id, "cancelled", failure_reason=CLIENT_GONE, clock=self.clock)
                return None, None
            self.pause(min(left, QUEUE_POLL_SECONDS))

    def stop(self, client, run_id):
        """Stop the client's own run: a queued one ends now; a running one is flagged, and its
        runner is told on its next heartbeat and reports the end. None for a run not its own."""
        with self._lock:
            run = self.owned(client, run_id)
            if run is None:
                return None
            if run["state"] == "queued":
                self.store.compute_end_run(run_id, "cancelled", clock=self.clock)
            elif run["state"] == "running":
                self.store.compute_request_stop(run_id, clock=self.clock)
            run = self.store.compute_run(run_id)
        self._wake()
        return self.view(run)

    # --- Controller verify offload (vap-oq6f.15) --------------------------------------

    class _VerifyClient:
        name = "vapula-verify"
        max_compute_cores = 64
        max_compute_runs = 32
        max_compute_runs_per_hour = 1000

    VERIFY_CLIENT = _VerifyClient()
    VERIFY_MAX_FRAME = 1 << 20

    def _verify_spec(self, snapshot: Path, cfg) -> tuple[str, int, list[str], int | None] | None:
        """Pick allowlisted image, CPU count, required labels, and optional timeout for *snapshot*."""
        allowed = list(cfg.images)
        if not allowed:
            return None
        image = None
        cpus = 4
        requires: list[str] = []
        toml_timeout: int | None = None
        run_toml = snapshot / ".vapula" / "run.toml"
        if run_toml.is_file():
            try:
                parsed = tomllib.loads(run_toml.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                parsed = {}
            if isinstance(parsed, dict):
                cand = parsed.get("image")
                if isinstance(cand, str) and cand in allowed:
                    image = cand
                raw_requires = parsed.get("requires")
                if isinstance(raw_requires, list):
                    requires = [r.strip() for r in raw_requires if isinstance(r, str) and r.strip()]
                raw_cpus = parsed.get("cpus")
                if isinstance(raw_cpus, int) and not isinstance(raw_cpus, bool) and 1 <= raw_cpus <= 64:
                    cpus = raw_cpus
                raw_timeout = parsed.get("timeout")
                if isinstance(raw_timeout, int) and not isinstance(raw_timeout, bool) and 60 <= raw_timeout <= 3600:
                    toml_timeout = raw_timeout
        if image is None and requires:
            for label in requires:
                candidate_image = f"run-{label}:local"
                if candidate_image in allowed:
                    image = candidate_image
                    break
        if image is None:
            if "run-python:local" in allowed:
                image = "run-python:local"
            else:
                image = allowed[0]
        return image, cpus, requires, toml_timeout

    def _verify_image_and_cpus(self, snapshot: Path, cfg) -> tuple[str, int] | None:
        """Pick an allowlisted image and CPU count for verifying *snapshot*, or None."""
        spec = self._verify_spec(snapshot, cfg)
        if spec is None:
            return None
        return spec[0], spec[1]

    @staticmethod
    def _tar_snapshot(snapshot: Path, destination, *, limit: int = MAX_ARCHIVE_BYTES) -> int:
        """Pack *snapshot* into a gzip tar file at *destination*; raise Refused if it exceeds *limit*."""
        bounded = _BoundedArchive(destination, limit)
        with tarfile.open(fileobj=bounded, mode="w|gz", format=tarfile.PAX_FORMAT) as archive:
            for item in sorted(snapshot.iterdir()):
                archive.add(item, arcname=item.name, recursive=True)
        destination.flush()
        size = destination.tell()
        destination.seek(0)
        return size

    def _stream_verify(self, url, run_id, signed, request, archive, size, expires, *,
                       timeout_seconds: float, output_limit: int) -> tuple[bytes, bool, dict] | None:
        """Upload *archive* and read the runner's 5-byte framed stream; return (output, truncated, final) or None."""
        headers = {"Authorization": f"Vapula-Ticket {signed}", "Content-Length": str(size),
                   "Content-Type": "application/gzip",
                   "Vapula-Run": base64.urlsafe_b64encode(ticket.canonical_request(request)).rstrip(b"=").decode()}
        connection = self._runner_connection(url)
        try:
            connection.timeout = min(RUNNER_IO_TIMEOUT, max(1.0, expires - self.clock()))
            connection.connect()
            connection.request("POST", f"/v1/runs/{run_id}", headers=headers)
            while chunk := archive.read(1 << 16):
                connection.send(chunk)
            connection.sock.settimeout(max(RUNNER_IO_TIMEOUT, float(timeout_seconds) + 30.0))
            with connection.getresponse() as response:
                if response.status != 200:
                    return None
                buf = bytearray()
                truncated = False

                def exactly(count):
                    data = response.read(count) if count else b""
                    if len(data) != count:
                        raise EOFError("stream ended before final frame")
                    return data

                while True:
                    head = exactly(5)
                    kind, frame_size = head[:1], int.from_bytes(head[1:], "big")
                    if frame_size > self.VERIFY_MAX_FRAME or kind not in (b"O", b"K", b"X", b"E"):
                        return None
                    payload = exactly(frame_size)
                    if kind == b"O":
                        room = output_limit - len(buf)
                        if room > 0:
                            buf.extend(payload[:room])
                        if len(payload) > room:
                            truncated = True
                    elif kind == b"K":
                        continue
                    elif kind == b"E":
                        return None
                    else:  # b"X"
                        final = json.loads(payload)
                        if not isinstance(final, dict):
                            return None
                        return bytes(buf), truncated, final
        except (OSError, ValueError, EOFError, socket.timeout, http.client.HTTPException):
            return None
        finally:
            connection.close()

    def verify_snapshot(self, snapshot: Path, command: str, *, timeout_seconds: float,
                        output_limit: int = 1048576, output_digest=None):
        """Run a clean, network-isolated verification on a free pool host, or return None to fall back locally."""
        cfg = self.config().compute
        if not cfg.enabled:
            return None
        spec = self._verify_spec(snapshot, cfg)
        if spec is None:
            return None
        image, cpus, requires, _toml_timeout = spec
        run_timeout = max(1, int(math.ceil(timeout_seconds)))
        # Clean, offline verify: network="none", no caches, never a warm slot, wait=0 (never queue).
        request = {
            "image": image,
            "command": ["/bin/sh", "-c", "umask 0007; " + command],
            "cpus": cpus,
            "timeout": run_timeout,
            "network": "none",
            "caches": {},
        }
        create_payload = {"request": request, "wait": 0}
        if requires:
            create_payload["requires"] = requires
        try:
            status, created, _headers = self.create(self.VERIFY_CLIENT, create_payload)
        except (Refused, BadInput):
            return None
        if status != 201:
            return None
        run_id = created["run"]["id"]
        runner_url = created["data_url"]
        signed = created["ticket"]
        expires = created["ticket_expires"]
        try:
            with tempfile.TemporaryFile() as archive:
                size = self._tar_snapshot(snapshot, archive)
                streamed = self._stream_verify(runner_url, run_id, signed, request, archive, size, expires,
                                               timeout_seconds=timeout_seconds, output_limit=output_limit)
        except (Refused, OSError, tarfile.TarError):
            streamed = None
        if streamed is None:
            self._reference_failed(run_id, "controller verify fell back to local")
            return None
        raw_output, truncated, final = streamed
        whole = raw_output.decode("utf-8", errors="replace")
        timed_out = bool(final.get("timed_out")) or final.get("outcome") == "timeout"
        raw_code = final["exit_status"] if "exit_status" in final else final.get("exit_code")
        if timed_out:
            detail = f"{whole[-12000:]}\nverification timed out after {timeout_seconds}s".strip()
            return False, detail, None, None
        if raw_code is None:
            self._reference_failed(run_id, "controller verify final frame had no exit status")
            return None
        code = int(raw_code)
        detail = whole[-12000:]
        if truncated:
            detail += f"\nverifier output exceeded {output_limit} bytes"
        digest = output_digest(whole) if output_digest is not None else None
        return code == 0, detail[-12000:], code, digest


class ComputeRoutes:
    """The /api/v1/compute routes, mixed into job_api.JobApiRoutes, which lists them in its table
    while compute is on. Needs self.cfg, self.compute_router and self._json."""

    def compute_runner(self, headers, method, path):
        """The runner whose token *headers* (lowercased names) carry, if this request is one of
        the three a runner may make; else None. Always None while compute is off."""
        if not any(verb == method and pattern.fullmatch(path) for verb, pattern in RUNNER_ROUTES):
            return None
        scheme, _, token = (headers.get("authorization") or "").partition(" ")
        return self.cfg.compute.runner(token.strip()) if scheme.lower() == "bearer" else None

    def compute_routes(self, connected=None):
        """The compute rows of the job API's route table: none while compute is off."""
        if not self.cfg.compute.enabled:
            return []
        run = rf"({RUN_ID})"

        def create(caller, payload=None, query=None):
            return self._compute_create(caller, payload=payload, query=query, connected=connected)

        host = r"([a-z0-9-]{1,40})"
        return [
            ("POST", PREFIX + r"/runs", self._for_client(create)),
            ("POST", PREFIX + r"/runs/by-reference", self._for_client(self._compute_submit_reference)),
            ("GET", PREFIX + r"/runs", self._for_client(self._compute_list)),
            ("GET", PREFIX + rf"/runs/{run}", self._for_client(self._compute_get)),
            ("POST", PREFIX + rf"/runs/{run}/stop", self._for_client(self._compute_stop)),
            ("POST", PREFIX + rf"/runs/{run}/ticket", self._for_client(self._compute_ticket)),
            ("GET", PREFIX + r"/pool", self._for_pool_reader(self._compute_pool)),
            ("POST", PREFIX + r"/pool/prune", self._for_manager(self._compute_pool_prune)),
            ("POST", PREFIX + rf"/hosts/{host}/(disable|enable)", self._for_manager(self._compute_set_host_enabled)),
            ("POST", PREFIX + r"/hosts/register", self._for_runner(self._compute_register)),
            ("POST", PREFIX + r"/hosts/heartbeat", self._for_runner(self._compute_heartbeat)),
            ("POST", PREFIX + rf"/runs/{run}/result", self._for_runner(self._compute_result)),
        ]

    def _compute_guard(self, handler, allowed, refusal):
        def guarded(caller, *args, payload=None, query=None):
            if not allowed(caller):
                return self._json(403, {"error": refusal})
            self.compute_router.sweep()
            try:
                return handler(caller, *args, payload=payload, query=query)
            except BadInput as exc:
                return self._json(400, {"error": exc.message, "field": exc.field})
            except Refused as exc:
                return self._json(exc.status, {"error": exc.message, **exc.more}, exc.headers)
        return guarded

    def _for_client(self, handler):
        return self._compute_guard(handler, lambda caller: isinstance(caller, ApiClient)
                                   and self.cfg.may_run_compute(caller), "compute runs need may_run_compute")

    def _for_pool_reader(self, handler):
        return self._compute_guard(handler, lambda caller: isinstance(caller, ApiClient)
                                   and (self.cfg.may_run_compute(caller) or self.cfg.may_manage_compute(caller)),
                                   "compute runs need may_run_compute")

    def _for_manager(self, handler):
        return self._compute_guard(handler, lambda caller: isinstance(caller, ApiClient)
                                   and self.cfg.may_manage_compute(caller),
                                   "pool management needs may_manage_compute")

    def _for_runner(self, handler):
        return self._compute_guard(handler, lambda caller: isinstance(caller, ComputeRunner),
                                   "this route takes a pool host's runner token")

    # -- client routes
    def _compute_create(self, client, payload=None, query=None, connected=None):
        status, body, headers = self.compute_router.create(client, payload, connected)
        return self._json(status, body, headers)

    def _compute_submit_reference(self, client, payload=None, query=None):
        return self._json(202, self.compute_router.submit_reference(client, payload, self.engine.git))

    def _compute_list(self, client, payload=None, query=None):
        """The client's own runs, newest first; ?limit= caps (1-100, default 20)."""
        limit = ((query or {}).get("limit") or ["20"])[0]
        if not limit.isdigit() or not 1 <= int(limit) <= RUN_LIST_LIMIT:
            return self._json(400, {"error": f"limit must be 1-{RUN_LIST_LIMIT}"})
        return self._json(200, {"runs": self.compute_router.runs(client, int(limit))})

    def _compute_get(self, client, run_id, payload=None, query=None):
        run = self.compute_router.owned(client, run_id)
        if run is None:
            return self._json(404, {"error": "no such run"})
        if (query or {}).get("output") == ["tail"]:
            tail_fields = self.compute_router.output_tail_fields(client, run_id)
            # The runner may have reported an exit while serving the tail.
            run = self.compute_router.owned(client, run_id) or run
            return self._json(200, {**self.compute_router.view(run), **tail_fields})
        return self._json(200, self.compute_router.view(run))

    def _compute_stop(self, client, run_id, payload=None, query=None):
        view = self.compute_router.stop(client, run_id)
        if view is None:
            return self._json(404, {"error": "no such run"})
        return self._json(200, view)

    def _compute_ticket(self, client, run_id, payload=None, query=None):
        if payload is not None:
            _object(payload, "body", ())
        answer = self.compute_router.reissue(client, run_id)
        if answer is None:
            return self._json(404, {"error": "no such run"})
        return self._json(200, answer, {"Cache-Control": "no-store"})

    def _compute_pool(self, client, payload=None, query=None):
        """The pool; with ?repo= and ?tree= (a request's warm.repo and warm.tree), also which
        hosts hold that tree's warm slot for this client."""
        asked = {name: ((query or {}).get(name) or [""])[0] for name in ("repo", "tree")}
        if any(len(value) > 200 for value in asked.values()):
            return self._json(400, {"error": "repo and tree must be at most 200 characters"})
        return self._json(200, self.compute_router.pool(self.compute_router.slot_key(client, asked)))

    def _compute_set_host_enabled(self, _client, name, action, payload=None, query=None):
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            raise BadInput("body must be a JSON object")
        enabled = action == "enable"
        reason = payload.get("reason", "")
        if not isinstance(reason, str):
            raise BadInput("reason must be a string", "reason")
        reason = reason.strip()
        if len(reason) > 200 or any(ord(ch) < 32 for ch in reason):
            raise BadInput("reason must be at most 200 printable characters", "reason")
        if not self.compute_router.store.compute_set_host_enabled(name, enabled, reason):
            raise Refused(404, f"no such pool host: {name}")
        return self._json(200, {"host": name, "enabled": enabled, "disabled_reason": "" if enabled else reason})

    def _compute_pool_prune(self, _client, payload=None, query=None):
        body = {} if payload is None else payload
        if not isinstance(body, dict):
            raise BadInput("body", "body must be a JSON object")
        unknown = sorted(set(body) - {"host", "all"})
        if unknown:
            raise BadInput("body", f"body has unknown key {unknown[0][:40]!r}")
        host = body.get("host")
        if host == "":
            host = None
        all_volumes = body.get("all", False)
        if not isinstance(all_volumes, bool):
            raise BadInput("all", "all must be a boolean")
        return self._json(202, self.compute_router.request_prune(host, all_volumes=all_volumes))

    # -- runner routes
    def _compute_register(self, runner, payload=None, query=None):
        return self._json(200, self.compute_router.register(runner, payload))

    def _compute_heartbeat(self, runner, payload=None, query=None):
        return self._json(200, self.compute_router.heartbeat(runner, payload))

    def _compute_result(self, runner, run_id, payload=None, query=None):
        return self._json(200, self.compute_router.result(runner, run_id, payload))


class WorkerComputeTokens:
    """In-memory per-worker bearer tokens granting only may_run_compute (vap-oq6f.14).

    Workers are firewalled off port 8800 and reach only the worker listener (8801).
    Each writing worker gets a fresh random token revoked when its container stops;
    the synthetic ApiClient cannot submit fleet jobs, manage hosts, or request
    exclusive labels."""

    def __init__(self):
        self._lock = threading.Lock()
        self._by_worker: dict[str, str] = {}            # worker_name -> token_sha256
        self._by_digest: dict[str, ApiClient] = {}      # token_sha256 -> ApiClient

    def issue(self, worker_name: str) -> str:
        raw = secrets.token_urlsafe(32)
        digest = hashlib.sha256(raw.encode()).hexdigest()
        client = ApiClient(
            name=f"worker-{worker_name}"[:40],
            token_sha256=digest,
            contacts=(),
            repos=(),
            may_run_compute=True,
            may_submit_jobs=False,
            may_manage_compute=False,
            may_require_exclusive=False,
        )
        with self._lock:
            old = self._by_worker.pop(worker_name, None)
            if old:
                self._by_digest.pop(old, None)
            self._by_worker[worker_name] = digest
            self._by_digest[digest] = client
        return raw

    def revoke(self, worker_name: str) -> None:
        if not worker_name:
            return
        with self._lock:
            digest = self._by_worker.pop(worker_name, None)
            if digest:
                self._by_digest.pop(digest, None)

    def authenticate(self, headers: dict) -> ApiClient | None:
        auth = ""
        for k, v in (headers or {}).items():
            if k.lower() == "authorization":
                auth = v
                break
        scheme, _, token = auth.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return None
        digest = hashlib.sha256(token.strip().encode()).hexdigest()
        with self._lock:
            found = None
            for stored, client in self._by_digest.items():
                if hmac.compare_digest(digest, stored):
                    found = client
            return found


def worker_compute_url() -> str:
    """Base URL of the worker-facing compute listener (port 8801), without trailing slash."""
    team_url = os.environ.get("FLEET_TEAM_MCP_URL", "")
    if team_url.startswith(("http://", "https://")):
        parts = urlsplit(team_url)
        if parts.netloc:
            return f"{parts.scheme}://{parts.netloc}"
    host = os.environ.get("FLEET_TEAM_MCP_HOST", "172.17.0.1")
    port = os.environ.get("FLEET_TEAM_MCP_PORT", "8801")
    return f"http://{host}:{port}"


class WorkerComputeRoute:
    """Worker-listener route for /api/v1/compute/* (vap-oq6f.14).

    Exposes only compute client endpoints (runs, pool) on port 8801, authenticated
    strictly via WorkerComputeTokens. Runner and host-management routes are never
    exposed to workers."""

    def __init__(self, app, tokens: WorkerComputeTokens):
        self.app = app
        self.tokens = tokens
        run = rf"({RUN_ID})"
        self._table = [
            ("POST", re.compile(PREFIX + r"/runs$"), lambda c, payload, query, conn: app._compute_create(c, payload=payload, query=query, connected=conn)),
            ("GET", re.compile(PREFIX + r"/runs$"), lambda c, payload, query, conn: app._compute_list(c, payload=payload, query=query)),
            ("GET", re.compile(PREFIX + rf"/runs/{run}$"), lambda c, rid, payload, query, conn: app._compute_get(c, rid, payload=payload, query=query)),
            ("POST", re.compile(PREFIX + rf"/runs/{run}/stop$"), lambda c, rid, payload, query, conn: app._compute_stop(c, rid, payload=payload, query=query)),
            ("POST", re.compile(PREFIX + rf"/runs/{run}/ticket$"), lambda c, rid, payload, query, conn: app._compute_ticket(c, rid, payload=payload, query=query)),
            ("GET", re.compile(PREFIX + r"/pool$"), lambda c, payload, query, conn: app._compute_pool(c, payload=payload, query=query)),
        ]

    def __call__(self, method, path, headers, body, connected):
        if not self.app.cfg.compute.enabled:
            return self.app._json(404, {"error": "not found"})
        caller = self.tokens.authenticate(headers)
        if caller is None:
            return self.app._json(401, {"error": "invalid or missing worker compute token"})
        from urllib.parse import parse_qs, urlsplit
        parts = urlsplit(path)
        query = parse_qs(parts.query)
        payload = None
        if body:
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return self.app._json(400, {"error": "body must be valid JSON"})
        for verb, pattern, handler in self._table:
            if verb == method:
                match = pattern.fullmatch(parts.path)
                if match:
                    self.app.compute_router.sweep()
                    try:
                        return handler(caller, *match.groups(), payload, query, connected)
                    except BadInput as exc:
                        return self.app._json(400, {"error": exc.message, "field": exc.field})
                    except Refused as exc:
                        return self.app._json(exc.status, {"error": exc.message, **exc.more}, exc.headers)
        return self.app._json(404, {"error": "not found"})
