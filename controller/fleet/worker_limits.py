"""When a running worker is stopped: quiet too long, or past its agent's time limit (vap-4vqk.7).

Each settings agent sets both (fleet/settings.py):
- idle_minutes (default 90): a worker with no output or tool activity for this
  long is stopped as hung. 0 never stops a quiet worker. A long command inside
  a turn emits nothing while it runs, so the default sits well above the
  longest quiet stretch seen in healthy workers (30.5 minutes on devBox,
  2026-12-05).
- max_runtime_minutes (default 120 for Claude and Codex agents, none for the
  rest): a hard limit from the container's start. The credential broker's
  grant deadline enforces it too for workers that hold a grant (fleet/launch.py).

A worker's agent is read from the view registry by container name; a worker
with no known agent gets the defaults. The reason a worker was stopped is kept
by container name for the rest of the scan, so the hand-back can say why
instead of a bare ERROR.
"""

from __future__ import annotations

import re
import subprocess
import time
from datetime import datetime

DEFAULT_IDLE_MINUTES = 90
MAX_IDLE_MINUTES = 24 * 60
MAX_RUNTIME_MINUTES = 7 * 24 * 60
# Claude, Codex and frontier agents keep the 2-hour limit their broker grants always had.
TIMED_PROVIDERS = {"claude": 120, "codex": 120, "frontier": 120}

_reasons: dict[str, str] = {}


def _epoch(stamp: str) -> float | None:
    """A Docker or ISO timestamp as epoch seconds; None when unreadable."""
    try:
        # Docker reports nanoseconds; fromisoformat accepts at most microseconds.
        return datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", stamp).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def parse(item: dict, provider: str, field: str) -> tuple[int, int | None]:
    """A settings agent's (idle_minutes, max_runtime_minutes), defaults filled in; SettingsError when invalid."""
    from fleet.settings import _int
    idle = _int(item.get("idle_minutes", DEFAULT_IDLE_MINUTES), 0, MAX_IDLE_MINUTES, f"{field}.idle_minutes")
    runtime = item.get("max_runtime_minutes", TIMED_PROVIDERS.get(provider))
    if runtime is not None:
        runtime = _int(runtime, 1, MAX_RUNTIME_MINUTES, f"{field}.max_runtime_minutes")
    return idle, runtime


def json_fields(agent) -> dict:
    """The agent's limits that differ from the defaults, so older settings files round-trip unchanged."""
    data = {}
    if agent.idle_minutes != DEFAULT_IDLE_MINUTES:
        data["idle_minutes"] = agent.idle_minutes
    if agent.max_runtime_minutes != TIMED_PROVIDERS.get(agent.engine.provider):
        data["max_runtime_minutes"] = agent.max_runtime_minutes
    return data


def limits(container: str) -> tuple[int, int | None]:
    """(idle seconds, max runtime seconds or None) for the agent running *container*."""
    from fleet import settings as fleet_settings, view_registry
    agent_id = (view_registry.load().get(container) or {}).get("agent_id")
    try:
        agent = fleet_settings.agent(agent_id) if agent_id else None
    except Exception:  # noqa: BLE001 - unreadable settings fall back to the defaults
        agent = None
    if agent is None:
        return DEFAULT_IDLE_MINUTES * 60, None
    runtime = agent.max_runtime_minutes
    return agent.idle_minutes * 60, runtime * 60 if runtime else None


def soonest(container: str) -> float:
    """Seconds after its start before *container* could be stopped; inf when never.

    A caller skips reading activity, which can be costly, until then.
    """
    idle, runtime = limits(container)
    candidates = [value for value in (idle, runtime) if value]
    return min(candidates) if candidates else float("inf")


def stopped(container: str, last_activity: float | None, started: float | None, now: float | None = None) -> bool:
    """Whether a running worker must stop: quiet past its idle limit, or past its time limit.

    Records the reason when it must. With no activity seen at all, quiet is
    counted from the container's start; an unreadable start with no activity
    fails closed, as the old deadline did. A caller that cannot read the
    activity at all passes the current time: a failed read never stops a
    worker as hung, but the time limit still applies.
    """
    now = time.time() if now is None else now
    idle, runtime = limits(container)
    if runtime and (started is None or now - started > runtime):
        _reasons[container] = f"stopped at its agent's time limit of {runtime // 60} minutes"
        return True
    if not idle:
        return False
    since = last_activity if last_activity is not None else started
    if since is not None and now - since <= idle:
        return False
    quiet = "an unknown time" if since is None else f"{int((now - since) // 60)} minutes"
    _reasons[container] = (f"stopped as hung: no output or tool activity for {quiet} "
                           f"(the limit is {idle // 60} minutes)")
    return True


def reason(container: str) -> str:
    """Why this scan stopped *container*, or ""."""
    return _reasons.get(container, "")


def note(container: str) -> str:
    """" (why)" for a hand-back comment when this scan stopped *container*, else ""."""
    why = reason(container)
    return f" ({why})" if why else ""


def last_log_activity(container: str, docker: str = "docker", timeout: float = 20) -> float | None:
    """Epoch of the container's last stdout line (Claude and agy stream their events there);
    None for an empty log. OSError when Docker cannot be read, which is not the same as quiet."""
    try:
        result = subprocess.run([docker, "logs", "--timestamps", "--tail", "1", container],
                                text=True, capture_output=True, check=False, timeout=timeout)
    except subprocess.SubprocessError as exc:
        raise OSError(f"docker logs {container}: {exc}") from exc
    if result.returncode:
        raise OSError(f"docker logs {container}: {result.stderr.strip()}")
    lines = (result.stdout or result.stderr).strip().splitlines()
    return _epoch(lines[-1].partition(" ")[0]) if lines else None


def last_session_activity(messages: list) -> float | None:
    """Epoch of the newest message or part time in an OpenCode session (times are in ms)."""
    newest = None
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        times = [(message.get("info") or {}).get("time") or {}]
        for part in message.get("parts") or []:
            if isinstance(part, dict):
                times += [part.get("time") or {}, (part.get("state") or {}).get("time") or {}]
        for stamps in times:
            for value in stamps.values() if isinstance(stamps, dict) else ():
                if isinstance(value, (int, float)) and (newest is None or value > newest):
                    newest = value
    return None if newest is None else newest / 1000
