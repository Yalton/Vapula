"""Orchestrator daily frontier usage budget and usage-out session rerouting (vap-b526.3).

Applies ONLY to orchestrator-initiated frontier starts and re-prompts (never ordinary
user/fleet frontier jobs):
- ``config.orchestrator.daily_frontier_cap`` caps combined frontier job starts and
  live-session re-prompts per day in ``config.orchestrator.timezone`` (default
  ``America/Chicago``). ``None`` (the default) asks the owner via the Vapula Inbox
  before every frontier start or re-prompt.
- Reservations are keyed by ``(day, kind, work_id, attempt)`` with a UNIQUE constraint:
  retrying the same attempt is idempotent, while each distinct re-prompt or retry attempt
  (different ``attempt`` discriminator) counts separately against the daily cap.
- When the cap is unset, 0, or reached, queues an idempotent ``ask_owner`` batch in the
  Vapula Inbox. If the owner answers ``allow_once`` on that batch, the next
  ``check_and_reserve()`` atomically consumes the approval (guarding ``acted_at IS NULL``)
  and inserts the reservation in one transaction.
- ``release()`` deletes the reservation on its own recorded day (even across midnight)
  and restores any consumed one-shot grant so a retry after a failed launch is not stuck.
- Live sessions that run out of usage are marked unavailable until their reset window
  expires; work targeting an unavailable session is routed to the fleet instead of
  re-prompting the exhausted session.
"""

from __future__ import annotations

import hashlib
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from vapula import approvals

KINDS = frozenset({"job_start", "reprompt"})
DEFAULT_USAGE_OUT_SECONDS = 2 * 60 * 60  # 2 hours (e.g. Antigravity/Claude/Codex reset window)


@dataclass(frozen=True)
class BudgetDecision:
    allowed: bool
    used: int
    cap: int | None
    day: str = ""
    reason: str = ""
    approval_batch_id: str | None = None


@dataclass(frozen=True)
class RouteDecision:
    destination: str  # "session" | "fleet"
    session_id: str | None
    reason: str = ""


