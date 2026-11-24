"""Project Gitea issues into Beads. One way, always.

Gitea owns issue text, state, labels and the dependency graph. Beads owns every
runtime fact. Nothing in this module writes to Gitea, and nothing reads runtime
state back out of it, so a single fact never has two writers -- which is the
failure that produced the double-promotion bug this design replaces.
"""

from __future__ import annotations

import hashlib
import json
import sys

from . import beads

# Held on a bead while a blocker the fleet has no bead for is still open in
# Gitea: a human's issue, or one in a repository the fleet does not scan. bd
# cannot see such a blocker, so dispatch excludes this label instead.
WAITING_LABEL = "blocked:external"

# Bead ids in other repositories this projection linked as blockers, comma
# separated. A cross-repo link not listed here was made by hand and is kept.
CROSS_REPO_KEY = "gitea_cross_repo_blockers"


# The issue text a trusted label approved (vap-s9iz). A bead's title and
# description are the issue's title and body as projected, stored verbatim and
# never refreshed by sync; SNAPSHOT_KEY is their digest, so launch can tell
# both a later edit of the issue and any drift of the bead's own copy.
# SNAPSHOT_EVENT_KEY is the id of the label event the text was trusted under.
SNAPSHOT_KEY = "issue_snapshot"
SNAPSHOT_EVENT_KEY = "issue_snapshot_event"
BASE_LABEL_KEY = "issue_base_label"
# Held on a bead whose issue was edited after its snapshot: dispatch excludes
# it until a trusted user re-applies the agent label, which re-snapshots.
EDITED_LABEL = "hold:issue-edited"
# Why the bead is held, and the highest timeline event id seen when it was:
# only a trusted label event above that floor is known to postdate the edit.
HOLD_REASON_KEY = "issue_edit_hold"
HOLD_FLOOR_KEY = "issue_edit_floor"


def snapshot_digest(title, body):
    """Digest of an issue's title and body: any edit to the body counts, and
    any edit to the title but surrounding whitespace.

    The title is stripped because Gitea trims titles on save and `bd update
    --title` trims them too while `bd create` does not (both checked
    2026-10-13); the body round-trips byte for byte through both, CRLF,
    trailing whitespace and all (SnapshotRoundTripTests).
    """
    return hashlib.sha256(json.dumps([(title or "").strip(), body or ""]).encode()).hexdigest()


def resnapshot(bead_id, issue, event, *, previous_base_label=""):
    """Trust *issue*'s current text, as re-approved by label *event*.

    Text, digest and event go in one bd write; the hold label comes off only
    after it, so a failure part way leaves the bead held rather than launchable.
    """
    title, body = issue.get("title") or "", issue.get("body") or ""
    target = base_label(issue)
    beads.set_text(bead_id, title, body, **{
        SNAPSHOT_KEY: snapshot_digest(title, body), SNAPSHOT_EVENT_KEY: event,
        HOLD_REASON_KEY: "", HOLD_FLOOR_KEY: ""},
        **({BASE_LABEL_KEY: target} if target or previous_base_label else {}))
    beads.remove_label(bead_id, EDITED_LABEL)


# Tier labels the fleet no longer runs, and the tier each one now means.
# tier:local-small was the retired Nemotron tier: its tickets run on local.
# Gitea keeps the old labels; only their beads are relabelled.
LEGACY_TIERS = {"tier:claude": "tier:frontier", "tier:codex": "tier:frontier",
                "tier:local-coder": "tier:local", "tier:local-small": "tier:local"}


RETIRED_TIER = "tier:local-small"


def _declares(issue, name):
    return any((label.get("name") if isinstance(label, dict) else label) == name
               for label in issue.get("labels") or [])


def external_ref(repo, number):
    return f"gitea-{repo}#{number}"


def base_label(issue):
    """The ticket's target label, empty if absent or 'base:' if ambiguous."""
    labels = (label.get("name") if isinstance(label, dict) else label for label in issue.get("labels") or [])
    targets = {label for label in labels if isinstance(label, str) and label.startswith("base:")}
    if len(targets) > 1:
        return "base:"
    return next(iter(targets), "")


def tier_label(issue):
    """The issue's declared tier label, if it declares one."""
    for label in issue.get("labels") or []:
        name = label.get("name") if isinstance(label, dict) else label
        if name and name.startswith("tier:"):
            return LEGACY_TIERS.get(name, name)
    return None


def _has_tier(bead):
    return any(str(l).startswith("tier:") for l in (bead.get("labels") or []))


def _has_legacy_tier(bead):
    return any(str(label) in LEGACY_TIERS for label in (bead.get("labels") or []))


