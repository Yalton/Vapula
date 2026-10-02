"""fleet-view: publish a read-only picture of fleet workers for the Canvas Fleet page.

Runs on the host beside the scanner.  It reads the controller-only registry,
asks each live worker's agent server for new events with that worker's key,
and writes redacted, size-capped JSON into a directory Canvas already mounts.
Canvas never receives a worker key, endpoint, or broker token, and nothing
here can pause, message, or otherwise drive a worker.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import queue
import re
import sys
import threading
import time
from urllib.parse import urlencode

from fleet import canvas_mirror, isolation, view_events, view_registry

VIEW_DIR = Path(os.environ.get("FLEET_VIEW_DIR")
                or Path.home() / "openhands" / "projects" / ".fleet-view")
def _clamped_interval(value: str) -> float:
    try:
        return max(1.0, float(value))
    except (TypeError, ValueError):
        return 1.0


INTERVAL_SECONDS = _clamped_interval(os.environ.get("FLEET_VIEW_INTERVAL", "3"))
REQUEST_TIMEOUT = 4
EVENT_LIMIT = 1500
PAGE_LIMIT = 50
RETAIN = timedelta(hours=24)
# Agent-server execution statuses the page shows as something other than running.
STATUSES = {"FINISHED": "finished", "ERROR": "error", "FAILED": "error", "STUCK": "error",
            "STOPPED": "stopped", "PAUSED": "stopped"}
TERMINAL = {"finished", "error"}
WORKER_NAME = re.compile(r"fleet-worker-[0-9a-f]{16}\Z")


def write_json(target: Path, data) -> None:
    """Replace *target* atomically, so Canvas never serves half a file."""
    temporary = target.with_name(f".{target.name}.tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False))
    temporary.chmod(0o644)
    os.replace(temporary, target)


def fetch_events(worker: isolation.Worker, since: str | None) -> list[dict]:
    """Events at or after *since*, oldest first, from the worker's own API."""
    items, page = [], None
    for _ in range(PAGE_LIMIT):
        query = {"limit": 100, "sort_order": "TIMESTAMP"}
        if since:
            query["timestamp__gte"] = since
        if page:
            query["page_id"] = page
        result = isolation._request(worker.endpoint, worker.key,
                                    f"/api/conversations/{worker.conversation}/events/search?{urlencode(query)}",
                                    timeout=REQUEST_TIMEOUT)
        if not isinstance(result, dict):
            raise ValueError("worker events response is not an object")
        items.extend(item for item in result.get("items") or [] if isinstance(item, dict))
        page = result.get("next_page_id")
        if not page:
            break
    return items


