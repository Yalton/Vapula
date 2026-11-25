"""Orchestrator daily frontier usage brake and usage-out session rerouting (vap-b526.3).

Applies ONLY to orchestrator-initiated frontier starts and re-prompts (never ordinary
user/fleet frontier jobs). The existing usage gate (enforced in ``engine.py`` through
``capacity.decide`` at launch, per agent — with default ``past_usage_gate="inherit"``,
an agent configured with ``past_gate: true`` still runs API jobs up to the vendor limit)
and ``max_open_jobs`` continue to apply on top of this brake:
- ``config.orchestrator.daily_cap`` caps combined orchestrator-initiated frontier job
  starts and live-session re-prompts per day in ``config.orchestrator.timezone``
  (default ``20`` per day in ``America/Chicago``).
- Reservations require a non-empty ``attempt`` discriminator and are keyed by
  ``(day, kind, work_id, attempt)`` with a UNIQUE constraint: retrying the same attempt
  is idempotent, while each distinct re-prompt or retry attempt counts separately.
- When the daily cap is reached, ``check_and_reserve()`` refuses with a clear reason and
  the work waits until the next day (no Inbox ask).
- ``release()`` deletes the reservation on its own recorded day (even across midnight)
  when launching a job or sending a re-prompt fails.
- Live sessions that run out of usage are marked unavailable until their reset window
  expires; work targeting an unavailable session is routed to the fleet instead of
  re-prompting the exhausted session.
"""

from __future__ import annotations

import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

KINDS = frozenset({"job_start", "reprompt"})
DEFAULT_USAGE_OUT_SECONDS = 2 * 60 * 60  # 2 hours (e.g. Antigravity/Claude/Codex reset window)


@dataclass(frozen=True)
class BudgetDecision:
    allowed: bool
    used: int
    cap: int
    day: str = ""
    reason: str = ""


@dataclass(frozen=True)
class RouteDecision:
    destination: str  # "session" | "fleet"
    session_id: str | None
    reason: str = ""


class OrchestratorBudget:
    """Persistent daily orchestrator brake and live-session usage-out tracker backed by Vapula's Store."""

    def __init__(self, store, cfg, *, clock=time.time, tz=None):
        self.store = store
        self.cfg = cfg
        self.clock = clock
        self.tz = tz if tz is not None else ZoneInfo(cfg.orchestrator.timezone)

    @property
    def daily_cap(self) -> int:
        return self.cfg.orchestrator.daily_cap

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
        attempt: str,
        kind: str = "job_start",
        budget_class: str = "frontier",
        target: str = "",
        at: float | None = None,
    ) -> BudgetDecision:
        """Reserve one orchestrator frontier slot (idempotent per day/kind/work_id/attempt) or refuse until tomorrow."""
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {sorted(KINDS)}")
        if not isinstance(attempt, str) or not attempt.strip():
            raise ValueError("attempt must be a non-empty string")
        ts = self.clock() if at is None else at
        day = self.day_key(ts)
        cap = self.daily_cap
        attempt_key = attempt.strip()

        if budget_class != "frontier":
            return BudgetDecision(allowed=True, used=self.used_today(ts), cap=cap, day=day)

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

            if used < cap:
                db.execute(
                    "INSERT INTO orchestrator_budget_events "
                    "(day, kind, work_id, attempt, target, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (day, kind, work_id, attempt_key, target, ts),
                )
                return BudgetDecision(allowed=True, used=used + 1, cap=cap, day=day)

        return BudgetDecision(
            allowed=False,
            used=used,
            cap=cap,
            day=day,
            reason=f"daily orchestrator cap reached ({used}/{cap} for {day}); work waits until the next day",
        )

    def release(
        self,
        work_id: str,
        *,
        attempt: str,
        kind: str = "job_start",
        day: str | None = None,
    ) -> bool:
        """Release a reserved slot on its own recorded day when launching the job or re-prompt fails."""
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {sorted(KINDS)}")
        if not isinstance(attempt, str) or not attempt.strip():
            raise ValueError("attempt must be a non-empty string")
        attempt_key = attempt.strip()
        with closing(self.store._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if day is not None:
                row = db.execute(
                    "SELECT id FROM orchestrator_budget_events "
                    "WHERE day = ? AND kind = ? AND work_id = ? AND attempt = ?",
                    (day, kind, work_id, attempt_key),
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT id FROM orchestrator_budget_events "
                    "WHERE kind = ? AND work_id = ? AND attempt = ? "
                    "ORDER BY id DESC LIMIT 1",
                    (kind, work_id, attempt_key),
                ).fetchone()
            if row is None:
                return False
            db.execute("DELETE FROM orchestrator_budget_events WHERE id = ?", (row["id"],))
            return True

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
