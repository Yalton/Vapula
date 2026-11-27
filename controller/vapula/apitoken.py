"""Mint or revoke a job API client's token: python3 -m vapula.apitoken <name> [scopes]

A new client needs --contact and --repo (or --may-create-repo). Running it
for an existing client replaces its token and keeps its scopes unless new
ones are given. The token is printed once; config.json keeps only its
SHA-256. A new client also gets a callback signing secret, printed once and
kept in config.json (it must sign); --rotate-secret replaces it.
Restart vapula.service to apply.

--grant-scanner-outcomes TOKEN_FILE sets may_report_outcomes on the client holding that
token (deploy runs it for ~/agent-fleet/vapula-token) without rotating anything.

--grant-project-handoff NAME sets may_hand_off_projects on that existing client, also
without rotating anything: its job MCP may then start projects (handoff_project).

--runner NAME mints (or, run again, replaces) the token of the compute runner on pool
host NAME; with --revoke it removes it. A runner token is its own type: it can only
register its host, heartbeat and report results, never submit jobs or runs. It does
nothing until config.json has "compute": {"enabled": true} (experimental).
Each mint also makes that runner's ticket secret, printed once with the token and kept
in config.json (the controller signs tickets with it, the runner checks them); a
replaced token always takes a new secret with it, so give the runner both.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path

from fleet import settings as fleet_settings
from vapula import config


def _save(path, data):
    temporary = path.with_name(f".{path.name}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(json.dumps(data, indent=2) + "\n")
    os.replace(temporary, path)


def grant_scanner_outcomes(token_file, path):
    """Set may_report_outcomes on the client whose token is in token_file; return a log line.

    Matches by SHA-256 of the stripped file contents (as the server hashes a
    bearer token), so the token is not rotated and the client's name does not
    matter. Changes nothing but that one flag; never prints the token.
    """
    token_file, path = Path(token_file), Path(path)
    try:
        token = token_file.read_text().strip()
    except OSError:
        token = ""
    if not token:
        return f"no token at {token_file}; scanner client unchanged"
    try:
        data = json.loads(path.read_text())
    except OSError:
        return f"no config at {path}; scanner client unchanged"
    digest = hashlib.sha256(token.encode()).hexdigest()
    entry = next((c for c in data.get("api_clients", [])
                  if isinstance(c, dict) and c.get("token_sha256") == digest), None)
    if entry is None:
        return f"no api client in {path} has the token at {token_file}; unchanged"
    if entry.get("may_report_outcomes") is True:
        return f"api client {entry.get('name')} already has may_report_outcomes"
    entry["may_report_outcomes"] = True
    _save(path, data)
    return f"granted may_report_outcomes to api client {entry.get('name')}; restart vapula.service to apply"


def grant_project_handoff(name, path):
    """Set may_hand_off_projects on api client *name*; return a log line. Rotates nothing."""
    path = Path(path)
    data = json.loads(path.read_text())
    entry = next((c for c in data.get("api_clients", []) if isinstance(c, dict) and c.get("name") == name), None)
    if entry is None:
        raise SystemExit(f"no api client {name}; nothing changed")
    if entry.get("may_hand_off_projects") is True:
        return f"api client {name} already has may_hand_off_projects"
    entry["may_hand_off_projects"] = True
    _save(path, data)
    return f"granted may_hand_off_projects to api client {name}; restart vapula.service to apply"


def runner_token(name, path, *, revoke=False):
    """Mint, replace or revoke the compute runner token and ticket secret for pool host *name*;
    return what to print."""
    if not config.CLIENT_NAME.match(name):
        raise SystemExit("runner name must be 1-40 of a-z, 0-9 and -")
    path = Path(path)
    data = json.loads(path.read_text())
    runners = data.setdefault("compute", {}).setdefault("runners", [])
    entry = next((r for r in runners if isinstance(r, dict) and r.get("name") == name), None)
    if revoke:
        if entry is None:
            raise SystemExit(f"no compute runner {name}; nothing changed")
        runners.remove(entry)
        _save(path, data)
        return f"revoked compute runner {name} in {path}; restart vapula.service to apply"
    if entry is None:
        entry = {"name": name}
        runners.append(entry)
    token, entry["token_sha256"] = config.new_runner_token()
    secret = entry["ticket_secret"] = config.new_ticket_secret()
    # Entries written before the ticket secret existed are refused by config.load until minted
    # again. With two of them neither mint could pass a check of the whole file, so this one is
    # checked without the others; they stay as they were and the owner is told to mint them next.
    stale = [r for r in runners if isinstance(r, dict) and r is not entry and not r.get("ticket_secret")]
    check = {**data, "compute": {**data["compute"], "runners": [r for r in runners
                                                                 if not any(r is s for s in stale)]}}
    _checked_save(path, data, check=check)
    lines = [f"updated compute runner {name} in {path}; restart vapula.service to apply"]
    for other in stale:
        lines.append(f"compute runner {other.get('name')} still has no ticket secret and vapula.service will "
                     f"not start until it has; run: python3 -m vapula.apitoken --runner {other.get('name')}")
    lines += ["ticket secret (shown once; the runner on that host checks tickets with it):", secret,
              "runner token (shown once; for the runner on that host only):", token]
    return "\n".join(lines)


def _checked_save(path, data, *, check=None):
    """Write *data* only if config.load accepts it (or *check*, a copy of it without entries
    known to be refused already): a bad entry must not lock the service out."""
    probe = path.with_name(f".{path.name}.check")
    try:
        _save(probe, data if check is None else check)
        config.load(probe, agent_ids=_agent_ids())
    except (config.ConfigError, fleet_settings.SettingsError) as exc:
        raise SystemExit(f"refused, nothing changed: {exc}") from None
    finally:
        probe.unlink(missing_ok=True)
    _save(path, data)


def _agent_ids():
    """The settings' agent ids once the settings file exists; None (config.json contacts) before."""
    if not fleet_settings.default_path().exists():
        return None
    return {agent.id for agent in fleet_settings.current(create=False).agents}


