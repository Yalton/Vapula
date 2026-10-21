"""Read-only inspection of an uncertain coordinator Beads claim.

python3 -m vapula.coordclaims --db PATH --principal ID --client-ref REF --database NAME
"""

import argparse
import json
import os
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

from fleet import server_beads


def inspect(path, principal, client_ref, database):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT principal_id, client_ref, repo, actor, state, bead_id, created_at "
                         "FROM coordination_claims WHERE principal_id = ? AND client_ref = ?",
                         (principal, client_ref)).fetchone()
    if row is None:
        raise ValueError("claim reservation not found")
    claim = dict(row)
    result = {"reservation": claim, "operatorSuppliedDatabase": database, "outcome": claim["state"]}
    if claim["state"] != "pending":
        return result
    # Current ownership is useful to investigate, but it cannot identify which
    # request caused a claim. A direct bd client can use the same actor.
    raw = server_beads.run_existing(
        database, ["list", "--assignee", claim["actor"], "--status", "in_progress", "--limit", "0", "--json"])
    if not raw.strip():
        raise ValueError("blank authoritative Beads response")
    rows = json.loads(raw)
    if not isinstance(rows, list) or any(not isinstance(item, dict) or not isinstance(item.get("id"), str)
                                          for item in rows):
        raise ValueError("invalid authoritative Beads response")
    result["heldBeads"] = [{"beadId": item.get("id"), "title": item.get("title", ""),
                            "assignee": item.get("assignee"), "status": item.get("status")}
                           for item in rows if item.get("assignee") == claim["actor"]
                           and item.get("status") == "in_progress"]
    result["reason"] = ("Beads ownership does not identify the clientRef that made the claim; "
                        "the reservation remains pending and no new claim was issued")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default=os.environ.get("VAPULA_DB") or
                        str(Path.home() / ".local/state/vapula/vapula.db"))
    parser.add_argument("--principal", required=True)
    parser.add_argument("--client-ref", required=True)
    parser.add_argument("--database", required=True, help="enrolled origin Beads database")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(inspect(args.db, args.principal, args.client_ref, args.database), sort_keys=True))
    except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError,
            server_beads.NotEnrolled, server_beads.Unreachable) as exc:
        parser.exit(1, f"cannot inspect claim: {exc}\n")


if __name__ == "__main__":
    main()
