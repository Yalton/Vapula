"""Say what Messenger's store knows about each running fleet-direct container.

deploy.sh defers a Messenger restart while any fleet-direct-* container runs.
Messenger reaps only containers its store recorded and finished (Docker is
shared), so a container started before names were recorded, or by a
Messenger that crashed before recording it, blocks restarts forever. This
report tells the operator which containers are which, so an unrecorded one
can be removed by hand instead of waited on. It never stops anything.

Usage on devhost: PYTHONPATH=~/agent-fleet/controller python3 -m messenger.direct_containers NAME...
Prints one "NAME<TAB>STATE" line per name, STATE being:
  live        an unfinished attempt owns it: a real direct task, wait for it
  finished    its attempt is over: the running Messenger reaps it within a minute
  unrecorded  the store never named it: not reaped; remove it by hand if no
              Messenger thread or debugging session still needs it
"""

from __future__ import annotations

import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path


def default_db() -> Path:
    # Same resolution as messenger.__main__, which the unit runs.
    return Path(os.environ.get("FLEET_MESSENGER_DB")
                or Path.home() / ".local/state/fleet-messenger/messenger.db")


def classify(names: list[str], db: Path) -> dict[str, str]:
    """Each name's state; the store is opened read-only and never migrated."""
    if not db.exists():
        return {name: "unrecorded" for name in names}
    with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as conn:
        rows = conn.execute("SELECT container, finished_at FROM attempts WHERE container != ''").fetchall()
    live = {container for container, finished in rows if finished is None}
    recorded = {container for container, _ in rows}
    return {name: "live" if name in live else "finished" if name in recorded else "unrecorded"
            for name in names}


def main(argv: list[str]) -> int:
    for name, state in classify(argv, default_db()).items():
        print(f"{name}\t{state}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
