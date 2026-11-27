"""Controller-only registry of worker attempts, read by Vapula.

The scanner records each worker it launches and marks it stopped; Fleet
Vapula reads this file to find workers and their tickets.  It holds worker
keys and broker tokens, so it lives 0600 under the controller's home and is
never written anywhere a worker can read.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
import re
import threading
from pathlib import Path


def path() -> Path:
    # Read per call, so a test process can point it at a temporary file.
    return Path(os.environ.get("FLEET_VIEW_REGISTRY")
                or Path.home() / "agent-fleet" / "view" / "registry.json")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load(strict: bool = False) -> dict[str, dict]:
    """Every entry by container name; ``strict`` raises on a corrupt file."""
    try:
        data = json.loads(path().read_text())
        if not isinstance(data, dict):
            raise ValueError("registry is not a JSON object")
        return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        if strict:
            raise
        return {}


def _write(entries: dict[str, dict]) -> None:
    target = path()
    temporary = target.with_name(f".{target.name}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(entries, handle, indent=1, sort_keys=True)
    os.replace(temporary, target)


@contextmanager
def _update():
    """Read-modify-write under a lock shared by the scanner and Vapula."""
    target = path()
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(target.with_name(f".{target.name}.lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        entries = load()
        yield entries
        _write(entries)


# The kickoff prompt Vapula shows as a ticket thread's first message.
# Issue bodies and CI logs can be long; the worker had the whole prompt anyway.
PROMPT_LIMIT = 100_000


def redact_prompt(text: object, secrets=()) -> str:
    """A worker's kickoff prompt as Vapula may show it.

    The prompts carry no credentials by design; this is the backstop.
    """
    text = redact(text, secrets)
    if len(text) > PROMPT_LIMIT:
        text = text[:PROMPT_LIMIT] + "\n… [prompt truncated]"
    return text


def redact(text: object, secrets=()) -> str:
    """*text* without credentials, at any length.

    Each known secret (a broker grant, a worker key, the Gitea token) is
    replaced, then URL userinfo, Authorization values and common API-token shapes.
    """
    text = str(text or "")
    for secret in sorted({s for s in secrets if isinstance(s, str) and len(s) >= 8}, key=len, reverse=True):
        text = text.replace(secret, "[redacted]")
    text = re.sub(r"(https?://)[^/\s@]+@", r"\1[redacted]@", text, flags=re.IGNORECASE)
    text = re.sub(r"\b(authorization:\s*(?:bearer|basic|token)\s+)\S+", r"\1[redacted]", text, flags=re.IGNORECASE)
    text = re.sub(r"\b(?:sk-(?:ant-)?[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|glpat-[A-Za-z0-9_-]{20,})",
                  "[redacted]", text)
    return text


def record(worker, *, tier: str, broker_token: str, repo: str, issue, title: str,
           bead: str, attempt: str, source_bead: str = "", prompt: str = "",
           prompt_at: str | None = None, gitea_token: str = "",
           agent_id: str = "", model: str = "") -> None:
    """Record a launched worker; *prompt* is what it was started on, sent at *prompt_at*.

    *gitea_token* is only redacted from the prompt; it is never recorded.
    """
    shown = redact_prompt(prompt, (broker_token, worker.key, gitea_token)) if prompt else ""
    with _update() as entries:
        entries[worker.container] = {
            "container": worker.container, "endpoint": worker.endpoint, "key": worker.key,
            "conversation": worker.conversation, "runtime": worker.runtime,
            "tier": tier, "broker_token": broker_token,
            "agent_id": agent_id, "model": model,
            "repo": repo, "issue": issue, "title": title, "bead": bead, "source_bead": source_bead, "attempt": attempt,
            "started_at": now(), "stopped_at": None, "broker_usage": None,
            **({"prompt": shown, "prompt_at": prompt_at or now()} if shown else {}),
        }


def stopped(container: str, usage: dict | None = None, *, status: str = "") -> None:
    with _update() as entries:
        entry = entries.get(container)
        if entry is None:
            return
        entry["stopped_at"] = entry.get("stopped_at") or now()
        if status:
            entry["terminal_status"] = status
        if usage:
            entry["broker_usage"] = usage


def stopping(container: str) -> None:
    """Fence Vapula's dead-worker inference before Docker removal starts."""
    with _update() as entries:
        entry = entries.get(container)
        if entry is not None:
            entry["stop_requested_at"] = entry.get("stop_requested_at") or now()


def mark_unexpected_stop(container: str) -> bool:
    """Atomically settle an unclaimed disappearance; False for controller stops."""
    with _update() as entries:
        entry = entries.get(container)
        if not isinstance(entry, dict) or entry.get("stop_requested_at") or entry.get("stopped_at"):
            return False
        entry["stopped_at"] = now()
        return True


