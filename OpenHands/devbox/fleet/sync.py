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


def tier_label(issue):
    """The issue's declared tier label, if it declares one."""
    for label in issue.get("labels") or []:
        name = label.get("name") if isinstance(label, dict) else label
        if name and name.startswith("tier:"):
            return {"tier:claude": "tier:frontier", "tier:codex": "tier:frontier",
                    "tier:local-coder": "tier:local"}.get(name, name)
    return None


def _has_tier(bead):
    return any(str(l).startswith("tier:") for l in (bead.get("labels") or []))


def _has_legacy_tier(bead):
    return any(str(label) in {"tier:claude", "tier:codex", "tier:local-coder"}
               for label in (bead.get("labels") or []))


def _canonical_bead_tier(bead):
    for label in bead.get("labels") or []:
        name = str(label)
        if name.startswith("tier:"):
            return {"tier:claude": "tier:frontier", "tier:codex": "tier:frontier",
                    "tier:local-coder": "tier:local"}.get(name, name)
    return None


def _has_attempts(bead):
    """True once any worker has run the bead at any tier. Escalation only ever
    follows attempts, so a bead with none cannot have been escalated."""
    return any(str(key).startswith("attempts_") and value not in (None, "", 0, "0")
               for key, value in (bead.get("metadata") or {}).items())


def sync_repo(repo, issues, blockers_for, existing, default_tier="local"):
    """Upsert *issues* as beads and mirror their dependencies.

    Returns a mapping of external reference to bead id for everything in the
    synced set, so the caller can resolve beads without a second lookup.
    """
    ids = {}

    for issue in issues:
        ref = external_ref(repo, issue["number"])
        known = existing.get(ref)
        declared = tier_label(issue)
        if known:
            # Closed beads are left closed. A bead closes when its work merges,
            # which does not close the Gitea issue, so an open Gitea issue is not
            # evidence that the work is outstanding.
            ids[ref] = known["id"]
            # A tier declared after the bead existed still takes effect, but a
            # tier escalation has already set is never overwritten: re-reading
            # Gitea every scan would undo every escalation on the next pass.
            # A bead nobody has attempted cannot have been escalated, so a
            # differing label added late is adopted until its first attempt.
            desired_tier = declared or _canonical_bead_tier(known)
            # Only an idle bead qualifies. on_launch increments attempts_*
            # before the worker starts, so the only gap is claim to launch.
            relabel = declared and declared != _canonical_bead_tier(known) \
                and not _has_attempts(known) and known.get("status") == "open" \
                and not known.get("assignee")
            if desired_tier and (not _has_tier(known) or _has_legacy_tier(known) or relabel):
                # Replace only the tier; agent-stuck and other labels stay.
                kept = [l for l in known.get("labels") or [] if not str(l).startswith("tier:")]
                beads.set_labels(known["id"], [*kept, desired_tier])
            continue
        ids[ref] = beads.create(
            issue["title"],
            body=issue.get("body") or "",
            external_ref=ref,
            metadata={"repo": repo, "issue": issue["number"]},
            labels=[declared or f"tier:{default_tier}"],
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

    refs_by_id = {bead["id"]: ref for ref, bead in existing.items()}
    for issue in issues:
        ref = external_ref(repo, issue["number"])
        wanted = set()
        for blocker in blockers_for(issue["number"]):
            blocker_ref = external_ref(repo, blocker)
            if blocker_ref not in ids:
                # The blocker is not agent-labelled, or lives elsewhere. Recording
                # a link to a bead that does not exist would corrupt the graph.
                continue
            wanted.add(ids[blocker_ref])
            beads.dep_add(ids[ref], ids[blocker_ref])
        # A dependency deleted in Gitea must release the bd link, or the issue
        # stays held. Only links this projection could have made are dropped.
        for dep in (existing.get(ref) or {}).get("dependencies") or []:
            target = dep.get("depends_on_id")
            if dep.get("type") == "blocks" and target not in wanted \
                    and refs_by_id.get(target, "").startswith(prefix):
                beads.dep_remove(ids[ref], target)

    return ids
