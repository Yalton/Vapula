"""Orchestrator owner reporting through the Vapula Inbox (vap-b526.5).

Library module (wiring into the orchestrator runtime is tracked in vap-hca3):
- Blocks and owner decisions go to the Vapula Inbox immediately as ``ask_owner``
  questions (chunked into batches of <= MAX_ITEMS, each item carrying >= 2 options
  and exactly 1 recommendation), deduplicated per ``work_id`` against live open
  batches and exempt from 24 h Inbox expiry.
- Finished work accumulates in ``orchestrator_finished_buffer`` and is flushed as
  short digest batch(es) (chunked to fit ``MAX_BODY`` without dropping rows,
  atomically marked digested in the same transaction, and exempt from expiry).
- Separate principals (``orchestrator-blocks`` and ``orchestrator-digests``) isolate
  block/digest Inbox quotas from non-expiring ``owner-merge:`` PR handoffs, and a
  fixed ``ORCHESTRATOR_SCOPE`` ensures multi-repo batches are always readable via
  ``read_block_answers()``.
"""

from __future__ import annotations

import hashlib
import secrets
import time
from contextlib import closing
from dataclasses import dataclass
from typing import Sequence

from vapula import approvals

BLOCK_PRINCIPAL = "orchestrator-blocks"
DIGEST_PRINCIPAL = "orchestrator-digests"
ORCHESTRATOR_SCOPE = "orchestrator"
MAX_DIGEST_SUMMARY = 200
MAX_DIGEST_LINE = 400

DEFAULT_BLOCK_OPTIONS = (
    {"key": "unblock", "label": "I resolved the blocker — resume work", "rec": True},
    {"key": "reassign", "label": "Change approach or reassign", "rec": False},
    {"key": "cancel", "label": "Cancel this work item", "rec": False},
)


@dataclass(frozen=True)
class BlockedItem:
    work_id: str
    title: str
    reason: str
    repo: str = ""
    url: str = ""
    options: Sequence[dict] | None = None


@dataclass(frozen=True)
class FinishedItem:
    work_id: str
    title: str
    repo: str = ""
    pr_url: str = ""
    url: str = ""
    summary: str = ""


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[: limit - 3] + "..."


def _block_body(block: BlockedItem) -> list[str]:
    extras: list[str] = []
    if block.repo:
        extras.append(f"Repository: `{block.repo}`")
    if block.url:
        extras.append(f"Link: {block.url}")
    extra_len = sum(len(p) for p in extras)
    prefix = f"Work item `{block.work_id}` is blocked: "
    budget = max(32, approvals.MAX_BODY - extra_len - len(prefix))
    first = prefix + _truncate(block.reason, budget)
    return [first, *extras]


def _digest_line(row: dict) -> str:
    link = row["pr_url"] or row["url"]
    repo_part = f" ({row['repo']})" if row["repo"] else ""
    link_part = f" — {link}" if link else ""
    summary = _truncate(row["summary"], MAX_DIGEST_SUMMARY) if row["summary"] else ""
    summary_part = f": {summary}" if summary else ""
    line = f"- {row['work_id']}{repo_part}: {row['title']}{summary_part}{link_part}"
    return _truncate(line, MAX_DIGEST_LINE)


