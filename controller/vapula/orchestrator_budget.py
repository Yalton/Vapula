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

import math
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from fleet import usage

KINDS = frozenset({"job_start", "reprompt"})
DEFAULT_USAGE_OUT_SECONDS = 2 * 60 * 60  # 2 hours (e.g. Antigravity/Claude/Codex reset window)
FRONTIER_PROVIDERS = tuple(usage.PROVIDERS)  # ("claude", "codex", "antigravity")
UMBRELLA_ALIASES = frozenset({"frontier", "auto", "nova"})


@dataclass(frozen=True)
class BudgetDecision:
    allowed: bool
    used: int
    cap: int
    day: str = ""
    reason: str = ""
    provider: str = ""


@dataclass(frozen=True)
class ProviderSliceStatus:
    provider: str
    day: str
    measured: bool
    available: bool
    baseline_pct: float | None
    current_pct: float | None
    burned_pct: float | None
    remaining_pct: float | None
    limit_pct: float
    reason: str = ""

    def as_dict(self) -> dict:
        headroom = round(max(0.0, 100.0 - self.current_pct), 4) if self.current_pct is not None else None
        return {
            "provider": self.provider,
            "day": self.day,
            "measured": self.measured,
            "available": self.available,
            "baseline_pct": self.baseline_pct,
            "current_pct": self.current_pct,
            "headroom_pct": headroom,
            "burned_pct": self.burned_pct,
            "remaining_pct": self.remaining_pct,
            "limit_pct": self.limit_pct,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class RouteDecision:
    destination: str  # "session" | "fleet"
    session_id: str | None
    reason: str = ""


def _finite_pct(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if math.isfinite(f) and 0.0 <= f <= 100.0 else None


def _reset_epoch(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return f if math.isfinite(f) else None
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


class OrchestratorBudget:
    """Persistent daily orchestrator brake, per-provider weekly-slice gate, and usage-out tracker."""

    def __init__(self, store, cfg, *, clock=time.time, tz=None, capacity=None, status=None):
        self.store = store
        self.cfg = cfg
        self.clock = clock
        self.tz = tz if tz is not None else ZoneInfo(cfg.orchestrator.timezone)
        self.capacity = capacity
        self._status = status  # optional broker_client.status-like callable

    @property
    def daily_cap(self) -> int:
        return self.cfg.orchestrator.daily_cap

    @property
    def max_daily_weekly_pct(self) -> float:
        return float(self.cfg.orchestrator.max_daily_weekly_pct)

    def day_key(self, at: float | None = None) -> str:
        ts = self.clock() if at is None else at
        return datetime.fromtimestamp(ts, tz=self.tz).strftime("%Y-%m-%d")

    def project_budget_status(self, project_id: str, *, at: float | None = None) -> dict:
        """Per-project rolling 7-day weekly cap & daily pace status (vap-fqnz)."""
        ts = self.clock() if at is None else at
        return self.store.project_usage_summary(project_id, day=self.day_key(ts), now_ts=ts)

    def record_project_burn(self, project_id: str, provider: str, burned_pct: float, *,
                            at: float | None = None, source: str = "") -> None:
        """Attribute *burned_pct* of a frontier provider's 7-day window to *project_id* (vap-fqnz)."""
        ts = self.clock() if at is None else at
        self.store.record_project_usage_burn(project_id, provider, burned_pct, day=self.day_key(ts),
                                             at=ts, source=source)

    def _read_provider_window(self, provider: str) -> tuple[float | None, float | None, str]:
        """Return (primary_pct, reset_at_epoch, error) for *provider* (seven_day or quota)."""
        window = None
        if self.capacity is not None:
            used, error = self.capacity._usage()
            if error:
                return None, None, error
            window = used.get(provider)
        elif self._status is not None:
            try:
                providers = self._status() or {}
            except Exception as exc:  # noqa: BLE001
                return None, None, str(exc)
            report = providers.get(provider) or {}
            window = report.get("window") if report.get("state") == "ok" else None
        else:
            return None, None, ""
        if not isinstance(window, dict):
            return None, None, f"{provider} usage window unavailable"
        preferred = usage.PRIMARY_WINDOW.get(provider, "seven_day")
        window_key = None
        pct = None
        for key in (preferred, "seven_day", "quota"):
            pct = _finite_pct(window.get(key))
            if pct is not None:
                window_key = key
                break
        if pct is None or window_key is None:
            return None, None, f"{provider} usage percentage missing"
        resets_map = window.get("resets_at") if isinstance(window.get("resets_at"), dict) else {}
        reset = _reset_epoch(resets_map.get(window_key) or window.get(f"{window_key}_resets_at"))
        return pct, reset, ""

    def provider_slice(self, provider: str, *, at: float | None = None) -> ProviderSliceStatus:
        """Snapshot/update *provider*'s start-of-day 7-day baseline and return its daily slice status.

        Handles mid-day 7-day window resets cleanly: if current utilization drops below the
        stored baseline or last observed value, re-baselines to 0.0% so post-reset burn is
        measured from 0% without falsely allowing unlimited spend or blocking on stale state.
        """
        ts = self.clock() if at is None else at
        day = self.day_key(ts)
        limit = self.max_daily_weekly_pct
        current_pct, reset_at, error = self._read_provider_window(provider)
        if current_pct is None:
            return ProviderSliceStatus(
                provider=provider,
                day=day,
                measured=False,
                available=not bool(error),
                baseline_pct=None,
                current_pct=None,
                burned_pct=None,
                remaining_pct=None,
                limit_pct=limit,
                reason=error,
            )
        with closing(self.store._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT baseline_pct, reset_at, last_pct FROM orchestrator_provider_baselines "
                "WHERE day = ? AND provider = ?",
                (day, provider),
            ).fetchone()
            if row is None:
                baseline_pct = current_pct
                db.execute(
                    "INSERT INTO orchestrator_provider_baselines "
                    "(day, provider, baseline_pct, reset_at, last_pct, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (day, provider, baseline_pct, reset_at, current_pct, ts),
                )
            else:
                baseline_pct = float(row["baseline_pct"])
                last_pct = float(row["last_pct"])
                stored_reset = float(row["reset_at"]) if row["reset_at"] is not None else None
                reset_changed = (
                    reset_at is not None and stored_reset is not None
                    and abs(reset_at - stored_reset) > 3600
                    and current_pct <= last_pct
                )
                if current_pct < baseline_pct or current_pct < last_pct or reset_changed:
                    # Mid-day 7-day window reset: re-baseline to 0% cleanly.
                    baseline_pct = 0.0
                db.execute(
                    "UPDATE orchestrator_provider_baselines "
                    "SET baseline_pct = ?, reset_at = ?, last_pct = ?, updated_at = ? "
                    "WHERE day = ? AND provider = ?",
                    (baseline_pct, reset_at, current_pct, ts, day, provider),
                )
        burned = round(max(0.0, current_pct - baseline_pct), 4)
        remaining = round(max(0.0, limit - burned), 4)
        available = burned < limit
        reason = (
            "" if available else
            f"{provider} daily orchestrator slice reached ({burned:.1f}%/{limit:.1f}% of 7d window for {day}); "
            "work waits until the next day"
        )
        return ProviderSliceStatus(
            provider=provider,
            day=day,
            measured=True,
            available=available,
            baseline_pct=round(baseline_pct, 4),
            current_pct=round(current_pct, 4),
            burned_pct=burned,
            remaining_pct=remaining,
            limit_pct=limit,
            reason=reason,
        )

    def pick_frontier_provider(
        self,
        *,
        candidates: tuple[str, ...] = usage.AUTO_PROVIDERS,
        at: float | None = None,
    ) -> tuple[str | None, str]:
        """Choose the frontier provider with the most daily slice room remaining (vap-9tdg)."""
        ts = self.clock() if at is None else at
        day = self.day_key(ts)
        slices = [self.provider_slice(p, at=ts) for p in candidates]
        eligible = [s for s in slices if s.available]
        if not eligible:
            limit = self.max_daily_weekly_pct
            return None, (
                f"all frontier providers reached the {limit:.1f}% daily weekly-window slice for {day}; "
                "work waits until the next day"
            )
        # Prefer measured providers with the highest available remaining headroom (lowest current usage),
        # then most remaining daily slice, then stable alphabetical provider name.
        eligible.sort(key=lambda s: (
            not s.measured,
            s.current_pct if s.current_pct is not None else 101.0,
            -(s.remaining_pct if s.remaining_pct is not None else -1.0),
            s.provider,
        ))
        return eligible[0].provider, ""

    def status(self, *, at: float | None = None, providers: tuple[str, ...] = FRONTIER_PROVIDERS) -> dict:
        """Current daily cap and per-provider 7-day weekly slice status for the API (vap-9tdg)."""
        ts = self.clock() if at is None else at
        day = self.day_key(ts)
        used = self.used_today(ts)
        cap = self.daily_cap
        return {
            "day": day,
            "timezone": self.cfg.orchestrator.timezone,
            "daily_cap": cap,
            "used_today": used,
            "remaining_runs": max(0, cap - used),
            "max_daily_weekly_pct": self.max_daily_weekly_pct,
            "providers": {p: self.provider_slice(p, at=ts).as_dict() for p in providers},
        }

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
        provider: str | None = None,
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

        chosen_provider = ""
        if provider and (self.capacity is not None or self._status is not None):
            norm = provider.strip().lower()
            if norm in UMBRELLA_ALIASES:
                picked, why = self.pick_frontier_provider(at=ts)
                if picked is None:
                    return BudgetDecision(allowed=False, used=self.used_today(ts), cap=cap, day=day, reason=why)
                chosen_provider = picked
            else:
                slice_state = self.provider_slice(norm, at=ts)
                if not slice_state.available:
                    return BudgetDecision(
                        allowed=False,
                        used=self.used_today(ts),
                        cap=cap,
                        day=day,
                        reason=slice_state.reason,
                        provider=norm,
                    )
                chosen_provider = norm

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
                return BudgetDecision(allowed=True, used=used, cap=cap, day=day, provider=chosen_provider)

            if used < cap:
                db.execute(
                    "INSERT INTO orchestrator_budget_events "
                    "(day, kind, work_id, attempt, target, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (day, kind, work_id, attempt_key, target or chosen_provider, ts),
                )
                return BudgetDecision(allowed=True, used=used + 1, cap=cap, day=day, provider=chosen_provider)

        return BudgetDecision(
            allowed=False,
            used=used,
            cap=cap,
            day=day,
            reason=f"daily orchestrator cap reached ({used}/{cap} for {day}); work waits until the next day",
            provider=chosen_provider,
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
