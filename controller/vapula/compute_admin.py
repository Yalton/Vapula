"""The owner's switch for a pool host: python3 -m vapula.compute_admin list | disable HOST | enable HOST

    python3 -m vapula.compute_admin list
    python3 -m vapula.compute_admin disable pool-host-1 --reason "benchmarks until Friday"
    python3 -m vapula.compute_admin enable pool-host-1

Compute offload (docs/compute-offload.md) is experimental. A disabled host is given no run, pinned
or not, until it is enabled again; runs already on it finish, and its runner goes on heartbeating
and may register again without undoing it. The reason is shown with the pool (GET
/api/v1/compute/pool, the compute_pool tool, and `list` here).

This is for the owner on the controller's machine, as the account that runs vapula.service: it
writes the service's own database (VAPULA_DB, else ~/.local/state/vapula/vapula.db), which only
that account can open. There is no route for it and no client scope: who else may ask is not
decided (vap-oq6f.31). The running service needs no restart; the router reads the host's row each
time it chooses.

`list` shows each host and why it is or is not given runs now: disabled (by this command), no
runner (its entry left config.json), silent (no heartbeat lately), busy (its runner says the host
is doing other work), in use (other work is using its cores: not one is idle for a run), loaded
(its CPU pressure is above its threshold), or open. IDLE is the cores idle on the whole host of
all it has: those not in use by other work nor promised to a pool run. A run of N cores is given
only to a host with N idle, so an open host may still be passed over for a run that is larger
than what is idle there; its line then says how many cores other work is using. `-`: its runner
does not say (an older runner), and every core counts as idle.
"""

from __future__ import annotations

import argparse
import json
import os
import time
from collections import Counter
from pathlib import Path

from vapula import config
from vapula.compute import HEARTBEAT_FRESH_SECONDS, IDLE_SLACK, _HOST_NAME, idle_cores, room
from vapula.store import Store

MAX_REASON = 200


def _settings(path):
    """The compute object of config.json at *path*, read as it stands: this command needs no
    more of the file than whether compute is on, the runners' names and the pressure thresholds."""
    try:
        raw = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise SystemExit(f"cannot read the config at {path}: "
                         f"{getattr(exc, 'strerror', None) or 'it is not JSON'}") from None
    settings = raw.get("compute") if isinstance(raw, dict) else None
    if not isinstance(settings, dict) or settings.get("enabled") is not True:
        raise SystemExit(f"compute offload is off in {path} (compute.enabled is not true): "
                         "there are no pool hosts to list or change")
    return settings


def _number(value, default):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else default


def _in_use(host, promised):
    """What is using the cores of *host*, in words, or "" when no other work to speak of is."""
    if idle_cores(host, promised) is None or host["cores_in_use_elsewhere"] <= IDLE_SLACK:
        return ""
    return (f"{host['cores_in_use_elsewhere']:g} of {host['host_cores']} cores are in use by other work"
            f"{f' and {promised:g} by pool runs' if promised else ''}")


def _state(host, now, known, high, promised=0):
    """(one word for why *host* is or is not given runs now, the words that go with it).
    *promised*: the cores of the pool runs the host has."""
    if not host["enabled"]:
        return "disabled", host["disabled_reason"]
    if host["name"] not in known:
        return "no runner", "its runner is not in config.json (compute.runners)"
    if now - host["last_heartbeat_at"] > HEARTBEAT_FRESH_SECONDS:
        return "silent", f"no heartbeat for {int(now - host['last_heartbeat_at'])} seconds"
    if host["busy"]:
        return "busy", host["busy_reason"]
    if not room(host, 1, promised):         # not even a run of one core
        return "in use", _in_use(host, promised)
    if host["pressure"] is not None and host["pressure"] > high:
        return "loaded", f"CPU pressure {host['pressure']:g} is above {high:g}"
    return "open", _in_use(host, promised)