def result(container: str, text: str, *, failed: bool = False) -> None:
    """Record the controller's final, verified outcome for a stopped worker."""
    with _update() as entries:
        entry = entries.get(container)
        if entry is not None:
            entry["result"] = redact_prompt(text, (entry.get("key"), entry.get("broker_token")))[:1000]
            entry["result_failed"] = failed
            entry["result_at"] = now()


REVIEW_VERDICTS = ("approve", "changes", "invalid")


def review_verdict(container: str, verdict: str) -> None:
    """Record what a publication reviewer decided (vap-1wpq): approve, changes, or invalid
    when its verdict could not be read and the reviewer runs again."""
    if verdict not in REVIEW_VERDICTS:
        raise ValueError(f"unknown review verdict {verdict!r}")
    with _update() as entries:
        entry = entries.get(container)
        if entry is not None:
            entry["review_verdict"] = verdict


def _expired(entry: object, before: datetime) -> bool:
    """A malformed controller record is retained, never allowed to break pruning."""
    if not isinstance(entry, dict):
        return False
    stopped_at = entry.get("stopped_at")
    if not isinstance(stopped_at, str) or not stopped_at:
        return False
    try:
        stopped = datetime.fromisoformat(stopped_at)
        return stopped.tzinfo is not None and stopped < before
    except (TypeError, ValueError):
        return False


def prune(before: datetime) -> list[str]:
    """Drop attempts that stopped before *before*; return their container names."""
    # Vapula calls this regularly: take the lock and rewrite only when
    # there is something to drop.
    if not any(_expired(entry, before) for entry in load().values()):
        return []
    with _update() as entries:
        gone = [name for name, entry in entries.items() if _expired(entry, before)]
        for name in gone:
            del entries[name]
    return gone


# Alerts live beside the private registry and are kept bounded and validated,
# so a reader never sees more than this short projection.
ALERT_LIMIT = 20
ALERT_TEXT_LIMIT = 240
_MEMORY_ALERTS_LOCK = threading.Lock()
_MEMORY_ALERTS: dict[str, list[dict]] = {}


def alert_path() -> Path:
    return path().with_name("alerts.json")


def fallback_alert_path() -> Path | None:
    """Return a tmpfs fallback alert path on a different filesystem from alert_path(), if available.

    Used when the primary alert filesystem is full (ENOSPC) so disk-full alerts still persist
    across readers in RAM-backed storage (/run/user/<uid> or /dev/shm).
    """
    override = os.environ.get("VAPULA_FALLBACK_ALERTS")
    if override:
        return Path(override)
    primary = alert_path()
    primary_dev = None
    probe = primary.parent
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        primary_dev = os.stat(probe).st_dev
    except OSError:
        primary_dev = None
    key = hashlib.sha256(str(primary.resolve(strict=False)).encode()).hexdigest()[:12]
    candidates = []
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        candidates.append(Path(runtime_dir) / f"vapula-alerts-{key}.json")
    candidates.append(Path("/dev/shm") / f"vapula-alerts-{os.getuid()}-{key}.json")
    for candidate in candidates:
        parent = candidate.parent
        if not parent.is_dir():
            continue
        try:
            if primary_dev is None or os.stat(parent).st_dev != primary_dev:
                return candidate
        except OSError:
            continue
    return None


def _load_alerts_from(target: Path | None) -> list[dict]:
    if target is None:
        return []
    try:
        data = json.loads(target.read_text())
    except (FileNotFoundError, OSError, ValueError):
        return []
    return data[:ALERT_LIMIT] if isinstance(data, list) else []


def _load_alerts() -> list[dict]:
    return _load_alerts_from(alert_path())


def _count(item: dict) -> int:
    count = item.get("count")
    return count if isinstance(count, int) and not isinstance(count, bool) and count > 0 else 1


def _append_alert_entry(alerts: list[dict], text: str, at: str) -> None:
    first, count = at, 1
    for item in [item for item in alerts if isinstance(item, dict) and item.get("text") == text]:
        alerts.remove(item)
        prior = item.get("first") if isinstance(item.get("first"), str) else item.get("time")
        if isinstance(prior, str):
            first = min(first, prior)
        count += _count(item)
    alerts.append({"text": text, "time": at, "first": first, "count": count})
    if len(alerts) > ALERT_LIMIT:
        del alerts[:-ALERT_LIMIT]


def _write_alerts_file(target: Path, alerts: list[dict]) -> None:
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(alerts[-ALERT_LIMIT:], handle, ensure_ascii=False)
    os.replace(temporary, target)


