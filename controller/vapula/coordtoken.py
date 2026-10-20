"""Mint, rotate or revoke a coordination principal: python3 -m vapula.coordtoken NAME [scopes].

Config changes take effect after restarting vapula.service. The token is shown once;
only its SHA-256 hash is stored. Existing job API tokens have no coordination scope.
"""

from __future__ import annotations

import argparse
import json

from vapula import apitoken, config


def main(argv=None, path=None):
    parser = argparse.ArgumentParser(prog="python3 -m vapula.coordtoken")
    parser.add_argument("name", help="stable coordination principal id")
    parser.add_argument("--repo", action="append", default=None, help="allowed owner/name glob; repeatable")
    parser.add_argument("--scope", action="append", default=None, choices=sorted(config.COORD_SCOPES),
                        help="allowed operation; repeatable")
    parser.add_argument("--contact", action="append", default=None,
                        help="managed contact allowed for spawn:request; repeatable")
    parser.add_argument("--beads-actor", default=None,
                        help="trusted Beads assignee for claims and delegation; unique per principal")
    parser.add_argument("--enable", action="store_true", help="enable coordination routes")
    parser.add_argument("--revoke", action="store_true", help="remove the principal and invalidate sessions on restart")
    args = parser.parse_args(argv)
    if not config.CLIENT_NAME.fullmatch(args.name):
        raise SystemExit("principal name must be 1-40 of a-z, 0-9 and -")
    path = path or config.default_path()
    data = json.loads(path.read_text())
    settings = data.setdefault("coordination", {})
    principals = settings.setdefault("principals", [])
    entry = next((p for p in principals if isinstance(p, dict) and p.get("id") == args.name), None)
    if args.revoke:
        if entry is None:
            raise SystemExit(f"no coordination principal {args.name}; nothing changed")
        principals.remove(entry)
    else:
        if entry is None:
            if not args.repo:
                raise SystemExit("a new principal needs --repo")
            entry = {"id": args.name}
            principals.append(entry)
        if args.repo is not None:
            entry["repos"] = args.repo
        if args.scope is not None:
            entry["scopes"] = args.scope
        if args.contact is not None:
            entry["contacts"] = args.contact
        if args.beads_actor is not None:
            entry["beads_actor"] = args.beads_actor
        entry.setdefault("scopes", ["register", "discover"])
        token, entry["token_sha256"] = config.new_token()
    if args.enable:
        settings["enabled"] = True
    probe = path.with_name(f".{path.name}.coord-check")
    try:
        apitoken._save(probe, data)
        config.load(probe, agent_ids=apitoken._agent_ids())
    except (config.ConfigError, ValueError) as exc:
        raise SystemExit(f"refused, nothing changed: {exc}") from None
    finally:
        probe.unlink(missing_ok=True)
    apitoken._save(path, data)
    print(f"updated {args.name} in {path}; restart vapula.service to apply")
    if not args.revoke:
        print("token (shown once; send it as Authorization: Bearer <token>):")
        print(token)


if __name__ == "__main__":
    main()
