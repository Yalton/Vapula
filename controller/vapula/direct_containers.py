"""Say what Vapula's store knows about each running fleet-direct container.

deploy.sh can restart Vapula with a recorded, reattachable OpenCode turn.
Vapula reaps only containers its store recorded and finished (Docker is
shared), so a container started before names were recorded, or by a
Vapula that crashed before recording it, blocks restarts forever. This
report tells the operator which containers are which, so an unrecorded one
can be removed by hand instead of waited on. It never stops anything.

Usage on the controller host: PYTHONPATH=~/agent-fleet/controller python3 -m vapula.direct_containers NAME...
Prints one "NAME<TAB>STATE" line per name, STATE being:
  reattachable  an unfinished OpenCode turn has durable session and turn IDs
  live        an unfinished attempt owns it but cannot yet be reattached
  finished    its attempt is over: the running Vapula reaps it within a minute
  unrecorded  the store never named it: not reaped; remove it by hand if no
              Vapula thread or debugging session still needs it
"""

from __future__ import annotations

import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path


def default_db() -> Path:
    # Same resolution as vapula.__main__, which the unit runs.
    return Path(os.environ.get("VAPULA_DB")
                or Path.home() / ".local/state/vapula/vapula.db")


def classify(names: list[str], db: Path) -> dict[str, str]:
    """Each name's state; the store is opened read-only and never migrated."""
    if not db.exists():
        return {name: "unrecorded" for name in names}
    with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(attempts)")}
        durable = {"runtime", "endpoint", "key", "conversation", "opencode_user_id"} <= columns
        fields = ("container, finished_at, runtime, endpoint, key, conversation, opencode_user_id"
                  if durable else "container, finished_at")
        rows = conn.execute(f"SELECT {fields} FROM attempts WHERE container != ''").fetchall()
    states = {}
    for row in rows:
        name, finished = row[:2]
        if finished is not None:
            states[name] = "finished"
        elif durable and row[2] == "opencode" and all(row[3:]):
            states[name] = "reattachable"
        else:
            states[name] = "live"
    return {name: states.get(name, "unrecorded") for name in names}


def main(argv: list[str]) -> int:
    for name, state in classify(argv, default_db()).items():
        print(f"{name}\t{state}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
