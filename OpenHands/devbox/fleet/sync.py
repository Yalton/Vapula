"""Project Gitea issues into Beads. One way, always.

Gitea owns issue text, state, labels and the dependency graph. Beads owns every
runtime fact. Nothing in this module writes to Gitea, and nothing reads runtime
state back out of it, so a single fact never has two writers -- which is the
failure that produced the double-promotion bug this design replaces.
"""

from __future__ import annotations

from . import beads


def external_ref(repo, number):
    return f"gitea-{repo}#{number}"


def sync_repo(repo, issues, blockers_for, existing):
    """Upsert *issues* as beads and mirror their dependencies.

    Returns a mapping of external reference to bead id for everything in the
    synced set, so the caller can resolve beads without a second lookup.
    """
    ids = {}

    for issue in issues:
        ref = external_ref(repo, issue["number"])
        known = existing.get(ref)
        if known:
            # Closed beads are left closed. A bead closes when its work merges,
            # which does not close the Gitea issue, so an open Gitea issue is not
            # evidence that the work is outstanding.
            ids[ref] = known["id"]
            continue
        ids[ref] = beads.create(
            issue["title"],
            body=issue.get("body") or "",
            external_ref=ref,
            metadata={"repo": repo, "issue": issue["number"]},
        )

    # An issue that loses the agent label leaves scope. Its bead must close, or
    # it stays claimable forever: bd ready has no idea the issue was descoped.
    prefix = f"gitea-{repo}#"
    for ref, bead in existing.items():
        if not ref.startswith(prefix):
            continue  # another project's bead
        if ref in ids:
            continue  # still in scope
        if bead.get("status") == "closed":
            continue
        beads.close(bead["id"])

    for issue in issues:
        ref = external_ref(repo, issue["number"])
        for blocker in blockers_for(issue["number"]):
            blocker_ref = external_ref(repo, blocker)
            if blocker_ref not in ids:
                # The blocker is not agent-labelled, or lives elsewhere. Recording
                # a link to a bead that does not exist would corrupt the graph.
                continue
            beads.dep_add(ids[ref], ids[blocker_ref])

    return ids