class Viewer:
    def __init__(self, view_dir: Path = VIEW_DIR):
        self.view_dir = view_dir
        self.mirror = canvas_mirror.Mirror() if os.environ.get("FLEET_CANVAS_MIRROR") == "1" else None
        self.events: dict[str, list[dict]] = {}
        self.seen: dict[str, set[str]] = {}
        self.conversation: dict[str, str] = {}
        self.status: dict[str, str] = {}
        self.final_polled: set[str] = set()
        self._mirror_queue: queue.Queue[tuple[str, dict, str, list[dict]]] = queue.Queue(maxsize=16)
        self._mirror_pending: set[str] = set()
        self._mirror_lock = threading.Lock()
        self._mirror_thread: threading.Thread | None = None
        self._published_steps: dict[str, list[dict]] = {}

    def cycle(self, now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc)
        try:
            entries = view_registry.load(strict=True)
        except (OSError, ValueError) as exc:
            print(f"registry unreadable ({exc}); keeping the last view", file=sys.stderr)
            return
        # Registry contents are controller-only, but an interrupted write or a
        # manual repair must not turn a name into a path or block healthy rows.
        entries = {name: entry for name, entry in entries.items()
                   if self._valid_name(name) and self._valid_entry(entry)}
        self._published_steps = {}
        self.view_dir.mkdir(parents=True, exist_ok=True)
        self.view_dir.chmod(0o755)
        (self.view_dir / "workers").mkdir(parents=True, exist_ok=True)
        (self.view_dir / "workers").chmod(0o755)
        for name in self._prune(now):
            entries.pop(name, None)
        removed = self._pruned_files
        for name, entry in entries.items():
            if not isinstance(entry, dict):
                continue
            stopped_at = entry.get("stopped_at")
            if stopped_at:
                # A worker observed as stopped gets one last poll, but only if
                # this process has previously seen it alive.
                if name in self.events and name not in self.final_polled:
                    self.final_polled.add(name)
                    try:
                        self._poll(name, isolation.Worker(name, entry.get("endpoint"),
                                                          entry.get("key"), entry.get("conversation")))
                    except Exception as exc:  # noqa: BLE001 - isolate one worker
                        print(f"could not final-poll {name} ({exc})", file=sys.stderr)
                    if name in self.events:
                        try:
                            self._publish(name, entry)
                        except Exception as exc:  # noqa: BLE001 - isolate one worker
                            print(f"could not publish {name} ({exc})", file=sys.stderr)
                else:
                    self._settle(name)
                if self.status.get(name) not in TERMINAL:
                    self._settle(name)
                continue
            if self.status.get(name) == "stopped":
                self._settle(name)
                continue
            if not all(isinstance(entry.get(field), str) and entry.get(field)
                       for field in ("endpoint", "key", "conversation")):
                continue
            worker = isolation.Worker(name, entry["endpoint"], entry["key"], entry["conversation"])
            try:
                self._poll(name, worker)
            except Exception:  # noqa: BLE001 - isolate one worker
                running = self._running_workers()
                if running is not None and name not in running:
                    self._settle(name)
                    try:
                        view_registry.stopped(name)
                    except OSError as exc:
                        print(f"could not mark {name} stopped ({exc})", file=sys.stderr)
                continue
            try:
                self._publish(name, entry)
            except Exception as exc:  # noqa: BLE001 - isolate one worker
                print(f"could not publish {name} ({exc})", file=sys.stderr)
        write_json(self.view_dir / "index.json",
                   {"generated_at": now.isoformat(timespec="seconds"),
                    "workers": self._rows(entries), "alerts": view_registry.alerts()})
        for name, entry in entries.items():
            self._enqueue_mirror(name, entry)
        for path in removed:
            path.unlink(missing_ok=True)

    def _running_workers(self) -> set[str] | None:
        try:
            result = isolation._run(["ps", "--filter", "name=^fleet-worker-", "--format", "{{.Names}}"])
            return {line.strip() for line in result.stdout.splitlines() if line.strip()}
        except Exception:  # noqa: BLE001 - Docker state is unknown
            return None

    def _publish(self, name: str, entry: dict) -> None:
        steps, hidden = view_events.publish(view_events.steps_from_events(self.events.get(name, [])),
                                            (entry.get("key"), entry.get("broker_token")))
        write_json(self.view_dir / "workers" / f"{name}.json",
                   {"container": name, "hidden_steps": hidden, "steps": steps})
        self._published_steps[name] = steps

    def _enqueue_mirror(self, name: str, entry: dict) -> None:
        if self.mirror is None or not entry.get("repo") or not entry.get("issue"):
            return
        status = self.status.get(name, "stopped" if entry.get("stopped_at") else "unknown")
        steps = self._published_steps.get(name)
        if steps is None:
            try:
                stored = json.loads((self.view_dir / "workers" / f"{name}.json").read_text())
                steps = stored.get("steps") if isinstance(stored.get("steps"), list) else []
            except (OSError, ValueError, AttributeError):
                steps = []
        with self._mirror_lock:
            if name in self._mirror_pending:
                return
            try:
                self._mirror_queue.put_nowait((name, entry, status, steps))
            except queue.Full:
                return  # The next cycle retries; never delay the view.
            self._mirror_pending.add(name)
            if self._mirror_thread is None or not self._mirror_thread.is_alive():
                self._mirror_thread = threading.Thread(target=self._mirror_loop, daemon=True,
                                                       name="fleet-canvas-mirror")
                self._mirror_thread.start()

    def _mirror_loop(self) -> None:
        while True:
            name, entry, status, steps = self._mirror_queue.get()
            try:
                self.mirror.sync(name, entry, status, steps)
            except Exception as exc:  # noqa: BLE001 - mirror cannot affect the fleet view
                print(f"Canvas mirror {name}: {type(exc).__name__}: {exc}", file=sys.stderr)
            finally:
                with self._mirror_lock:
                    self._mirror_pending.discard(name)
                self._mirror_queue.task_done()

    @staticmethod
    def _valid_name(name: object) -> bool:
        return isinstance(name, str) and bool(WORKER_NAME.fullmatch(name))

    @staticmethod
    def _valid_entry(entry: object) -> bool:
        if not isinstance(entry, dict):
            return False
        stopped_at = entry.get("stopped_at")
        if stopped_at in (None, ""):
            return True
        if not isinstance(stopped_at, str):
            return False
        try:
            stopped = datetime.fromisoformat(stopped_at)
        except ValueError:
            return False
        return stopped.tzinfo is not None

    def _settle(self, name: str) -> None:
        if self.status.get(name) not in TERMINAL:
            self.status[name] = "stopped"

    def _poll(self, name: str, worker: isolation.Worker) -> None:
        result = isolation._request(worker.endpoint, worker.key,
                                    f"/api/conversations/{worker.conversation}", timeout=REQUEST_TIMEOUT)
        if not isinstance(result, dict):
            raise ValueError("worker status response is not an object")
        raw_status = result.get("execution_status")
        if not isinstance(raw_status, str):
            raise ValueError("worker status is malformed")
        if self.conversation.get(name) != worker.conversation:
            self.conversation[name], self.events[name], self.seen[name] = worker.conversation, [], set()
        events, seen = self.events[name], self.seen[name]
        since = events[-1].get("timestamp") if events else None
        for event in fetch_events(worker, since):
            key = event.get("id")
            try:
                hash(key)
            except TypeError:
                key = None
            key = key or json.dumps(event, sort_keys=True)
            if key not in seen:
                seen.add(key)
                events.append(event)
        if len(events) > EVENT_LIMIT:
            del events[:-EVENT_LIMIT]
            self.seen[name] = {self._event_key(event) for event in events}
        self.status[name] = STATUSES.get(raw_status.upper(), "running")

    @staticmethod
    def _event_key(event: dict) -> str:
        key = event.get("id")
        try:
            hash(key)
            if key:
                return key
        except TypeError:
            pass
        return json.dumps(event, sort_keys=True, default=str)

    def _rows(self, entries: dict[str, dict]) -> list[dict]:
        rows = []
        for name, entry in entries.items():
            if not self._valid_name(name) or not self._valid_entry(entry):
                continue
            events = self.events.get(name) or []
            usage = entry.get("broker_usage")
            if not isinstance(usage, dict):
                usage = {}
            started_at = entry.get("started_at")
            if not isinstance(started_at, str):
                started_at = None
            rows.append({
                "container": name, "repo": entry.get("repo"), "issue": entry.get("issue"),
                "title": entry.get("title"), "tier": entry.get("tier"), "attempt": entry.get("attempt"),
                "status": self.status.get(name, "stopped" if entry.get("stopped_at") else "running"),
                "started_at": started_at,
                "last_activity": view_events.utc(events[-1].get("timestamp") or "") if events
                                 else started_at,
                "tokens": self._tokens(usage),
            })
        rows.sort(key=lambda row: row["started_at"] or "", reverse=True)
        return rows

    @staticmethod
    def _tokens(usage: dict) -> int | None:
        if not usage:
            return None
        input_tokens = usage.get("input_tokens", 0)
        output_tokens = usage.get("output_tokens", 0)
        if not isinstance(input_tokens, int) or isinstance(input_tokens, bool):
            input_tokens = 0
        if not isinstance(output_tokens, int) or isinstance(output_tokens, bool):
            output_tokens = 0
        return input_tokens + output_tokens

    def _prune(self, now: datetime) -> list[str]:
        """Forget attempts that stopped over a day ago, before they reach the index."""
        gone = view_registry.prune(now - RETAIN)
        self._pruned_files = []
        for name in gone:
            for store in (self.events, self.seen, self.conversation, self.status):
                store.pop(name, None)
            if self._valid_name(name):
                self._pruned_files.append(self.view_dir / "workers" / f"{name}.json")
        return gone


def main() -> None:
    viewer = Viewer()
    while True:
        try:
            viewer.cycle()
        except Exception as exc:  # noqa: BLE001 - the page must outlive one bad cycle
            print(f"view cycle failed ({exc})", file=sys.stderr)
        time.sleep(INTERVAL_SECONDS)


if __name__ == "__main__":
    main()
