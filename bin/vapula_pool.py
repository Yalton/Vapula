"""`vapula pool`: list the compute pool's hosts, take one out of scheduling or
put it back, and prune their warm slots and caches (GET /api/v1/compute/pool,
docs/compute-offload.md). Loaded by bin/vapula; standard library only."""
from __future__ import annotations

import json
import urllib.parse


def add_parser(commands, get, post):
    pooling = commands.add_parser("pool", help="inspect or manage compute pool hosts")
    pool_cmds = pooling.add_subparsers(dest="pool_command", required=True)
    p_list = pool_cmds.add_parser("list", help="list compute pool hosts")
    p_list.add_argument("--json", action="store_true", help="print the API's JSON")
    p_list.set_defaults(run=lambda a: pool_list(a, get))
    p_disable = pool_cmds.add_parser("disable", help="take a pool host out of scheduling (needs may_manage_compute)")
    p_disable.add_argument("host", help="pool host name")
    p_disable.add_argument("--reason", default="", help="reason shown in pool listings")
    p_disable.add_argument("--json", action="store_true", help="print the API's JSON")
    p_disable.set_defaults(run=lambda a: pool_set_enabled(a, False, post))
    p_enable = pool_cmds.add_parser("enable", help="put a disabled pool host back into scheduling (needs may_manage_compute)")
    p_enable.add_argument("host", help="pool host name")
    p_enable.add_argument("--json", action="store_true", help="print the API's JSON")
    p_enable.set_defaults(run=lambda a: pool_set_enabled(a, True, post))
    p_prune = pool_cmds.add_parser("prune", help="prune warm slots and caches on pool hosts on demand (needs may_manage_compute)")
    p_prune.add_argument("--host", default="", help="only prune this pool host (default: all registered hosts)")
    p_prune.add_argument("--all", action="store_true", help="remove every unheld slot and cache regardless of age")
    p_prune.add_argument("--json", action="store_true", help="print the API's JSON")
    p_prune.set_defaults(run=lambda a: pool_prune(a, post))


def pool_list(args, get):
    body = get("compute/pool")
    if args.json:
        print(json.dumps(body, indent=2))
        return
    rows = [("HOST", "STATE", "CORES", "RUNNING", "RUNNER", "LABELS", "NOTE")]
    for host in body.get("hosts", []):
        if not host.get("enabled", True):
            state = "disabled"
        elif not host.get("live", host.get("online", True)):
            state = "offline"
        elif host.get("busy"):
            state = "busy"
        else:
            state = "ready"
        cores = f"{host.get('free_cores', 0)}/{host.get('cores', 0)}"
        labels = ",".join(host.get("labels") or []) or "-"
        note = host.get("disabled_reason") or ""
        if host.get("update_error"):
            note = "; ".join(filter(None, (note, f"update failed: {host['update_error']}")))
        running = host.get("active_runs", host.get("running", 0))
        rows.append((host["name"], state, cores, str(running), runner_state(host), labels, note))
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]) - 1)]
    for row in rows:
        print("  ".join(cell.ljust(width) for cell, width in zip(row, widths)) + "  " + row[-1])
    print(f"\n{body.get('queue', 0)} run(s) queued")
    power = body.get("power")
    if isinstance(power, dict):
        load = power.get("load")
        print("power supply: " + (f"{load:.0f}%" if isinstance(load, (int, float)) else "no reading")
              + "".join(f"; {power[key]}" for key in ("hold", "hold_large") if power.get(key)))


def held(pool, cpus):
    """Why Vapula starts no run of *cpus* cores on any host now, by the pool's `power`, or ""."""
    power = pool.get("power")
    if not isinstance(power, dict):
        return ""  # none configured, or a controller from before it
    large = power.get("large_cpus")
    why = power.get("hold") or (power.get("hold_large") if isinstance(large, (int, float)) and cpus >= large else "")
    return why if isinstance(why, str) else ""


def runner_state(host):
    """Whether a host runs the runner and run images deployed last (vap-mqap)."""
    runner, images = host.get("runner") or "unknown", host.get("images") or "unknown"
    # Unknown images are said too: a host that has not recorded their hash yet
    # may run old ones (vap-48kx).
    if runner == "current" and images != "current":
        return f"images {images}"
    return runner


def pool_set_enabled(args, enabled, post):
    action = "enable" if enabled else "disable"
    payload = {} if enabled else {"reason": args.reason or ""}
    body = post(f"compute/hosts/{urllib.parse.quote(args.host, safe='')}/{action}", payload)
    if args.json:
        print(json.dumps(body, indent=2))
        return
    if enabled:
        print(f"{body['host']}: enabled")
    else:
        reason = f" ({body['disabled_reason']})" if body.get("disabled_reason") else ""
        print(f"{body['host']}: disabled{reason}")


def pool_prune(args, post):
    payload = {"all": bool(args.all)}
    if args.host:
        payload["host"] = args.host
    body = post("compute/pool/prune", payload)
    if args.json:
        print(json.dumps(body, indent=2))
        return
    queued = body.get("queued") or []
    if not queued:
        print("no pool hosts registered")
        return
    for item in queued:
        mode = "all slots and caches" if item.get("all") else "expired slots and caches"
        print(f"{item['host']}: queued prune ({mode}, id {item['id']})")