class OrchestratorReporter:
    """Reports orchestrator blocks and finished-work digests to the owner via Vapula's Inbox."""

    def __init__(self, store, *, clock=time.time):
        self.store = store
        self.clock = clock

    def report_blocks(
        self,
        blocks: Sequence[BlockedItem],
        *,
        label: str = "orchestrator",
        at: float | None = None,
    ) -> list[dict]:
        """Queue Inbox batch(es) for blocked/decision items not already in a live open batch.

        Returns the list of newly created batches (empty if all items already have a live batch).
        """
        if not blocks:
            return []
        ts = self.clock() if at is None else at

        # Deduplicate within the call by work_id and validate options upfront.
        deduped: list[tuple[BlockedItem, list[dict]]] = []
        seen_ids: set[str] = set()
        for block in blocks:
            if not block.work_id or not block.title:
                raise approvals.ApprovalError("work_id and title are required for blocked items")
            if block.work_id in seen_ids:
                continue
            seen_ids.add(block.work_id)
            opts = list(block.options) if block.options is not None else [dict(o) for o in DEFAULT_BLOCK_OPTIONS]
            if len(opts) < 2:
                raise approvals.ApprovalError("each blocked question must offer at least 2 options")
            if sum(1 for o in opts if o.get("rec")) != 1:
                raise approvals.ApprovalError("each blocked question must have exactly 1 recommended option")
            deduped.append((block, opts))

        session = {
            "id": BLOCK_PRINCIPAL,
            "instance_id": BLOCK_PRINCIPAL,
            "principal_id": BLOCK_PRINCIPAL,
            "repo": ORCHESTRATOR_SCOPE,
        }
        created: list[dict] = []
        with closing(self.store._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            marks = ",".join("?" for _ in deduped)
            live_rows = db.execute(
                f"SELECT a.work_id FROM orchestrator_active_blocks a "
                f"JOIN approval_batches b ON b.id = a.batch_id "
                f"WHERE a.work_id IN ({marks}) AND {approvals._LIVE} AND {approvals._OPEN}",
                [b.work_id for b, _ in deduped],
            ).fetchall()
            live_ids = {r["work_id"] for r in live_rows}
            pending = [(b, opts) for b, opts in deduped if b.work_id not in live_ids]
            if not pending:
                return []

            for start in range(0, len(pending), approvals.MAX_ITEMS):
                chunk = pending[start : start + approvals.MAX_ITEMS]
                items = [
                    {
                        "title": f"Blocked: {block.title}"[: approvals.MAX_TITLE],
                        "body": _block_body(block),
                        "options": opts,
                    }
                    for block, opts in chunk
                ]
                key_src = "\0".join(b.work_id for b, _ in chunk) + "\0" + secrets.token_hex(6)
                digest = hashlib.sha256(key_src.encode("utf-8")).hexdigest()[:32]
                _, batch = self.store._approval_create_in_tx(
                    db, session, items,
                    client_ref=f"{approvals.ORCH_BLOCK_PREFIX}{digest}",
                    label=label, at=ts,
                )
                for block, _ in chunk:
                    db.execute(
                        "INSERT INTO orchestrator_active_blocks (work_id, batch_id, created_at) "
                        "VALUES (?, ?, ?) "
                        "ON CONFLICT(work_id) DO UPDATE SET batch_id = excluded.batch_id, "
                        "created_at = excluded.created_at",
                        (block.work_id, batch["id"], ts),
                    )
                created.append(batch)
        return created

    def read_block_answers(self) -> list[dict]:
        """Read orchestrator block batches that still need to be acted on."""
        return self.store.approval_batches_for(BLOCK_PRINCIPAL, ORCHESTRATOR_SCOPE)

    def record_finished(self, item: FinishedItem, *, at: float | None = None) -> None:
        """Buffer a finished work item for the next short digest (never one message per bead).

        If the same work_id was already digested earlier (e.g. reopened and finished again),
        a new pending row is inserted. While still undigested, metadata and finished_at refresh.
        """
        if not item.work_id or not item.title:
            raise ValueError("work_id and title are required")
        ts = self.clock() if at is None else at
        with closing(self.store._connect()) as db, db:
            db.execute(
                "INSERT INTO orchestrator_finished_buffer "
                "(work_id, title, repo, pr_url, url, summary, finished_at, digest_batch_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, '') "
                "ON CONFLICT(work_id) WHERE digest_batch_id = '' DO UPDATE SET "
                "title = excluded.title, repo = excluded.repo, pr_url = excluded.pr_url, "
                "url = excluded.url, summary = excluded.summary, finished_at = excluded.finished_at",
                (item.work_id, item.title, item.repo, item.pr_url, item.url, item.summary, ts),
            )

    def pending_finished(self) -> list[dict]:
        """Finished items waiting to be included in the next digest."""
        with closing(self.store._connect()) as db:
            rows = db.execute(
                "SELECT * FROM orchestrator_finished_buffer "
                "WHERE digest_batch_id = '' ORDER BY finished_at, id",
            ).fetchall()
            return [{k: r[k] for k in r.keys()} for r in rows]

    def flush_digest(
        self,
        *,
        label: str = "orchestrator-digest",
        at: float | None = None,
    ) -> list[dict]:
        """Atomically flush pending finished items into short Inbox digest batch(es).

        Splits into multiple digests if the formatted lines exceed MAX_BODY so no item is
        silently truncated or lost. Each chunk creates its Inbox batch and marks only the
        included rows digested inside one BEGIN IMMEDIATE transaction.
        """
        ts = self.clock() if at is None else at
        session = {
            "id": DIGEST_PRINCIPAL,
            "instance_id": DIGEST_PRINCIPAL,
            "principal_id": DIGEST_PRINCIPAL,
            "repo": ORCHESTRATOR_SCOPE,
        }
        created: list[dict] = []
        with closing(self.store._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            raw_rows = db.execute(
                "SELECT * FROM orchestrator_finished_buffer "
                "WHERE digest_batch_id = '' ORDER BY finished_at, id",
            ).fetchall()
            rows = [{k: r[k] for k in r.keys()} for r in raw_rows]
            if not rows:
                return []

            # Pack rows into chunks whose joined text fits within MAX_BODY.
            chunks: list[tuple[list[dict], list[str]]] = []
            cur_rows: list[dict] = []
            cur_lines: list[str] = []
            cur_len = 0
            for r in rows:
                line = _digest_line(r)
                added = len(line) + (1 if cur_lines else 0)
                if cur_rows and cur_len + added > approvals.MAX_BODY:
                    chunks.append((cur_rows, cur_lines))
                    cur_rows, cur_lines, cur_len = [], [], 0
                cur_rows.append(r)
                cur_lines.append(line)
                cur_len += len(line) + (1 if len(cur_lines) > 1 else 0)
            if cur_rows:
                chunks.append((cur_rows, cur_lines))

            total_parts = len(chunks)
            for idx, (chunk_rows, chunk_lines) in enumerate(chunks, start=1):
                count = len(chunk_rows)
                noun = "item" if count == 1 else "items"
                part_suffix = f" ({idx}/{total_parts})" if total_parts > 1 else ""
                item = {
                    "title": f"Orchestrator digest: {count} finished {noun}{part_suffix}"[: approvals.MAX_TITLE],
                    "body": ["\n".join(chunk_lines)],
                    "options": [{"key": "ack", "label": "Noted", "rec": True}],
                }
                row_ids = [r["id"] for r in chunk_rows]
                digest = hashlib.sha256(
                    ",".join(str(i) for i in row_ids).encode("utf-8")
                ).hexdigest()[:32]
                _, batch = self.store._approval_create_in_tx(
                    db, session, [item],
                    client_ref=f"{approvals.ORCH_DIGEST_PREFIX}{digest}",
                    label=label, at=ts,
                )
                marks = ",".join("?" for _ in row_ids)
                db.execute(
                    f"UPDATE orchestrator_finished_buffer SET digest_batch_id = ? "
                    f"WHERE digest_batch_id = '' AND id IN ({marks})",
                    (batch["id"], *row_ids),
                )
                created.append(batch)
        return created
