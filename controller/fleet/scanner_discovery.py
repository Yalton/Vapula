"""Validate and publish worker discoveries without following untrusted files."""

from __future__ import annotations

import hashlib
import json
import os
import re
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


WAITS_KEY = "waits_for"  # the open beads a bead-run discovery must wait for (vap-ga1b)
MAX_WAITS = 10
_BEAD_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def _waits(value):
    """The bead ids in a row's waits_for. Anything else is dropped: a worker's slip in
    naming them must not cost the discovery, and an id is later a bd argument."""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and _BEAD_ID.fullmatch(item)][:MAX_WAITS]


# Likely-duplicate test for bead discoveries (vap-5som). Missing a duplicate costs one
# no-op bead; merging two different problems loses one, so every rule needs two signals.
_TITLE_WORD = re.compile(r"[a-z0-9]+")
_FILE_NAME = re.compile(r"(?<![\w.-])(?:[\w.-]+/)*([\w-]{2,}(?:\.[\w-]+)*\.[A-Za-z][A-Za-z0-9]{0,4})(?![\w/])")
_QUOTED = re.compile(r"""(?<!\w)(["'`])([^"'`\n]{8,200})\1(?!\w)""")
_FILLER = frozenset("a an the in of to for and or is are on with that this it its there".split())
DUPLICATE_TITLE_WORDS = 3  # an equal title shorter than this ("Fix tests") says too little
DUPLICATE_OVERLAP = 0.6  # shared title words over all title words, with a shared file name


# A name in code: dotted (tally.totals.totals_by_category), with an underscore, or called.
_IDENTIFIER = re.compile(r"(?<![\w.])([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)(\()?")
IDENTIFIER_LENGTH = 3  # the last part of a name; shorter ("e.g", "i.e") is prose
_OPTION = re.compile(r"(?<![\w-])--[a-z][\w-]*")  # --json and --csv are two pieces of work


def _traits(title, text):
    words = [word for word in _TITLE_WORD.findall(title.lower()) if word not in _FILLER]
    both = f"{title}\n{text}"
    quotes = {" ".join(match.group(2).lower().split()) for match in _QUOTED.finditer(both)}
    return (words, {name.lower() for name in _FILE_NAME.findall(both)},
            {quote for quote in quotes if len(quote.split()) >= 3})


def _named(title):
    """(file paths, identifiers and command-line options) a title names, lower case. An
    identifier is kept by its last part, so `tally.totals.totals_by_category` and
    `totals_by_category()` are one."""
    paths = {match.group(0).lower() for match in _FILE_NAME.finditer(title)}
    names = {option.lower() for option in _OPTION.findall(title)}
    for match in _IDENTIFIER.finditer(_FILE_NAME.sub(" ", title)):
        name, called = match.groups()
        last = name.rsplit(".", 1)[-1].lower()
        if ("." in name or "_" in name or called) and len(last.strip("_")) >= IDENTIFIER_LENGTH:
            names.add(last)
    return paths, names


def _same_path(one, other):
    """tally/query.py is query.py and src/tally/query.py, never scripts/query.py."""
    short, full = sorted((one, other), key=len)
    return full == short or full.endswith("/" + short)


def _title_covers(title, other_title):
    """Whether *other_title* names every file, identifier and option *title* names, with
    at least one file and one of the others (vap-j0fp). A title that names something the other does
    not may be about more, so it is never folded into it."""
    paths, names = _named(title)
    other_paths, other_names = _named(other_title)
    return bool(paths and names and names <= other_names
                and all(any(_same_path(path, other) for other in other_paths) for path in paths))


