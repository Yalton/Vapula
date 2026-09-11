"""The fleet's only route to the bd CLI.

Beads owns every runtime scheduling fact: what is ready, who claimed it, how many
attempts it has had, and which Canvas conversation is working it. Keeping all bd
invocations here means the queue has one client rather than shelling out from
wherever it is convenient.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

BD_BIN = os.environ.get(
    "BD_BIN",
    next(
        (
            p
            for p in (
                "/home/openhands/.openhands/agent-tools/bd",
                str(Path.home() / ".local/bin/bd"),
            )
            if Path(p).exists()
        ),
        "bd",
    ),
)

# One central database for every project, rather than a .beads/ directory
# committed into each repository: the queue is projected from Gitea, so it is
# rebuildable rather than precious, and agents never commit queue state into the
# repository they are working in.
DB_DIR = Path(os.environ.get("FLEET_BEADS_DIR") or "/home/openhands/.openhands/beads/fleet")


def run(args, *, actor=None):
    """Invoke bd and return stdout. Global flags precede the subcommand."""
    command = [BD_BIN, "-C", str(DB_DIR)]
    if actor:
        command += ["--actor", actor]
    command += args
    result = subprocess.run(command, capture_output=True, text=True, check=True)
    return result.stdout


def run_json(args, *, actor=None):
    """bd prints nothing at all for some empty results, which json.loads rejects."""
    out = run(args + ["--json"], actor=actor).strip()
    if not out:
        return []
    return json.loads(out)


def list_all():
    """Every bead, including closed ones.

    `bd list` hides closed issues by default. The sync needs them: a bead closed
    because its work merged must not be recreated from the still-open Gitea issue
    on the next scan.
    """
    return run_json(["list", "--all"])


def index_by_external_ref():
    return {
        bead["external_ref"]: bead
        for bead in list_all()
        if bead.get("external_ref")
    }
