"""Keep a stopped worker's log on the host (vap-c7nk).

Stopping a worker removes its container, and a Claude Code worker's whole
conversation lives only in that container's Docker log. The scanner calls
``save`` just before the removal, so what the worker last said can still be
read afterwards. Each file keeps only the end of the log, credentials are
removed, and every save prunes old files, so the directory stays bounded at
about ``KEEP_FILES * 2 * MAX_BYTES``.
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from fleet import isolation, subscription, view_registry

DIRECTORY = "worker-transcripts"  # under the scanner's state directory
MAX_BYTES = 2_000_000             # of the Docker log, and again of the conversation events
KEEP_DAYS = 14
KEEP_FILES = 300
LOG_TIMEOUT_SECONDS = 20
# Credentials the caller knows for the whole run (the Gitea token), removed from every transcript.
SECRETS: set[str] = set()


def remember_secret(value: object) -> None:
    if isinstance(value, str) and value:
        SECRETS.add(value)


def file_name(container: str, work: str = "") -> str:
    """`<container>--<work>.log`: found by either the worker or what it worked on."""
    parts = [re.sub(r"[^A-Za-z0-9_.]+", "-", str(part or "")).strip("-.")[:80] for part in (container, work)]
    return "--".join(part for part in parts if part) + ".log"


def _log_tail(container: str) -> tuple[bytes, int] | None:
    """The last MAX_BYTES of the container's log and how many bytes came before; None once it is gone.

    Read through a pipe in chunks: a worker can print without limit, and
    neither the controller's memory nor its disk may follow it.
    """
    process = subprocess.Popen([isolation.DOCKER, "logs", "--timestamps", container],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    expired = []

    def kill():
        expired.append(True)
        process.kill()

    timer = threading.Timer(LOG_TIMEOUT_SECONDS, kill)
    timer.start()
    tail, total = bytearray(), 0
    try:
        while chunk := process.stdout.read(65536):
            total += len(chunk)
            tail += chunk
            if len(tail) > 2 * MAX_BYTES:
                del tail[:-MAX_BYTES]
        code = process.wait()
    except BaseException:
        process.kill()
        raise
    finally:
        timer.cancel()
        process.stdout.close()
    if expired:
        raise RuntimeError(f"docker logs timed out after {LOG_TIMEOUT_SECONDS}s")
    if code:
        detail = bytes(tail[-400:]).decode("utf-8", errors="replace").strip()
        if "no such container" in detail.lower() or "no such object" in detail.lower():
            return None
        raise RuntimeError(f"docker logs failed: {(detail.splitlines() or [f'exit {code}'])[-1][:200]}")
    kept = _tail(bytes(tail), cut=total > len(tail))
    return kept, total - len(kept)


def _tail(data: bytes, cut: bool = False) -> bytes:
    """The end of *data* within MAX_BYTES; once anything is *cut* it starts on a whole line."""
    if len(data) <= MAX_BYTES and not cut:
        return data
    data = data[-MAX_BYTES:]
    return data[data.find(b"\n") + 1:]


def _redact(text: str, secrets) -> str:
    return subscription.redact(view_registry.redact(text, (*secrets, *SECRETS)))


def save(root: Path, container: str, *, work: str = "", details: dict | None = None,
         events: str = "", secrets=()) -> Path | None:
    """Write the end of *container*'s log to *root*; the file's path, or None if the container is gone.

    *details* become header lines; *events* is the conversation of a worker
    whose Docker log does not hold it (OpenCode), one JSON event per line.
    Raises on any failure: the caller reports it and stops the worker anyway.
    """
    read = _log_tail(container)
    if read is None:
        return None
    log, dropped = read
    header = {"container": container, **(details or {}),
              "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "log_bytes_dropped": dropped}
    lines = [f"# {key}: {' '.join(str(value).split())[:300]}" for key, value in header.items()
             if value not in (None, "")]
    body = log.decode("utf-8", errors="replace")
    if events:
        body += "\n# conversation events\n" + _tail(events.encode()).decode("utf-8", errors="replace")
    text = _redact("\n".join(lines) + "\n\n" + body, secrets)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / file_name(container, work)
    temporary = path.with_name(f".{path.name}.tmp")
    try:
        with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as handle:
            handle.write(text)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    prune(root)
    return path


def prune(root: Path, now: float | None = None) -> None:
    """Remove transcripts older than KEEP_DAYS, then the oldest beyond KEEP_FILES. Never raises."""
    try:
        aged = sorted((path.stat().st_mtime, path) for path in root.glob("*.log") if path.is_file())
    except OSError:
        return
    cutoff = (time.time() if now is None else now) - KEEP_DAYS * 86400
    fresh = [item for item in aged if item[0] >= cutoff]
    doomed = [item for item in aged if item[0] < cutoff] + fresh[:max(0, len(fresh) - KEEP_FILES)]
    for _, path in doomed:
        try:
            path.unlink()
        except OSError:
            pass
