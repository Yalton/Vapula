"""`vapula config show`: what the fleet will do, and where each setting comes
from (GET /api/v1/config/effective; docs/runbook.md "What the fleet will do").
Loaded by bin/vapula; standard library only."""
from __future__ import annotations

import json


def add_parser(commands, get, post=None):
    configuring = commands.add_parser("config", help="show what the fleet will do, and where each setting comes from")
    config_cmds = configuring.add_subparsers(dest="config_command", required=True)
    c_show = config_cmds.add_parser(
        "show", help="vapulad's effective configuration; with REPO, also what the pipeline does there",
        description="Print vapulad's effective configuration: its settings, the limits it runs with, each "
                    "agent's routing, slots and idle stop, and with REPO (owner/name) the verify command, merge "
                    "policy and smoke check the pipeline reads from that repository. Each value is tagged with "
                    "its source (default, env, config.json, agent settings, .fleet.json, detected). Secrets "
                    "show only as set or not set.")
    c_show.add_argument("repo", nargs="?", default="", help="a repository, owner/name")
    c_show.add_argument("--json", action="store_true", help="print the API's JSON")
    c_show.set_defaults(run=lambda args: config_show(args, get))


def config_show(args, get):
    """What the fleet will do: vapulad's effective configuration, and with
    REPO what the pipeline does in that repository, each value with where it
    came from (GET /api/v1/config/effective)."""
    body = get("config/effective", {"repo": args.repo} if args.repo else None)
    if args.json:
        print(json.dumps(body, indent=2))
        return
    sections = [("vapulad", body.get("service") or []), ("limits", body.get("limits") or []),
                ("agents", body.get("agents") or [])]
    repo = body.get("repo")
    if repo:
        if repo.get("read"):
            sections.append((f"repository {repo.get('repo')}", repo.get("values") or []))
        else:
            sections.append((f"repository {repo.get('repo')}",
                             [{"key": "(not read)", "value": repo.get("reason", ""), "source": ""}]))
    for i, (title, values) in enumerate(sections):
        if i:
            print()
        print(title)
        rows = [(v.get("key", ""), v.get("value", ""), v.get("source", ""), v.get("note", "")) for v in values]
        if not rows:
            print("  (none)")
            continue
        widths = [max(len(row[c]) for row in rows) for c in range(3)]
        for row in rows:
            line = "  " + "  ".join(cell.ljust(width) for cell, width in zip(row[:3], widths))
            print((line + ("  " + row[3] if row[3] else "")).rstrip())
