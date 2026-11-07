"""Validate and publish worker discoveries without following untrusted files."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from fleet import maintenance, project, server_beads

DISCOVERIES_FILE = ".fleet-discoveries.json"
LABEL = "agent"

DISCOVERY_MARKER = "<!-- fleet-discovery:"
MAINTENANCE_DISCOVERY_RULE = (
    f"Do not write {DISCOVERIES_FILE} for maintenance work: report your finding "
    "only in the outcome file, and the controller records it on this issue.")


def discovery_refusal(bead):
    """Why this bead's worker may not file discoveries, or None if it may.

    Discoveries become dispatched `agent` issues. Two sources turned that into
    an unbounded chain (vap-unyb): a maintenance worker restating its verdict
    as a discovery, and a discovery-born issue whose worker, with nothing to
    change, filed its own conclusion as yet another discovery. Maintenance
    reports through its outcome file instead, and discoveries are one level
    deep: an issue that was itself a discovery files none.
    """
    metadata = bead.get("metadata") or {}
    body = bead.get("description") or ""
    if metadata.get("maintenance_issue") == "yes" or maintenance.is_maintenance_issue(body):
        return "maintenance work reports through its outcome file"
    if DISCOVERY_MARKER in body:
        return "this issue was itself filed as a discovery"
    return None


def ingest_discoveries(workspace, repo, token, source=None, refuse=None, *, gitea, agent_tier=None):
    """File a worker's credential-free JSON file as labeled Gitea issues, or,
    for a run of a repo bead (*source* is (database, bead id)), as child beads
    of that bead on the beads server.

    A child inherits its parent's agent pin through the parent chain, so its
    tier label is the pinned agent's (*agent_tier*(agent id)), not the one the
    worker asked for (vap-3egc): a worker under an epic pinned to a frontier
    agent that files a "local" discovery must not leave a tier:local label that
    any later reader takes for where the work runs.

    With *refuse* (a reason), the file is discarded unread: it must neither
    reach Gitea nor be left in the candidate where it could be committed.
    """
    path = Path(workspace) / DISCOVERIES_FILE
    if refuse:
        if path.is_symlink() or path.exists():
            # unlink removes a symlink itself, never the file it points at.
            path.unlink()
            print(f"  {repo}: discarded worker discoveries ({refuse})")
        return []
    if path.is_symlink():
        # The worker owns this path; following it would let the controller
        # read an arbitrary host file into a Gitea issue.
        raise RuntimeError(f"invalid {DISCOVERIES_FILE}: symlink")
    if not path.is_file():
        return []
    try:
        # O_NOFOLLOW also refuses a link swapped in after the check above.
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), encoding="utf-8") as handle:
            if os.fstat(handle.fileno()).st_size > 32_768:
                raise RuntimeError(f"invalid {DISCOVERIES_FILE}: file too large")
            rows = json.loads(handle.read())
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"invalid {DISCOVERIES_FILE}: {exc.__class__.__name__}") from None
    if not isinstance(rows, list) or len(rows) > 20:
        raise RuntimeError(f"invalid {DISCOVERIES_FILE}: expected a list")
    normalized = []
    for row in rows:
        if set(row) - {"title", "body", "tier"} or not isinstance(row.get("title"), str):
            raise RuntimeError(f"invalid {DISCOVERIES_FILE}: invalid entry")
        title, body = row["title"].strip(), row.get("body", "")
        tier = row.get("tier", "frontier")
        if tier == project.RETIRED_TIER:
            # A worker prompted before the local-small tier was retired may
            # still name it; its work runs on local, like a tier:local-small label.
            tier = "local"
        if not title or len(title) > 120 or not isinstance(body, str) or len(body) > 4000 or tier not in project.TIERS:
            raise RuntimeError(f"invalid {DISCOVERIES_FILE}: invalid entry")
        normalized.append({"title": title, "body": body.strip(), "tier": tier})
    if source:
        mark = server_beads.handoff_mark(*source) if normalized else None
        pinned = agent_tier(mark[1]) if mark and mark[0] == "agent" and agent_tier else None
        created = []
        for row in normalized:
            ref = "fleet-discovery:" + hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()
            child = server_beads.file_child(*source, row["title"], row["body"],
                                            labels=[f"tier:{pinned or row['tier']}"], ref=ref)
            if child:
                created.append(child)
        path.unlink()
        return created
    labels = {label.get("name"): label.get("id") for label in (gitea(f"/repos/{repo}/labels?limit=100", token) or [])}
    existing = []
    # A controller retry after an ambiguous issue POST is safe only if it sees
    # every earlier marker, not merely the first page of an active repository.
    for page in range(1, 101):
        found = gitea(f"/repos/{repo}/issues?state=open&labels={LABEL}&limit=50&page={page}", token) or []
        existing.extend(found)
        if len(found) < 50:
            break
    else:
        raise RuntimeError(f"{repo} discovery lookup exceeded 100 pages")
    created = []
    for row in normalized:
        tier = row["tier"]
        ids = [labels.get(LABEL), labels.get(f"tier:{tier}")]
        if not all(ids):
            raise RuntimeError(f"{repo} is missing discovery labels")
        marker = DISCOVERY_MARKER + hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest() + " -->"
        if any(marker in (issue.get("body") or "") for issue in existing):
            continue
        issue = gitea(f"/repos/{repo}/issues", token, "POST", {"title": row["title"], "body": row["body"] + "\n\n" + marker, "labels": ids})
        created.append(issue)
        # Duplicate rows in one worker file must not become duplicate issues.
        existing.append({"body": row["body"] + "\n\n" + marker})
    path.unlink()
    return created