def listing(store, settings, now):
    """The pool as lines of text: one per registered host, under a heading."""
    runners = [entry for entry in settings.get("runners", []) if isinstance(entry, dict)]
    known = {entry.get("name") for entry in runners}
    high = _number(settings.get("high_pressure"), config.COMPUTE_HIGH_PRESSURE)
    highs = {entry.get("name"): _number(entry.get("high_pressure"), high) for entry in runners}
    running, promised = Counter(), Counter()
    for run in store.compute_runs(states=("running",), limit=100000):
        running[run["host"]] += 1
        promised[run["host"]] += run["cores"]
    rows = [("HOST", "STATE", "RUNS", "PRESSURE", "IDLE", "WHY")]
    for host in store.compute_hosts():
        state, why = _state(host, now, known, highs.get(host["name"], high), promised[host["name"]])
        idle = idle_cores(host, promised[host["name"]])
        rows.append((host["name"], state, str(running[host["name"]]),
                     "-" if host["pressure"] is None else f"{host['pressure']:g}",
                     "-" if idle is None else f"{idle:g}/{host['host_cores']}", why))
    if len(rows) == 1:
        return ["no pool host has registered"]
    widths = [max(len(row[column]) for row in rows) for column in range(5)]
    return ["  ".join([*(cell.ljust(width) for cell, width in zip(row, widths)), row[5]]).rstrip()
            for row in rows]


def set_enabled(store, settings, name, enabled, reason=""):
    """Disable or enable pool host *name*; what to print. SystemExit when there is no such host."""
    host = store.compute_host(name)
    if host is None:
        registered = ", ".join(sorted(row["name"] for row in store.compute_hosts())) or "none"
        configured = {entry.get("name") for entry in settings.get("runners", []) if isinstance(entry, dict)}
        if name in configured:
            raise SystemExit(f"{name} has a runner in config.json and has not registered yet, so there is "
                             f"nothing to change; registered hosts: {registered}")
        raise SystemExit(f"no pool host {name}; registered hosts: {registered}")
    if enabled and host["enabled"]:
        return f"{name} is already enabled; nothing changed"
    store.compute_set_host_enabled(name, enabled, reason)
    if enabled:
        return f"{name} is enabled: the router gives it runs again from its next choice"
    runs = sum(1 for run in store.compute_runs(states=("running",), limit=100000) if run["host"] == name)
    left = f"; {runs} run{'s' if runs != 1 else ''} on it now {'are' if runs != 1 else 'is'} left to finish"
    return (f"{name} is disabled{f' ({reason})' if reason else ''}: the router gives it no run until "
            f"`python3 -m vapula.compute_admin enable {name}`{left if runs else ''}")


def main(argv=None, *, config_path=None, db_path=None, clock=time.time) -> None:
    parser = argparse.ArgumentParser(prog="python3 -m vapula.compute_admin", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="each pool host and why it is or is not given runs now")
    disable = commands.add_parser("disable", help="give HOST no run until it is enabled again")
    disable.add_argument("host")
    disable.add_argument("--reason", default="", help="why, in a line; shown with the pool")
    enable = commands.add_parser("enable", help="give HOST runs again")
    enable.add_argument("host")
    args = parser.parse_args(argv)

    settings = _settings(config_path or config.default_path())
    path = Path(db_path or os.environ.get("VAPULA_DB") or Path.home() / ".local/state/vapula/vapula.db")
    if not path.is_file():      # never created here: an empty database would only hide the mistake
        raise SystemExit(f"no database at {path}; set VAPULA_DB to the one vapula.service uses")
    if args.command != "list":
        if not _HOST_NAME.fullmatch(args.host):
            raise SystemExit("a pool host's name is 1-40 of a-z, 0-9 and -")
        reason = getattr(args, "reason", "")
        if len(reason) > MAX_REASON or not reason.isprintable():
            raise SystemExit(f"--reason must be one printable line of at most {MAX_REASON} characters")
    store = Store(path, compute=True)
    try:
        if args.command == "list":
            print("\n".join(listing(store, settings, clock())))
        else:
            print(set_enabled(store, settings, args.host, args.command == "enable",
                              getattr(args, "reason", "")))
    finally:
        store.close()


if __name__ == "__main__":
    main()
