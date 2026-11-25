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
import sys
import time
from contextlib import closing
from dataclasses import dataclass
from typing import Sequence

from vapula import approvals, config, jobs, orchestrator_handoff

BLOCK_PRINCIPAL = "orchestrator-blocks"
DIGEST_PRINCIPAL = "orchestrator-digests"
ORCHESTRATOR_SCOPE = "orchestrator"
MAX_DIGEST_SUMMARY = 200
MAX_DIGEST_LINE = 400
# Raw thread states that represent genuine owner-facing blockers.
# usage-wait is deliberately excluded: daily brake / usage-gate waits never ask the Inbox (vap-b526.3).
BLOCKED_STATES = frozenset({"stalled", "needs-you", "failed"})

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
    thread_id: str = ""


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
                for (block, _), created_item in zip(chunk, batch["items"]):
                    db.execute(
                        "INSERT INTO orchestrator_active_blocks (work_id, batch_id, thread_id, item_id, created_at) "
                        "VALUES (?, ?, ?, ?, ?) "
                        "ON CONFLICT(work_id) DO UPDATE SET batch_id = excluded.batch_id, "
                        "thread_id = excluded.thread_id, item_id = excluded.item_id, "
                        "created_at = excluded.created_at",
                        (block.work_id, batch["id"], block.thread_id, created_item["id"], ts),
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


def _thread_meta(thread: dict) -> tuple[str, str, str]:
    """Return (work_id, title, tracker_url) for a handoff thread."""
    order = None
    try:
        order = orchestrator_handoff.extract_work_order(thread.get("instruction"))
    except orchestrator_handoff.HandoffError:
        order = None
    if order is not None:
        tracker_url = (order.get("tracker_ref") or {}).get("url") or ""
        return order["work_id"], order["title"], tracker_url
    work_id = thread.get("client_ref") or thread["id"]
    first_line = next((line.strip() for line in (thread.get("instruction") or "").splitlines() if line.strip()), "")
    return work_id, first_line or work_id, ""


class OrchestratorReportLoop:
    """Periodic runtime loop wiring OrchestratorReporter into Vapula (vap-hca3).

    Each pass:
    1. Consumes owner answers to blocked-item Inbox questions and acts on the thread.
    2. Scans orchestrator-tracked (handoff=1) threads for new blockers and finished work.
    3. Flushes buffered finished work into a short Inbox digest on the configured cadence.
    """

    def __init__(
        self,
        store,
        engine,
        cfg=None,
        *,
        gitea_url: str = "",
        clock=time.time,
        digest_interval: float | None = None,
    ):
        self.store = store
        self.engine = engine
        self.cfg = cfg
        self.gitea_url = gitea_url
        self.clock = clock
        self.reporter = OrchestratorReporter(store, clock=clock)
        if digest_interval is not None:
            self.digest_interval = float(digest_interval)
        elif cfg is not None and getattr(cfg, "orchestrator", None) is not None:
            self.digest_interval = float(cfg.orchestrator.digest_interval_seconds)
        else:
            self.digest_interval = float(config.DEFAULT_ORCHESTRATOR_DIGEST_INTERVAL)

    def run_once(self, *, force_digest: bool = False) -> dict[str, int]:
        """Run one pass: consume answers, detect blocks & finished work, and flush digest if due."""
        at = self.clock()
        answers_acted = self._consume_block_answers(at)
        blocks_reported, finished_recorded = self._scan_handoff_threads(at)
        digests_flushed = self._maybe_flush_digest(at, force=force_digest)
        return {
            "answers_acted": answers_acted,
            "blocks_reported": blocks_reported,
            "finished_recorded": finished_recorded,
            "digests_flushed": digests_flushed,
        }

    def _lookup_block_target(self, item_id: str) -> tuple[str, str]:
        """Return (work_id, thread_id) for a blocked approval item, or ('', '')."""
        with closing(self.store._connect()) as db:
            row = db.execute(
                "SELECT work_id, thread_id FROM orchestrator_active_blocks WHERE item_id = ?",
                (item_id,),
            ).fetchone()
            if row is not None:
                return row["work_id"], row["thread_id"]
        return "", ""

    def _consume_block_answers(self, at: float) -> int:
        acted = 0
        for batch in self.reporter.read_block_answers():
            for item in batch["items"]:
                if item["acted_at"] is not None or item["dismissed"]:
                    continue
                answer = (item.get("answer") or "").strip()
                note = (item.get("note") or "").strip()
                if not answer and not note:
                    continue
                _, thread_id = self._lookup_block_target(item["id"])
                acted_text = self._act_on_answer(thread_id, answer, note)
                res = self.store.approval_acted(
                    item["id"], BLOCK_PRINCIPAL, ORCHESTRATOR_SCOPE, acted_text[: approvals.MAX_ACTED], at=at,
                )
                if res == "ok":
                    acted += 1
        return acted

    def _act_on_answer(self, thread_id: str, answer: str, note: str) -> str:
        if not thread_id:
            return f"noted owner answer {answer or 'note'} (no linked thread)"
        thread = self.store.thread(thread_id)
        if thread is None:
            return f"noted owner answer {answer or 'note'} (thread {thread_id} missing)"

        if note and answer != "cancel":
            try:
                self.engine.post_message(thread_id, f"[Owner Inbox answer]: {note}")
            except (PermissionError, ValueError, KeyError):
                pass

        if answer == "unblock" or (not answer and note):
            try:
                self.engine.retry(thread_id)
                return f"resumed {thread_id}"
            except (ValueError, KeyError) as exc:
                return f"noted unblock for {thread_id} ({exc})"
        if answer in ("reassign", "cancel"):
            stop_reason = ("Stopped for reassignment via Inbox" if answer == "reassign"
                           else "Cancelled by owner via Inbox")
            if thread["kind"] == "direct" and thread["state"] in {"stalled", "failed"}:
                self.store.set_state(thread_id, "stopped", stop_reason)
                return f"{'stopped' if answer == 'reassign' else 'cancelled'} {thread_id}"
            try:
                self.engine.stop(thread_id)
                return (f"stopped {thread_id} for reassignment" if answer == "reassign"
                        else f"cancelled {thread_id}")
            except (ValueError, KeyError) as exc:
                return f"noted {answer} for {thread_id} ({exc})"
        return f"recorded answer {answer!r} for {thread_id}"

    def _scan_handoff_threads(self, at: float) -> tuple[int, int]:
        public_url = getattr(self.cfg, "public_url", "") if self.cfg is not None else ""
        blocked_items: list[BlockedItem] = []
        finished_recorded = 0
        for thread in self.store.handoff_threads():
            work_id, title, tracker_url = _thread_meta(thread)
            pieces = self.store.pieces(thread["id"]) if thread.get("kind") == "team" else ()
            view = jobs.view(thread, gitea_url=self.gitea_url, public_url=public_url, pieces=pieces)
            raw_state = (thread.get("state") or "").strip().lower()
            link = view.get("url") or tracker_url

            retry_pending = bool(thread.get("retry_requested")) or (thread.get("reason") or "") == "retry requested"
            if raw_state in BLOCKED_STATES and not retry_pending:
                reason = (thread.get("reason") or "").strip() or f"job {raw_state}"
                blocked_items.append(BlockedItem(
                    work_id=work_id,
                    title=title,
                    reason=reason,
                    repo=thread.get("repo") or "",
                    url=link,
                    thread_id=thread["id"],
                ))
                continue

            if orchestrator_handoff.map_job_state(view) == "done":
                followups = int(thread.get("followups") or 0)
                if self._record_finished_once(
                    thread["id"], followups,
                    FinishedItem(
                        work_id=work_id,
                        title=title,
                        repo=thread.get("repo") or "",
                        pr_url=view.get("pr_url") or "",
                        url=link,
                        summary=(thread.get("reason") or "").strip(),
                    ),
                    at=at,
                ):
                    finished_recorded += 1

        blocks_reported = 0
        if blocked_items:
            try:
                batches = self.reporter.report_blocks(blocked_items, at=at)
                blocks_reported = sum(len(b["items"]) for b in batches)
            except approvals.ApprovalError as exc:
                print(f"vapula: orchestrator block report deferred ({exc})", file=sys.stderr)
        return blocks_reported, finished_recorded

    def _record_finished_once(self, thread_id: str, followups: int, item: FinishedItem, *, at: float) -> bool:
        """Record a finished thread at most once per (thread_id, followups) inside one transaction."""
        with closing(self.store._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            seen = db.execute(
                "SELECT 1 FROM orchestrator_reported_finished WHERE thread_id = ? AND followups = ?",
                (thread_id, followups),
            ).fetchone()
            if seen is not None:
                return False
            db.execute(
                "INSERT INTO orchestrator_reported_finished (thread_id, followups, recorded_at) VALUES (?, ?, ?)",
                (thread_id, followups, at),
            )
            db.execute(
                "INSERT INTO orchestrator_finished_buffer "
                "(work_id, title, repo, pr_url, url, summary, finished_at, digest_batch_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, '') "
                "ON CONFLICT(work_id) WHERE digest_batch_id = '' DO UPDATE SET "
                "title = excluded.title, repo = excluded.repo, pr_url = excluded.pr_url, "
                "url = excluded.url, summary = excluded.summary, finished_at = excluded.finished_at",
                (item.work_id, item.title, item.repo, item.pr_url, item.url, item.summary, at),
            )
            return True

    def _last_digest_at(self) -> float | None:
        with closing(self.store._connect()) as db:
            row = db.execute(
                "SELECT MAX(created_at) AS latest FROM approval_batches WHERE principal_id = ?",
                (DIGEST_PRINCIPAL,),
            ).fetchone()
            return float(row["latest"]) if row is not None and row["latest"] is not None else None

    def _maybe_flush_digest(self, at: float, *, force: bool = False) -> int:
        pending = self.reporter.pending_finished()
        if not pending:
            return 0
        if not force:
            oldest = float(pending[0]["finished_at"])
            if at - oldest < self.digest_interval:
                return 0
            last_flush = self._last_digest_at()
            if last_flush is not None and at - last_flush < self.digest_interval:
                return 0
        try:
            batches = self.reporter.flush_digest(at=at)
            return len(batches)
        except approvals.ApprovalError as exc:
            print(f"vapula: orchestrator digest flush deferred ({exc})", file=sys.stderr)
            return 0
