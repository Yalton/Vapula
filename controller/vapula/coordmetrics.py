"""Read-only coordination snapshot: python3 -m vapula.coordmetrics [--db PATH]."""

import argparse
import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path


def snapshot(path, *, at=None):
    at = time.time() if at is None else at
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        active = db.execute("SELECT COUNT(*) FROM coordination_sessions "
                            "WHERE ended_at IS NULL AND expires_at > ?", (at,)).fetchone()[0]
        stale = db.execute("SELECT COUNT(*) FROM coordination_sessions "
                           "WHERE ended_at IS NULL AND expires_at <= ?", (at,)).fetchone()[0]
        mail = {row["state"]: row["count"] for row in db.execute(
            "SELECT state, COUNT(*) AS count FROM coordination_mail_recipients GROUP BY state")}
        delegations = {row["state"]: row["count"] for row in db.execute(
            "SELECT state, COUNT(*) AS count FROM coordination_delegations GROUP BY state")}
        retained = db.execute("SELECT COUNT(*) FROM coordination_mail WHERE body IS NOT NULL "
                              "AND expires_at <= ?", (at,)).fetchone()[0]
        help_live = db.execute("SELECT COUNT(*) FROM coordination_help_reservations "
                               "WHERE released_at IS NULL AND expires_at > ?", (at,)).fetchone()[0]
    return {"at": at, "sessions": {"active": active, "stale": stale},
            "mailRecipients": {state: mail.get(state, 0) for state in ("queued", "surfaced", "read", "expired")},
            "expiredBodiesPendingPrune": retained, "delegations": delegations,
            "activeHelpReservations": help_live}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=os.environ.get("VAPULA_DB") or
                        str(Path.home() / ".local/state/vapula/vapula.db"))
    args = parser.parse_args(argv)
    try:
        print(json.dumps(snapshot(args.db), sort_keys=True))
    except sqlite3.Error as exc:
        parser.exit(1, f"cannot read coordination metrics: {exc}\n")


if __name__ == "__main__":
    main()
