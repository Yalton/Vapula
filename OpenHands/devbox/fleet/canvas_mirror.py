"""Show isolated worker progress in an inert normal Canvas conversation.

The worker's agent server owns execution. This module never calls Canvas /run.
Only redacted, bounded summaries from fleet.view_events are passed here.
"""

from __future__ import annotations

import hashlib
import os
import time
import urllib.parse
import uuid

from fleet import native_canvas


NAMESPACE = uuid.UUID("bc6ca63c-0e9e-4f45-b3b0-6a3f03876ca0")
MIN_PROGRESS_SECONDS = 90
MAX_PROGRESS_MESSAGES = 50
TERMINAL = {"finished", "stopped", "error", "failed", "paused"}


def conversation_id(container: str) -> str:
    return str(uuid.uuid5(NAMESPACE, container))


def marker(container: str, step: str) -> str:
    digest = hashlib.sha256(f"{container}:{step}".encode()).hexdigest()[:20]
    return f"[fleet-mirror:{digest}]"


def _missing(exc: RuntimeError) -> bool:
    return "-> 404:" in str(exc)


def _event_text(item: dict) -> str:
    """Read Canvas MessageEvent text; accept older top-level content too."""
    message = item.get("llm_message")
    content = message.get("content") if isinstance(message, dict) else item.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part.get("text", "") for part in content
                         if isinstance(part, dict) and isinstance(part.get("text"), str))
    return ""


class Mirror:
    def __init__(self):
        self._last_progress_at: dict[str, float] = {}
        self._known: set[str] = set()
        self._sent: set[str] = set()

    def _request(self, path: str, method: str = "GET", body: dict | None = None):
        return native_canvas.request(path, native_canvas.session_key(), method, body)

    def _ensure_conversation(self, container: str, entry: dict) -> str:
        cid = conversation_id(container)
        if cid in self._known:
            return cid
        path = f"/api/conversations/{cid}"
        try:
            current = self._request(path)
        except RuntimeError as exc:
            if not _missing(exc):
                raise
            workspace = os.environ.get("FLEET_MIRROR_WORKSPACE", "/projects/.fleet-view")
            title = f"Fleet mirror — {entry.get('repo', 'ticket')} #{entry.get('issue', '?')}: {entry.get('title', 'work')}"
            body = {
                "conversation_id": cid,
                "workspace": {"kind": "LocalWorkspace", "working_dir": workspace},
                "agent_settings": {
                    "agent_kind": "openhands", "agent": "CodeActAgent", "tools": [],
                    "llm": {"model": os.environ.get("FLEET_MIRROR_MODEL", "openai/qwen3-coder:30b"),
                            "base_url": os.environ.get("FLEET_MIRROR_LLM_BASE", "http://172.17.0.1:8787/v1"),
                            "api_key": "headroom-local"},
                },
                "confirmation_policy": {"kind": "AlwaysConfirm"},
                "max_iterations": 1,
                "tags": {"fleetmirror": "1", "fleetworker": container},
            }
            try:
                current = self._request("/api/conversations", "POST", body)
            except RuntimeError:
                # A lost create response is not permission to create another ID.
                current = self._request(path)
            if str(current.get("id")) != cid:
                raise RuntimeError("Canvas mirror returned the wrong conversation ID")
            self._request(path, "PATCH", {"title": title[:200]})
        if str(current.get("id")) != cid:
            raise RuntimeError("Canvas mirror identity changed")
        self._known.add(cid)
        return cid

    def _seen(self, cid: str, target: str) -> tuple[bool, int]:
        page = None
        count = 0
        seen_pages = set()
        for _ in range(20):
            query = "?source=user&limit=100" + (f"&page_id={urllib.parse.quote(page, safe='')}" if page else "")
            result = self._request(f"/api/conversations/{cid}/events/search{query}")
            items = result.get("items") or []
            signature = tuple(item.get("id") for item in items)
            if signature in seen_pages and items:
                raise RuntimeError("Canvas mirror event pagination repeated")
            seen_pages.add(signature)
            for item in items:
                content = _event_text(item)
                if "[fleet-mirror:" in content:
                    count += 1
                if target in content:
                    return True, count
            page = result.get("next_page_id")
            if not page:
                return False, count
        raise RuntimeError("Canvas mirror event search incomplete")

    def _post_once(self, cid: str, container: str, key: str, text: str, *, terminal: bool = False) -> bool:
        tag = marker(container, key)
        if tag in self._sent:
            return False
        found, count = self._seen(cid, tag)
        if found:
            self._sent.add(tag)
            return False
        if count >= MAX_PROGRESS_MESSAGES and not terminal:
            return False
        body = {"role": "user", "content": [{"type": "text", "text": text[:400] + "\n" + tag}],
                "run": False}
        try:
            self._request(f"/api/conversations/{cid}/events", "POST", body)
        except RuntimeError:
            # A lost append response is ambiguous; next cycle reads back marker.
            raise
        self._sent.add(tag)
        return True

    def sync(self, container: str, entry: dict, status: str, steps: list[dict], now: float | None = None) -> None:
        if not entry.get("repo") or not entry.get("issue"):
            return
        cid = self._ensure_conversation(container, entry)
        repo, issue = entry["repo"], entry["issue"]
        self._post_once(cid, container, "started",
                        f"Read-only progress mirror for {repo} #{issue}. Work runs in an isolated ticket container; do not resume this Canvas conversation.")
        now = time.monotonic() if now is None else now
        if status in TERMINAL:
            self._post_once(cid, container, "terminal",
                            f"Isolated worker for {repo} #{issue}: {status}. The controller still verifies and publishes any result.",
                            terminal=True)
            return
        if now - self._last_progress_at.get(container, float("-inf")) < MIN_PROGRESS_SECONDS:
            return
        latest = next((step for step in reversed(steps) if step.get("summary")), None)
        if not latest:
            return
        summary = str(latest["summary"]).replace("\n", " ")[:240]
        key = f"progress:{latest.get('time')}:{summary}"
        if self._post_once(cid, container, key, f"{repo} #{issue} — {summary}"):
            self._last_progress_at[container] = now
