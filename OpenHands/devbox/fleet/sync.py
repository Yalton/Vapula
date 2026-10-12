"""Project Gitea issues into Beads. One way, always.

Gitea owns issue text, state, labels and the dependency graph. Beads owns every
runtime fact. Nothing in this module writes to Gitea, and nothing reads runtime
state back out of it, so a single fact never has two writers -- which is the
failure that produced the double-promotion bug this design replaces.
"""

from __future__ import annotations

from . import beads

# Held on a bead while a blocker the fleet has no bead for is still open in
# Gitea: a human's issue, or one in a repository the fleet does not scan. bd
# cannot see such a blocker, so dispatch excludes this label instead.
WAITING_LABEL = "blocked:external"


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


def sync_repo(repo, issues, existing, default_tier="local"):
    """Upsert *issues* as beads. Dependencies are linked by link_blockers once
    every repository has synced, since a blocker may live in another one.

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

    return ids


def link_blockers(repos, ids, blockers_by_ref, existing):
    """Mirror Gitea dependencies, from any of *repos*, onto the beads in *ids*.

    *blockers_by_ref* maps a bead's external reference to the issues blocking
    it, as (repo, number, state). A blocker with a bead becomes a bd link, so
    bd ready holds the work back. A blocker without one cannot be linked --
    recording a link to a bead that does not exist would corrupt the graph --
    so while it is open the bead carries WAITING_LABEL instead.
    """
    # Gitea repository names are case-insensitive; refs use the enrolled name.
    names = {repo.lower(): repo for repo in repos}
    prefixes = tuple(f"gitea-{repo}#" for repo in repos)
    refs_by_id = {bead["id"]: ref for ref, bead in existing.items()}
    for ref, bead_id in ids.items():
        wanted, waiting = set(), False
        for owner, number, state in blockers_by_ref.get(ref) or []:
            blocker_ref = external_ref(names.get(owner.lower(), owner), number)
            if blocker_ref in ids:
                wanted.add(ids[blocker_ref])
                beads.dep_add(bead_id, ids[blocker_ref])
            elif state == "open":
                waiting = True
        known = existing.get(ref) or {}
        # A dependency deleted in Gitea must release the bd link, or the issue
        # stays held. Only links this projection could have made are dropped.
        for dep in known.get("dependencies") or []:
            target = dep.get("depends_on_id")
            if dep.get("type") == "blocks" and target not in wanted \
                    and refs_by_id.get(target, "").startswith(prefixes):
                beads.dep_remove(bead_id, target)
        labelled = WAITING_LABEL in (known.get("labels") or [])
        if waiting and not labelled:
            beads.add_label(bead_id, WAITING_LABEL)
        elif labelled and not waiting:
            beads.remove_label(bead_id, WAITING_LABEL)
