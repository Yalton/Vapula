"""The fleet's only route to the bd CLI.

Beads owns every runtime scheduling fact: what is ready, who claimed it, how many
attempts it has had, and which worker conversation is working it. Keeping all bd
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


# No bd call should ever be able to hang a scan. Every invocation here is a
# local query against a small database; if one takes longer than this something
# is wrong and failing loudly beats blocking the fleet.
TIMEOUT_SECONDS = int(os.environ.get("FLEET_BD_TIMEOUT", "60"))


class BdError(subprocess.CalledProcessError):
    """A failed bd call whose message carries bd's own reason.

    CalledProcessError's message omits stderr, so fail-open reports such as
    QUEUE UNAVAILABLE could not tell a missing database from Dolt being down.
    """

    def __str__(self):
        reason = next((line.strip() for line in (self.stderr or "").splitlines()
                       if line.strip()), "")
        return f"{super().__str__()}: {reason}" if reason else super().__str__()


def run(args, *, actor=None):
    """Invoke bd and return stdout. Global flags precede the subcommand."""
    command = [BD_BIN, "-C", str(DB_DIR)]
    if actor:
        command += ["--actor", actor]
    command += args
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=True,
                                timeout=TIMEOUT_SECONDS)
    except subprocess.CalledProcessError as exc:
        raise BdError(exc.returncode, exc.cmd, exc.output, exc.stderr) from None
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


def _first(rows):
    """bd returns a list for some commands and a bare object for others."""
    if isinstance(rows, dict):
        return rows
    return rows[0] if rows else None


def create(title, *, body, external_ref, metadata, labels=None):
    # --flag=value: a title or body starting with "-" must not parse as a flag.
    args = [
        "create", f"--title={title}",
        f"--description={body}",
        "--external-ref", external_ref,
        "--metadata", json.dumps(metadata, sort_keys=True),
    ]
    if labels:
        args += ["-l", ",".join(labels)]
    return _first(run_json(args))["id"]


def set_metadata(bead_id, **fields):
    args = ["update", bead_id]
    for key, value in sorted(fields.items()):
        args += ["--set-metadata", f"{key}={value}"]
    run_json(args)


def set_text(bead_id, title, body, **fields):
    """Replace a bead's title and description, and set metadata, in one write."""
    args = ["update", bead_id, f"--title={title}", f"--description={body}"]
    for key, value in sorted(fields.items()):
        args += ["--set-metadata", f"{key}={value}"]
    run_json(args)


def close(bead_id):
    """Close a mirror on its worker's behalf.

    The worker claims its mirror under its own actor and the scanner closes
    it, so the assignee is never the actor here. bd >= 1.3 refuses that
    without --force. Fleet mirrors are never pinned or gated, the other
    things --force overrides.
    """
    run_json(["close", bead_id, "--force"])


def reopen(bead_id):
    """Return a bead to the queue, assignee and all.

    Clearing the assignee is not cosmetic: `bd ready --claim` skips any bead
    that already has one, even an open bead, so reopening without clearing it
    strands the work forever -- ready lists it, claim refuses it, and nothing
    ever picks it up again.

    bd >= 1.3 refuses `assign <id> ""` on another actor's live in_progress
    claim, and the fleet always reopens on a dead or abandoned worker's
    behalf. `unclaim --force` releases it and resets status, assignee,
    started_at and the lease in one step -- exactly the pre-claim state.
    """
    try:
        run_json(["unclaim", bead_id, "--force"])
        return
    except subprocess.CalledProcessError:
        # bd 1.2.2 has no `unclaim` (and never refuses the assign below, though
        # it leaves started_at behind); bd 1.3 refuses `unclaim` for a bead
        # with no assignee, where the assign below is not refused either.
        pass
    run_json(["assign", bead_id, ""])
    # `update --status open` reports an error for an already-open stale claim;
    # assignee clearing above is still the essential recovery action.
    try:
        run_json(["update", bead_id, "--status", "open"])
    except subprocess.CalledProcessError:
        pass


def dep_add(blocked_id, blocker_id):
    """Record that *blocked_id* depends on *blocker_id*, matching bd's argument
    order: `bd dep add <blocked> <blocker>`."""
    run_json(["dep", "add", blocked_id, blocker_id])


def dep_remove(blocked_id, blocker_id):
    """Undo dep_add: `bd dep remove <blocked> <blocker>`."""
    run_json(["dep", "remove", blocked_id, blocker_id])


def ready(*, labels=None, exclude_labels=None):
    """Ready work, read-only. Used by dry runs, which must not mutate the queue."""
    args = ["ready"]
    for label in labels or []:
        args += ["--label", label]
    for label in exclude_labels or []:
        args += ["--exclude-label", label]
    rows = run_json(args)
    return rows if isinstance(rows, list) else [rows]


def ready_claim(*, actor, labels=None, exclude_labels=None):
    """Atomically claim the first ready bead, or None if there is none.

    This is the whole claiming mechanism. bd applies blocker-aware semantics and
    the claim in one transaction, so two scanners cannot take the same bead and
    there is no assignment race to lose.
    """
    args = ["ready", "--claim"]
    for label in labels or []:
        args += ["--label", label]
    for label in exclude_labels or []:
        args += ["--exclude-label", label]
    return _first(run_json(args, actor=actor))


def set_labels(bead_id, labels):
    """Replace a bead's labels. Used by escalation, which moves a tier rather
    than accumulating one."""
    run_json(["update", bead_id, "--set-labels", ",".join(labels)])


def add_label(bead_id, label):
    """Add one label, leaving the tier and every other label in place."""
    run_json(["update", bead_id, "--add-label", label])


def remove_label(bead_id, label):
    run_json(["update", bead_id, "--remove-label", label])


def reopen_closed(bead_id):
    """Return a closed bead to open and unclaimed (a repo bead the fleet works again).

    `bd reopen` keeps the assignee the bead was closed with, and `bd ready
    --claim` skips any bead that has one, so the claim is cleared too.
    """
    run_json(["reopen", bead_id])
    reopen(bead_id)


def set_description(bead_id, body):
    run_json(["update", bead_id, "-d", body])
