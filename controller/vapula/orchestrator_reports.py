"""Orchestrator owner reporting through the Vapula Inbox (vap-b526.5).

- Blocks and owner decisions go to the Vapula Inbox immediately as ``ask_owner``
  questions (one batch, each item carrying options and a recommendation).
- Finished work accumulates in ``orchestrator_finished_buffer`` and is flushed as a
  single short digest batch rather than one message per bead.
"""

from __future__ import annotations

import hashlib
import time
from contextlib import closing
from dataclasses import dataclass
from typing import Sequence

from vapula import approvals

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


class OrchestratorReporter:
    """Reports orchestrator blocks and finished-work digests to the owner via Vapula's Inbox."""

    def __init__(self, store, *, clock=time.time):
        self.store = store
        self.clock = clock

    def report_blocks(
        self,
        blocks: Sequence[BlockedItem],
        *,
        batch_key: str | None = None,
        repo: str = "",
        label: str = "orchestrator",
        at: float | None = None,
    ) -> dict | None:
        """Queue one Inbox batch for blocked/decision items, each with options and a recommendation."""
        if not blocks:
            return None
        ts = self.clock() if at is None else at
        items = []
        for block in blocks:
            opts = list(block.options) if block.options is not None else [dict(o) for o in DEFAULT_BLOCK_OPTIONS]
            if len(opts) < 2:
                raise approvals.ApprovalError("each blocked question must offer at least 2 options")
            if sum(1 for o in opts if o.get("rec")) != 1:
                raise approvals.ApprovalError("each blocked question must have exactly 1 recommended option")
            body = [
                f"Work item `{block.work_id}` is blocked: {block.reason}",
            ]
            if block.repo:
                body.append(f"Repository: `{block.repo}`")
            if block.url:
                body.append(f"Link: {block.url}")
            items.append({
                "title": f"Blocked: {block.title}"[:approvals.MAX_TITLE],
                "body": body,
                "options": opts,
            })

        key_src = batch_key if batch_key else "\0".join(f"{b.work_id}:{b.reason}" for b in blocks)
        digest = hashlib.sha256(key_src.encode("utf-8")).hexdigest()[:32]
        batch_repo = repo or (blocks[0].repo if len({b.repo for b in blocks}) == 1 else "")
        session = {
            "id": "orchestrator",
            "instance_id": "orchestrator",
            "principal_id": "orchestrator",
            "repo": batch_repo,
        }
        _, batch = self.store.approval_create(
            session, items, client_ref=f"orch-block:{digest}", label=label, at=ts,
        )
        return batch

    def record_finished(self, item: FinishedItem, *, at: float | None = None) -> None:
        """Buffer a finished work item for the next short digest (never one message per bead)."""
        if not item.work_id or not item.title:
            raise ValueError("work_id and title are required")
        ts = self.clock() if at is None else at
        with closing(self.store._connect()) as db, db:
            db.execute(
                "INSERT INTO orchestrator_finished_buffer "
                "(work_id, title, repo, pr_url, url, summary, finished_at, digest_batch_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, '') "
                "ON CONFLICT(work_id) DO UPDATE SET "
                "title = excluded.title, repo = excluded.repo, pr_url = excluded.pr_url, "
                "url = excluded.url, summary = excluded.summary "
                "WHERE orchestrator_finished_buffer.digest_batch_id = ''",
                (item.work_id, item.title, item.repo, item.pr_url, item.url, item.summary, ts),
            )

    def pending_finished(self) -> list[dict]:
        """Finished items waiting to be included in the next digest."""
        with closing(self.store._connect()) as db:
            rows = db.execute(
                "SELECT * FROM orchestrator_finished_buffer "
                "WHERE digest_batch_id = '' ORDER BY finished_at, work_id",
            ).fetchall()
            return [{k: r[k] for k in r.keys()} for r in rows]

    def flush_digest(
        self,
        *,
        repo: str = "",
        label: str = "orchestrator-digest",
        at: float | None = None,
    ) -> dict | None:
        """Flush all pending finished items into one short Inbox digest batch; returns None if empty."""
        rows = self.pending_finished()
        if not rows:
            return None
        ts = self.clock() if at is None else at
        count = len(rows)
        noun = "item" if count == 1 else "items"
        lines = []
        for r in rows:
            link = r["pr_url"] or r["url"]
            repo_part = f" ({r['repo']})" if r["repo"] else ""
            link_part = f" — {link}" if link else ""
            summary_part = f": {r['summary']}" if r["summary"] else ""
            lines.append(f"- {r['work_id']}{repo_part}: {r['title']}{summary_part}{link_part}")
        body_text = "\n".join(lines)[:approvals.MAX_BODY]
        item = {
            "title": f"Orchestrator digest: {count} finished {noun}"[:approvals.MAX_TITLE],
            "body": [body_text],
            "options": [
                {"key": "ack", "label": "Noted", "rec": True},
            ],
        }
        digest = hashlib.sha256("\0".join(r["work_id"] for r in rows).encode("utf-8")).hexdigest()[:32]
        batch_repo = repo or (rows[0]["repo"] if len({r["repo"] for r in rows}) == 1 else "")
        session = {
            "id": "orchestrator",
            "instance_id": "orchestrator",
            "principal_id": "orchestrator",
            "repo": batch_repo,
        }
        _, batch = self.store.approval_create(
            session, [item], client_ref=f"orch-digest:{digest}", label=label, at=ts,
        )
        work_ids = [r["work_id"] for r in rows]
        marks = ",".join("?" for _ in work_ids)
        with closing(self.store._connect()) as db, db:
            db.execute(
                f"UPDATE orchestrator_finished_buffer SET digest_batch_id = ? "
                f"WHERE digest_batch_id = '' AND work_id IN ({marks})",
                (batch["id"], *work_ids),
            )
        return batch