def duplicate_of(row, peers):
    """The first of *peers* (bead rows) that likely reports the same problem as *row*, or None.

    The same problem means: an equal title of at least DUPLICATE_TITLE_WORDS words whose
    file names do not contradict; or a shared file name together with either mostly the
    same title words or the same quoted text of three words or more; or a title whose
    files and code identifiers, at least one of each, are all named in the peer's title.
    """
    words, files, quotes = _traits(row["title"], row.get("body") or "")
    _, names = _named(row["title"])
    for peer in peers:
        peer_title = peer.get("title") or ""
        other_words, other_files, other_quotes = _traits(peer_title, peer.get("description") or "")
        _, other_names = _named(peer_title)
        shared_file = bool(files & other_files)
        if words == other_words:
            if len(words) >= DUPLICATE_TITLE_WORDS and (shared_file or not (files and other_files)):
                return peer
            continue
        union = set(words) | set(other_words)
        overlap_ok = not ((names - other_names) and (other_names - names))
        if shared_file and (quotes & other_quotes
                            or (overlap_ok and len(set(words) & set(other_words)) >= DUPLICATE_OVERLAP * len(union))):
            return peer
        if _title_covers(row["title"], peer_title):
            return peer
    return None


def ingest_discoveries(workspace, repo, token, source=None, refuse=None, *, gitea, agent_tier=None):
    """File a worker's credential-free JSON file as labeled Gitea issues, or,
    for a run of a repo bead (*source* is (database, bead id)), as beads on the
    beads server: beside that bead, blocked by it and by the open beads the row
    names in `waits_for` (server_beads.file_discovered, vap-ga1b). A bead with no
    parent has top-level discoveries, which carry its fleet, agent or team mark
    and usage override so intake routes them as it routed their source (vap-jwbi).
    A row an open bead beside it already covers becomes a note on that bead
    (duplicate_of).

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
    normalized, waits = [], []
    for row in rows:
        if not isinstance(row, dict) or set(row) - {"title", "body", "tier", WAITS_KEY} or not isinstance(row.get("title"), str):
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
        waits.append(_waits(row.get(WAITS_KEY)))
    if source:
        mark = server_beads.handoff_mark(*source) if normalized else None
        pinned = agent_tier(mark[1]) if mark and mark[0] == "agent" and agent_tier else None
        database, source_id = source
        parent, marks, peers = None, [], []
        if normalized:
            record = server_beads.show(*source)
            if record is None:
                # Filed blind it could land top-level without its source's marks.
                raise RuntimeError(f"cannot read {source_id} to file its discoveries")
            parent = record.get("parent") or None
            if parent:
                peers = server_beads.open_children(database, parent)
            else:
                # No parent hands a mark down, so the bead carries its source's (vap-jwbi).
                # Children of the source are discoveries filed before it went top-level.
                marks = server_beads.carried_marks(record.get("labels"))
                peers = (server_beads.open_discoveries(database, source_id)
                         + server_beads.open_children(database, source_id))
            peers = list({peer.get("id"): peer for peer in peers if peer.get("id") != source_id}.values())
        created = []
        for row, after in zip(normalized, waits):
            # The reference covers title, body and tier only, as before waits_for existed.
            ref = "fleet-discovery:" + hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()
            # A peer with this reference is this row, filed by a try that failed later.
            twin = None if any(peer.get("external_ref") == ref for peer in peers) else duplicate_of(row, peers)
            if twin:
                if ref not in (twin.get("notes") or ""):
                    server_beads.note(database, twin["id"], (
                        f"The worker of {source_id} found what looks like the same problem; no second "
                        f"bead was filed ({ref}).\n\n{row['title']}\n\n{row['body']}").strip())
                    twin["notes"] = f"{twin.get('notes') or ''}\n{ref}"
                print(f"  {repo} {source_id}: discovery {row['title']!r} is already {twin['id']}; noted there")
                continue
            child = server_beads.file_discovered(database, source_id, parent, row["title"], row["body"],
                                                 labels=[f"tier:{pinned or row['tier']}", *marks], ref=ref,
                                                 waits=after)
            if child:
                created.append(child)
                peers.append({"id": child, "title": row["title"], "description": row["body"],
                              "external_ref": ref})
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