class OrchestratorBudget:
    """Persistent daily frontier cap and live-session usage-out tracker backed by Vapula's Store."""

    def __init__(self, store, cfg, *, clock=time.time, tz=None):
        self.store = store
        self.cfg = cfg
        self.clock = clock
        self.tz = tz if tz is not None else ZoneInfo(cfg.orchestrator.timezone)

    @property
    def daily_cap(self) -> int | None:
        return self.cfg.orchestrator.daily_frontier_cap

    def day_key(self, at: float | None = None) -> str:
        ts = self.clock() if at is None else at
        return datetime.fromtimestamp(ts, tz=self.tz).strftime("%Y-%m-%d")

    @staticmethod
    def _client_ref(day: str, kind: str, work_id: str, attempt: str) -> str:
        digest = hashlib.sha256(f"{day}\0{kind}\0{work_id}\0{attempt}".encode("utf-8")).hexdigest()[:32]
        return f"orch-budget:{day}:{kind}:{digest}"

    def used_today(self, at: float | None = None) -> int:
        day = self.day_key(at)
        with closing(self.store._connect()) as db:
            row = db.execute(
                "SELECT COUNT(*) FROM orchestrator_budget_events WHERE day = ?",
                (day,),
            ).fetchone()
            return int(row[0]) if row else 0

    def check_and_reserve(
        self,
        work_id: str,
        *,
        kind: str = "job_start",
        attempt: str = "",
        budget_class: str = "frontier",
        repo: str = "",
        target: str = "",
        label: str = "orchestrator",
        at: float | None = None,
    ) -> BudgetDecision:
        """Reserve one orchestrator frontier slot (idempotent per day/kind/work_id/attempt) or ask the owner."""
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {sorted(KINDS)}")
        ts = self.clock() if at is None else at
        day = self.day_key(ts)
        cap = self.daily_cap
        attempt_key = str(attempt)

        if budget_class != "frontier":
            return BudgetDecision(allowed=True, used=self.used_today(ts), cap=cap, day=day)

        client_ref = self._client_ref(day, kind, work_id, attempt_key)

        # Single atomic transaction covers:
        # 1. idempotent replay for (day, kind, work_id, attempt)
        # 2. reservation within daily_frontier_cap
        # 3. atomic consumption of an owner-approved one-shot Inbox grant (acted_at IS NULL)
        with closing(self.store._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            used = int(db.execute(
                "SELECT COUNT(*) FROM orchestrator_budget_events WHERE day = ?",
                (day,),
            ).fetchone()[0])
            already = db.execute(
                "SELECT 1 FROM orchestrator_budget_events "
                "WHERE day = ? AND kind = ? AND work_id = ? AND attempt = ?",
                (day, kind, work_id, attempt_key),
            ).fetchone()
            if already is not None:
                return BudgetDecision(allowed=True, used=used, cap=cap, day=day)

            if cap is not None and cap > 0 and used < cap:
                db.execute(
                    "INSERT INTO orchestrator_budget_events "
                    "(day, kind, work_id, attempt, target, grant_item_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?, '', ?)",
                    (day, kind, work_id, attempt_key, target, ts),
                )
                return BudgetDecision(allowed=True, used=used + 1, cap=cap, day=day)

            grant = db.execute(
                "SELECT b.id AS batch_id, i.id AS item_id "
                "FROM approval_batches b JOIN approval_items i ON i.batch_id = b.id "
                "WHERE b.principal_id = 'orchestrator' AND b.client_ref = ? "
                "AND b.withdrawn_at IS NULL AND i.answer = 'allow_once' "
                "AND i.acted_at IS NULL AND i.dismissed_at IS NULL "
                "ORDER BY i.position LIMIT 1",
                (client_ref,),
            ).fetchone()
            if grant is not None:
                updated = db.execute(
                    "UPDATE approval_items SET acted = ?, acted_at = ? "
                    "WHERE id = ? AND acted_at IS NULL",
                    ("consumed one-shot frontier budget grant", ts, grant["item_id"]),
                )
                if updated.rowcount == 1:
                    db.execute(
                        "INSERT INTO orchestrator_budget_events "
                        "(day, kind, work_id, attempt, target, grant_item_id, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (day, kind, work_id, attempt_key, target, grant["item_id"], ts),
                    )
                    return BudgetDecision(
                        allowed=True,
                        used=used + 1,
                        cap=cap,
                        day=day,
                        reason="owner approved one-shot frontier grant",
                        approval_batch_id=grant["batch_id"],
                    )

        reason = (
            "daily frontier budget requires owner approval"
            if cap is None or cap == 0
            else "daily frontier budget reached"
        )
        batch_id, ask_error = self._queue_budget_ask(
            work_id=work_id, kind=kind, repo=repo, target=target,
            used=used, cap=cap, day=day, client_ref=client_ref, label=label, at=ts,
        )
        if ask_error:
            reason = f"{reason} ({ask_error})"
        return BudgetDecision(
            allowed=False,
            used=used,
            cap=cap,
            day=day,
            reason=reason,
            approval_batch_id=batch_id,
        )

    def release(
        self,
        work_id: str,
        *,
        kind: str = "job_start",
        attempt: str = "",
        day: str | None = None,
    ) -> bool:
        """Release a reserved slot on its own day when launching fails, restoring any consumed one-shot grant."""
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {sorted(KINDS)}")
        attempt_key = str(attempt)
        with closing(self.store._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if day is not None:
                row = db.execute(
                    "SELECT id, grant_item_id FROM orchestrator_budget_events "
                    "WHERE day = ? AND kind = ? AND work_id = ? AND attempt = ?",
                    (day, kind, work_id, attempt_key),
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT id, grant_item_id FROM orchestrator_budget_events "
                    "WHERE kind = ? AND work_id = ? AND attempt = ? "
                    "ORDER BY id DESC LIMIT 1",
                    (kind, work_id, attempt_key),
                ).fetchone()
            if row is None:
                return False
            db.execute("DELETE FROM orchestrator_budget_events WHERE id = ?", (row["id"],))
            if row["grant_item_id"]:
                db.execute(
                    "UPDATE approval_items SET acted = '', acted_at = NULL WHERE id = ?",
                    (row["grant_item_id"],),
                )
            return True

    def _queue_budget_ask(
        self,
        *,
        work_id: str,
        kind: str,
        repo: str,
        target: str,
        used: int,
        cap: int | None,
        day: str,
        client_ref: str,
        label: str,
        at: float,
    ) -> tuple[str | None, str]:
        session = {
            "id": "orchestrator",
            "instance_id": "orchestrator",
            "principal_id": "orchestrator",
            "repo": repo,
        }
        action = "re-prompt" if kind == "reprompt" else "frontier job start"
        if cap is None or cap == 0:
            title = f"Approve {action} for {work_id}?"
            body = [
                f"The orchestrator wants to run a {action} for `{work_id}`"
                + (f" on `{repo}`" if repo else "")
                + (f" (target: {target})" if target else "")
                + ".",
                "No daily frontier budget cap is configured yet, so every frontier start asks first.",
            ]
        else:
            title = f"Daily frontier cap reached ({used}/{cap}): allow {work_id}?"
            body = [
                f"The orchestrator has used {used} of {cap} frontier starts/re-prompts for {day} "
                f"and wants to run a {action} for `{work_id}`"
                + (f" on `{repo}`" if repo else "")
                + (f" (target: {target})" if target else "")
                + ".",
                "Choose whether to allow this run, wait until tomorrow's reset, or skip.",
            ]
        item = {
            "title": title[:200],
            "body": body,
            "options": [
                {"key": "allow_once", "label": "Allow this frontier run", "rec": False},
                {"key": "wait", "label": "Wait until tomorrow's budget reset", "rec": True},
                {"key": "skip", "label": "Leave blocked / skip for now", "rec": False},
            ],
        }
        try:
            _, batch = self.store.approval_create(session, [item], client_ref=client_ref, label=label, at=at)
            return batch["id"], ""
        except approvals.ApprovalError as exc:
            return None, f"could not queue owner approval: {exc}"

    def mark_session_usage_out(
        self,
        session_id: str,
        *,
        duration_seconds: float = DEFAULT_USAGE_OUT_SECONDS,
        reason: str = "usage limit reached",
        at: float | None = None,
    ) -> float:
        """Mark a live session unavailable due to usage exhaustion; returns unavailable_until."""
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("session_id is required")
        if duration_seconds <= 0:
            raise ValueError("duration_seconds must be positive")
        ts = self.clock() if at is None else at
        until = ts + duration_seconds
        with closing(self.store._connect()) as db, db:
            db.execute(
                "INSERT INTO orchestrator_session_usage (session_id, reason, unavailable_until, marked_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(session_id) DO UPDATE SET "
                "reason = excluded.reason, unavailable_until = excluded.unavailable_until, "
                "marked_at = excluded.marked_at",
                (session_id.strip(), reason, until, ts),
            )
        return until

    def clear_session_usage_out(self, session_id: str) -> None:
        with closing(self.store._connect()) as db, db:
            db.execute("DELETE FROM orchestrator_session_usage WHERE session_id = ?", (session_id,))

    def is_session_available(self, session_id: str, *, at: float | None = None) -> bool:
        ts = self.clock() if at is None else at
        with closing(self.store._connect()) as db:
            row = db.execute(
                "SELECT unavailable_until FROM orchestrator_session_usage WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                return True
            return ts >= float(row["unavailable_until"])

    def route_work(
        self,
        work_id: str,
        preferred_session_id: str | None,
        *,
        at: float | None = None,
    ) -> RouteDecision:
        """Route work to *preferred_session_id* if available, else offer to the fleet (never re-prompt usage-out)."""
        if not preferred_session_id:
            return RouteDecision(destination="fleet", session_id=None, reason="no live session assigned")
        if not self.is_session_available(preferred_session_id, at=at):
            return RouteDecision(
                destination="fleet",
                session_id=None,
                reason=f"live session {preferred_session_id} is out of usage; offered to fleet instead",
            )
        return RouteDecision(destination="session", session_id=preferred_session_id)