def _canonical_bead_tier(bead):
    for label in bead.get("labels") or []:
        name = str(label)
        if name.startswith("tier:"):
            return LEGACY_TIERS.get(name, name)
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
        retired = _declares(issue, RETIRED_TIER)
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
                if RETIRED_TIER in (known.get("labels") or []) or retired:
                    print(f"  {repo}#{issue['number']}: {RETIRED_TIER} is retired; {desired_tier} instead")
                # Replace only the tier; agent-stuck and other labels stay.
                kept = [l for l in known.get("labels") or [] if not str(l).startswith("tier:")]
                beads.set_labels(known["id"], [*kept, desired_tier])
            continue
        if retired:
            print(f"  {repo}#{issue['number']}: {RETIRED_TIER} is retired; {declared} instead")
        metadata = {"repo": repo, "issue": issue["number"],
                    SNAPSHOT_KEY: snapshot_digest(issue["title"], issue.get("body"))}
        if issue.get("trusted_label_event") is not None:
            metadata[SNAPSHOT_EVENT_KEY] = issue["trusted_label_event"]
        if target := base_label(issue):
            metadata[BASE_LABEL_KEY] = target
        if issue.get("maintenance_choice"):
            # The owner's answer to an owner-decision issue (fleet/maintenance_choice.py).
            metadata["maintenance_choice"] = issue["maintenance_choice"]
        ids[ref] = beads.create(
            issue["title"],
            body=issue.get("body") or "",
            external_ref=ref,
            metadata=metadata,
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


def _recorded_cross_repo(bead):
    value = (bead.get("metadata") or {}).get(CROSS_REPO_KEY) or ""
    return {bead_id for bead_id in str(value).split(",") if bead_id}


def link_blockers(repos, ids, blockers_by_ref, existing):
    """Mirror Gitea dependencies, from any of *repos*, onto the beads in *ids*.

    *blockers_by_ref* maps a bead's external reference to the issues blocking
    it, as (repo, number, state), or to None when they could not be read. A
    blocker with a bead becomes a bd link, so bd ready holds the work back. A
    blocker without one cannot be linked -- recording a link to a bead that
    does not exist would corrupt the graph -- so while it is open the bead
    carries WAITING_LABEL instead.
    """
    # Gitea repository names are case-insensitive; refs use the enrolled name.
    names = {repo.lower(): repo for repo in repos}
    refs_by_id = {bead["id"]: ref for ref, bead in existing.items()}
    for ref, bead_id in ids.items():
        try:
            _link_one(ref, bead_id, ids, blockers_by_ref, existing, names, refs_by_id)
        except Exception as exc:  # noqa: BLE001 - one bead, not the whole scan
            print(f"  {ref}: blocker links not updated ({exc})", file=sys.stderr)


def _link_one(ref, bead_id, ids, blockers_by_ref, existing, names, refs_by_id):
    known = existing.get(ref) or {}
    found = blockers_by_ref.get(ref, [])
    if found is None:
        # Unknown is not "none": the links and label stay as they were. A bead
        # new this scan has neither yet, so it is held until a scan reads them.
        if not known:
            beads.add_label(bead_id, WAITING_LABEL)
        return
    own = ref[:ref.rindex("#") + 1]
    recorded = _recorded_cross_repo(known)
    wanted, cross, waiting = set(), set(), False
    for owner, number, state in found:
        blocker_ref = external_ref(names.get(owner.lower(), owner), number)
        if blocker_ref in ids:
            wanted.add(ids[blocker_ref])
            if not blocker_ref.startswith(own):
                cross.add(ids[blocker_ref])
        elif state == "open":
            waiting = True
    # Recorded before linking, so a crash between the two never leaves a link
    # this projection made looking hand-made.
    if cross - recorded:
        beads.set_metadata(bead_id, **{CROSS_REPO_KEY: ",".join(sorted(recorded | cross))})
    # Each dep add is a Dolt write, and any write makes the scanner list the
    # fleet again (vap-nbzp), so a link the bead's row already has is skipped.
    # bd list leaves `dependencies` out for a bead with none, so a row without
    # it, or a row for some other bead, skips nothing and every link is added.
    # The row is this pass's listing, and nothing in the pass removes a link
    # it still wants, so a skip never leaves a wanted link missing.
    linked = set()
    if known.get("id") == bead_id:
        linked = {dep.get("depends_on_id") for dep in known.get("dependencies") or []
                  if dep.get("type") == "blocks"}
    for target in sorted(wanted - linked):
        beads.dep_add(bead_id, target)
    # A dependency deleted in Gitea must release the bd link, or the issue
    # stays held. Only links this projection could have made are dropped: any
    # to a bead of the same repository, as before, and cross-repo ones it
    # recorded.
    for dep in known.get("dependencies") or []:
        target = dep.get("depends_on_id")
        if dep.get("type") == "blocks" and target not in wanted \
                and (refs_by_id.get(target, "").startswith(own) or target in recorded):
            beads.dep_remove(bead_id, target)
    if recorded - cross:
        beads.set_metadata(bead_id, **{CROSS_REPO_KEY: ",".join(sorted(cross))})
    labelled = WAITING_LABEL in (known.get("labels") or [])
    if waiting and not labelled:
        beads.add_label(bead_id, WAITING_LABEL)
    elif labelled and not waiting:
        beads.remove_label(bead_id, WAITING_LABEL)
