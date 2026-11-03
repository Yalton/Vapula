"""Mint or revoke a job API client's token: python3 -m vapula.apitoken <name> [scopes]

A new client needs --contact and --repo (or --may-create-repo). Running it
for an existing client replaces its token and keeps its scopes unless new
ones are given. The token is printed once; config.json keeps only its
SHA-256. A new client also gets a callback signing secret, printed once and
kept in config.json (it must sign); --rotate-secret replaces it.
Restart vapula.service to apply.
"""

from __future__ import annotations

import argparse
import json
import os

from fleet import settings as fleet_settings
from vapula import config


def _save(path, data):
    temporary = path.with_name(f".{path.name}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(json.dumps(data, indent=2) + "\n")
    os.replace(temporary, path)


def _agent_ids():
    """The settings' agent ids once the settings file exists; None (config.json contacts) before."""
    if not fleet_settings.default_path().exists():
        return None
    return {agent.id for agent in fleet_settings.current(create=False).agents}


def main(argv=None, path=None) -> None:
    parser = argparse.ArgumentParser(prog="python3 -m vapula.apitoken", description=__doc__.splitlines()[0])
    parser.add_argument("name", help="client name, e.g. ancilla")
    parser.add_argument("--contact", action="append", default=None, help="contact id it may use (repeatable)")
    parser.add_argument("--repo", action="append", default=None, help="owner/name glob it may use (repeatable)")
    parser.add_argument("--may-create-repo", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--may-merge-review", action=argparse.BooleanOptionalAction, default=None,
                        help="team jobs may ask Vapula to merge their review pull request (default off)")
    parser.add_argument("--may-pass-usage-gate", action=argparse.BooleanOptionalAction, default=None,
                        help="direct jobs may set past_usage_gate on and run past the usage gate (default off)")
    parser.add_argument("--may-report-outcomes", action=argparse.BooleanOptionalAction, default=None,
                        help="may report closed fleet pull requests for the track record (the scanner; default off)")
    parser.add_argument("--callback-host", action="append", default=None,
                        help="host or host:port callbacks may go to (repeatable; none: no callbacks)")
    parser.add_argument("--max-open-jobs", type=int, default=None,
                        help=f"jobs not yet done it may have at once (default {config.MAX_OPEN_JOBS})")
    parser.add_argument("--rotate-secret", action="store_true", help="also replace the callback signing secret")
    parser.add_argument("--revoke", action="store_true", help="remove the client and its token")
    args = parser.parse_args(argv)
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
        if not args.contact or not (args.repo or args.may_create_repo):
            raise SystemExit("a new client needs --contact and --repo (or --may-create-repo)")
        entry = {"name": args.name}
        clients.append(entry)
    for key, value in (("contacts", args.contact), ("repos", args.repo),
                       ("may_create_repo", args.may_create_repo), ("may_merge_review", args.may_merge_review),
                       ("may_pass_usage_gate", args.may_pass_usage_gate),
                       ("may_report_outcomes", args.may_report_outcomes),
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
    token, entry["token_sha256"] = config.new_token()
    secret = None
    if args.rotate_secret or not entry.get("callback_secret"):
        secret = entry["callback_secret"] = config.new_callback_secret()
    # Validate the result before writing: a bad scope must not lock the service out.
    probe = path.with_name(f".{path.name}.check")
    try:
        _save(probe, data)
        config.load(probe, agent_ids=_agent_ids())
    except (config.ConfigError, fleet_settings.SettingsError) as exc:
        raise SystemExit(f"refused, nothing changed: {exc}") from None
    finally:
        probe.unlink(missing_ok=True)
    _save(path, data)
    print(f"updated {args.name} in {path}; restart vapula.service to apply")
    if secret:
        print("callback secret (shown once; verifies X-Vapula-Signature-256):")
        print(secret)
    print("token (shown once; send it as Authorization: Bearer <token>):")
    print(token)


if __name__ == "__main__":
    main()