def main(argv=None, path=None) -> None:
    parser = argparse.ArgumentParser(prog="python3 -m vapula.apitoken", description=__doc__.splitlines()[0])
    parser.add_argument("name", nargs="?", help="client name, e.g. ancilla")
    parser.add_argument("--grant-scanner-outcomes", metavar="TOKEN_FILE", default=None,
                        help="set may_report_outcomes on the client holding the token in TOKEN_FILE "
                             "(no rotation; deploy runs this)")
    parser.add_argument("--grant-project-handoff", metavar="NAME", default=None,
                        help="set may_hand_off_projects on the existing client NAME (no rotation)")
    parser.add_argument("--contact", action="append", default=None, help="contact id it may use (repeatable)")
    parser.add_argument("--repo", action="append", default=None, help="owner/name glob it may use (repeatable)")
    parser.add_argument("--may-create-repo", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--may-merge-review", action=argparse.BooleanOptionalAction, default=None,
                        help="team jobs may ask Vapula to merge their review pull request (default off)")
    parser.add_argument("--may-pass-usage-gate", action=argparse.BooleanOptionalAction, default=None,
                        help="direct jobs may set past_usage_gate on and run past the usage gate (default off)")
    parser.add_argument("--may-report-outcomes", action=argparse.BooleanOptionalAction, default=None,
                        help="may report closed fleet pull requests for the track record (the scanner; default off)")
    parser.add_argument("--may-submit-jobs", action=argparse.BooleanOptionalAction, default=None,
                        help="may submit or modify fleet jobs (default on; pass --no-may-submit-jobs for a "
                             "read-only peer token)")
    parser.add_argument("--may-submit-goal-jobs", action=argparse.BooleanOptionalAction, default=None,
                        help="may submit goal jobs, loops that run iterations until a stop condition or a "
                             "cap (default off)")
    parser.add_argument("--may-hand-off-projects", action=argparse.BooleanOptionalAction, default=None,
                        help="its job MCP may start projects from a repository's epics (default off)")
    parser.add_argument("--may-run-compute", action=argparse.BooleanOptionalAction, default=None,
                        help="may run commands on pool hosts (experimental compute offload; default off)")
    parser.add_argument("--may-manage-compute", action=argparse.BooleanOptionalAction, default=None,
                        help="may disable/enable or prune compute pool hosts over the API (default off)")
    parser.add_argument("--may-require-exclusive", action=argparse.BooleanOptionalAction, default=None,
                        help="may require labels in compute.exclusive_labels to take a whole pool host (default off)")
    parser.add_argument("--max-compute-runs", type=int, default=None,
                        help=f"compute runs it may have queued or running at once (default {config.MAX_COMPUTE_RUNS})")
    parser.add_argument("--max-compute-cores", type=int, default=None,
                        help=f"cores one compute run may ask for (default {config.MAX_COMPUTE_CORES})")
    parser.add_argument("--max-compute-runs-per-hour", type=int, default=None,
                        help=f"compute runs it may create per hour (default {config.MAX_COMPUTE_RUNS_PER_HOUR})")
    parser.add_argument("--runner", metavar="NAME", default=None,
                        help="mint the compute runner token and ticket secret for pool host NAME instead of a client's "
                             "(--revoke removes it)")
    parser.add_argument("--callback-host", action="append", default=None,
                        help="host or host:port callbacks may go to (repeatable; none: no callbacks)")
    parser.add_argument("--max-open-jobs", type=int, default=None,
                        help=f"jobs not yet done it may have at once (default {config.MAX_OPEN_JOBS})")
    parser.add_argument("--rotate-secret", action="store_true", help="also replace the callback signing secret")
    parser.add_argument("--revoke", action="store_true", help="remove the client and its token")
    args = parser.parse_args(argv)
    if args.grant_scanner_outcomes:
        print(grant_scanner_outcomes(args.grant_scanner_outcomes, path or config.default_path()))
        return
    if args.grant_project_handoff:
        print(grant_project_handoff(args.grant_project_handoff, path or config.default_path()))
        return
    if args.runner:
        if args.name:
            parser.error("--runner takes the host name itself; give no client name")
        print(runner_token(args.runner, path or config.default_path(), revoke=args.revoke))
        return
    if not args.name:
        parser.error("a client name is required")
    if not config.CLIENT_NAME.match(args.name):
        raise SystemExit("client name must be 1-40 of a-z, 0-9 and -")
    path = path or config.default_path()
    data = json.loads(path.read_text())
    clients = data.setdefault("api_clients", [])
    entry = next((c for c in clients if isinstance(c, dict) and c.get("name") == args.name), None)
    if args.revoke:
        if entry is None:
            raise SystemExit(f"no api client {args.name}; nothing changed")
        clients.remove(entry)
        _save(path, data)
        print(f"revoked {args.name} in {path}; restart vapula.service to apply")
        return
    if entry is None:
        if args.may_submit_jobs is not False and (not args.contact or not (args.repo or args.may_create_repo)):
            raise SystemExit("a new client needs --contact and --repo (or --may-create-repo, or --no-may-submit-jobs)")
        entry = {"name": args.name}
        clients.append(entry)
    for key, value in (("contacts", args.contact), ("repos", args.repo),
                       ("may_create_repo", args.may_create_repo), ("may_merge_review", args.may_merge_review),
                       ("may_pass_usage_gate", args.may_pass_usage_gate),
                       ("may_report_outcomes", args.may_report_outcomes),
                       ("may_submit_jobs", args.may_submit_jobs),
                       ("may_submit_goal_jobs", args.may_submit_goal_jobs),
                       ("may_hand_off_projects", args.may_hand_off_projects),
                       ("may_run_compute", args.may_run_compute),
                       ("may_manage_compute", args.may_manage_compute),
                       ("may_require_exclusive", args.may_require_exclusive),
                       ("max_compute_runs", args.max_compute_runs),
                       ("max_compute_cores", args.max_compute_cores),
                       ("max_compute_runs_per_hour", args.max_compute_runs_per_hour),
                       ("callback_hosts", args.callback_host),
                       ("max_open_jobs", args.max_open_jobs)):
        if value is not None:
            entry[key] = [v.lower() for v in value] if key == "callback_hosts" else value
    entry.setdefault("contacts", [])
    entry.setdefault("repos", [])
    entry.setdefault("may_create_repo", False)
    entry.setdefault("may_merge_review", False)
    entry.setdefault("may_pass_usage_gate", False)
    entry.setdefault("may_report_outcomes", False)
    entry.setdefault("may_submit_jobs", True)
    entry.setdefault("may_submit_goal_jobs", False)
    entry.setdefault("may_hand_off_projects", False)
    entry.setdefault("may_run_compute", False)
    entry.setdefault("may_manage_compute", False)
    entry.setdefault("may_require_exclusive", False)
    token, entry["token_sha256"] = config.new_token()
    secret = None
    if args.rotate_secret or not entry.get("callback_secret"):
        secret = entry["callback_secret"] = config.new_callback_secret()
    # Validate the result before writing: a bad scope must not lock the service out.
    _checked_save(path, data)
    print(f"updated {args.name} in {path}; restart vapula.service to apply")
    if secret:
        print("callback secret (shown once; verifies X-Vapula-Signature-256):")
        print(secret)
    print("token (shown once; send it as Authorization: Bearer <token>):")
    print(token)


if __name__ == "__main__":
    main()