def record_alert(message: object, *, at: str | None = None) -> None:
    """Record one short controller alert, retaining no structured context.

    Falls back to a tmpfs file and in-memory buffer if the primary filesystem is full
    (or otherwise unwritable) so disk-full alerts still surface in /api/alerts.
    """
    text = " ".join(str(message).split())
    text = re.sub(r"https?://\S+", "[redacted endpoint]", text, flags=re.IGNORECASE)
    text = re.sub(r"\b(?:key|token|secret|authorization|password)\s*[:=]\s*\S+", "[redacted credential]", text, flags=re.IGNORECASE)
    text = text[:ALERT_TEXT_LIMIT]
    if not text:
        return
    at = at or now()
    try:
        with _update_alerts() as alerts:
            # A repeat of an alert already listed (a watchdog failing every five
            # minutes through an outage) moves that one entry to the end with a
            # count and its last-seen time instead of stacking copies of it.
            _append_alert_entry(alerts, text, at)
        return
    except OSError:
        pass
    # Primary filesystem failed (e.g. ENOSPC): write to tmpfs fallback and memory.
    key = str(alert_path())
    with _MEMORY_ALERTS_LOCK:
        mem = _MEMORY_ALERTS.setdefault(key, [])
        _append_alert_entry(mem, text, at)
    fb = fallback_alert_path()
    if fb is not None:
        try:
            with _update_alerts_at(fb) as fb_alerts:
                _append_alert_entry(fb_alerts, text, at)
        except OSError:
            pass


@contextmanager
def _update_alerts_at(target: Path):
    """Read-modify-write of an alert list file under its own lock."""
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(target.with_name(f".{target.name}.lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        alerts = _load_alerts_from(target)
        yield alerts
        _write_alerts_file(target, alerts)


@contextmanager
def _update_alerts():
    """Read-modify-write of the primary alert list under its own lock."""
    with _update_alerts_at(alert_path()) as alerts:
        yield alerts


def dismiss_alert(text: str, time: str) -> bool:
    """Drop the alerts matching *text* and *time*; True when one was removed.

    *time* may be the first-seen time, which a repeat never moves, so a reader
    dismissing a repeated alert still finds it after a newer repeat.
    """
    removed = False
    if alert_path().exists():
        try:
            with _update_alerts() as alerts:
                kept = [item for item in alerts
                        if not (isinstance(item, dict) and item.get("text") == text
                                and time in (item.get("time"), item.get("first")))]
                removed = len(kept) != len(alerts)
                alerts[:] = kept
        except OSError:
            pass
    fb = fallback_alert_path()
    if fb is not None and fb.exists():
        try:
            with _update_alerts_at(fb) as fb_alerts:
                kept = [item for item in fb_alerts
                        if not (isinstance(item, dict) and item.get("text") == text
                                and time in (item.get("time"), item.get("first")))]
                removed = removed or (len(kept) != len(fb_alerts))
                fb_alerts[:] = kept
        except OSError:
            pass
    key = str(alert_path())
    with _MEMORY_ALERTS_LOCK:
        mem = _MEMORY_ALERTS.get(key)
        if mem:
            kept = [item for item in mem
                    if not (isinstance(item, dict) and item.get("text") == text
                            and time in (item.get("time"), item.get("first")))]
            removed = removed or (len(kept) != len(mem))
            mem[:] = kept
    return removed


def clear_alerts() -> None:
    if alert_path().exists():
        try:
            with _update_alerts() as alerts:
                alerts.clear()
        except OSError:
            pass
    fb = fallback_alert_path()
    if fb is not None and fb.exists():
        try:
            with _update_alerts_at(fb) as fb_alerts:
                fb_alerts.clear()
        except OSError:
            pass
    with _MEMORY_ALERTS_LOCK:
        _MEMORY_ALERTS.pop(str(alert_path()), None)


def alerts() -> list[dict]:
    """Return only bounded text/time/first/count fields; malformed alerts are ignored.

    Merges primary alerts with any tmpfs/in-memory fallback alerts recorded while
    the primary filesystem was full. *time* is when the alert was last seen, *first*
    when it was first seen and *count* how many times it was recorded.
    """
    sources = list(_load_alerts())
    fb = fallback_alert_path()
    if fb is not None and fb.exists():
        sources.extend(_load_alerts_from(fb))
    with _MEMORY_ALERTS_LOCK:
        sources.extend(list(_MEMORY_ALERTS.get(str(alert_path()), ())))
    merged: dict[str, dict] = {}
    order: list[str] = []
    for item in sources:
        if not isinstance(item, dict):
            continue
        text, timestamp = item.get("text"), item.get("time")
        if not isinstance(text, str) or not isinstance(timestamp, str):
            continue
        bounded = text[:ALERT_TEXT_LIMIT]
        first = item.get("first") if isinstance(item.get("first"), str) else timestamp
        cnt = _count(item)
        existing = merged.get(bounded)
        if existing is None:
            merged[bounded] = {"text": bounded, "time": timestamp, "first": first, "count": cnt}
            order.append(bounded)
        else:
            existing["first"] = min(existing["first"], first)
            existing["time"] = max(existing["time"], timestamp)
            existing["count"] = max(existing["count"], cnt)
            order.remove(bounded)
            order.append(bounded)
    return [merged[k] for k in order][-ALERT_LIMIT:]
