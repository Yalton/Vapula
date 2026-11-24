"""Orchestrator daily frontier usage budget and usage-out session rerouting (vap-b526.3).

Enforces the owner's standing budget governance:
- ``config.orchestrator.daily_frontier_cap`` caps combined frontier job starts and
  live-session re-prompts per day (owner-set; ``None`` = ask the owner via Inbox before
  every frontier start/re-prompt).
- Over the cap, queues an idempotent ``ask_owner`` batch in the Vapula Inbox and returns
  ``allowed=False`` with ``reason="daily frontier budget reached"``.
- Live sessions that run out of usage are marked unavailable until their reset window
  expires; work targeting an unavailable session is routed to the fleet instead of
  re-prompting the exhausted session.
"""

from __future__ import annotations

import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone

KINDS = frozenset({"job_start", "reprompt"})
DEFAULT_USAGE_OUT_SECONDS = 2 * 60 * 60  # 2 hours (e.g. Antigravity/Claude/Codex reset window)


@dataclass(frozen=True)
class BudgetDecision:
    allowed: bool
    used: int
    cap: int | None
    reason: str = ""
    approval_batch_id: str | None = None


@dataclass(frozen=True)
class RouteDecision:
    destination: str  # "session" | "fleet"
    session_id: str | None
    reason: str = ""


class OrchestratorBudget:
    """Persistent daily frontier cap and live-session usage-out tracker backed by Vapula's Store."""

    def __init__(self, store, cfg, *, clock=time.time, tz=timezone.utc):
        self.store = store
        self.cfg = cfg
        self.clock = clock
        self.tz = tz

    @property
    def daily_cap(self) -> int | None:
        return self.cfg.orchestrator.daily_frontier_cap

    def day_key(self, at: float | None = None) -> str:
        ts = self.clock() if at is None else at
        return datetime.fromtimestamp(ts, tz=self.tz).strftime("%Y-%m-%d")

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
        budget_class: str = "frontier",
        repo: str = "",
        target: str = "",
        label: str = "orchestrator",
        at: float | None = None,
    ) -> BudgetDecision:
        """Reserve one frontier start/re-prompt slot or queue an Inbox approval batch if capped."""
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {sorted(KINDS)}")
        ts = self.clock() if at is None else at
        day = self.day_key(ts)
        cap = self.daily_cap

        if budget_class != "frontier":
            return BudgetDecision(allowed=True, used=self.used_today(ts), cap=cap)

        if cap is not None and cap > 0:
            with closing(self.store._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                used = int(db.execute(
                    "SELECT COUNT(*) FROM orchestrator_budget_events WHERE day = ?",
                    (day,),
                ).fetchone()[0])
                if used < cap:
                    db.execute(
                        "INSERT INTO orchestrator_budget_events (day, kind, work_id, target, created_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (day, kind, work_id, target, ts),
                    )
                    return BudgetDecision(allowed=True, used=used + 1, cap=cap)
        else:
            used = self.used_today(ts)

        reason = (
            "daily frontier budget requires owner approval"
            if cap is None or cap == 0
            else "daily frontier budget reached"
        )
        batch_id = self._queue_budget_ask(
            work_id=work_id, kind=kind, repo=repo, target=target,
            used=used, cap=cap, day=day, label=label, at=ts,
        )
        return BudgetDecision(
            allowed=False,
            used=used,
            cap=cap,
            reason=reason,
            approval_batch_id=batch_id,
        )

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
        label: str,
        at: float,
    ) -> str:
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
                "Choose whether to allow this run, raise today's cap, or wait until tomorrow's reset.",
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
        client_ref = f"orch-budget:{day}:{work_id}:{kind}"[:80]
        _, batch = self.store.approval_create(session, [item], client_ref=client_ref, label=label, at=at)
        return batch["id"]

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
