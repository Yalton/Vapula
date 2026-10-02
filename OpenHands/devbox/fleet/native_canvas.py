"""Native Canvas worker adapter for fleet-owned ticket conversations.

The controller retains checkout, broker grants and publication authority.  A
conversation is named before creation so an interrupted launch is recoverable.
"""

from __future__ import annotations

import json
import os
import subprocess
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from fleet import isolation


CANVAS_URL = os.environ.get("FLEET_CANVAS_URL", "http://127.0.0.1:8000").rstrip("/")
PREFIX = "fleet-canvas-"
TERMINAL = {"FINISHED", "STOPPED", "PAUSED", "ERROR", "FAILED"}
CANVAS_UID = 10001  # openhands user in the pinned Canvas image


def grant_workspace_access(checkout: Path) -> None:
    """Let Canvas edit the controller-owned checkout without sudo or world write.

    The shared Canvas image runs as UID 10001; the controller's checkout is
    owned by its host UID. ACLs preserve host ownership and cover new files in
    nested directories. Failure is fatal before creating a conversation.
    """
    subprocess.run(
        ["sudo", "-n", "setfacl", "-R", "-P", "-m", f"u:{CANVAS_UID}:rwX", "--", str(checkout)],
        check=True, capture_output=True, text=True,
    )
    directories = [Path(root) for root, _, _ in os.walk(checkout)]
    for offset in range(0, len(directories), 128):
        subprocess.run(
            ["sudo", "-n", "setfacl", "-m", f"d:u:{CANVAS_UID}:rwx", "--",
             *(str(path) for path in directories[offset:offset + 128])],
            check=True, capture_output=True, text=True,
        )


class AmbiguousLaunch(RuntimeError):
    """Canvas may have accepted a request; retaining the claim is mandatory."""


def new_name() -> str:
    return PREFIX + str(uuid.uuid4())


def is_native(name: str) -> bool:
    return name.startswith(PREFIX)


def conversation_id(name: str) -> str:
    if not is_native(name):
        raise ValueError("not a native Canvas worker")
    return str(uuid.UUID(name[len(PREFIX):]))


def session_key() -> str:
    key = os.environ.get("CANVAS_API_KEY", "").strip()
    if key:
        return key
    result = subprocess.run(
        ["sudo", "-n", "cat", str(Path.home() / ".openhands/agent-canvas/api-key.txt")],
        text=True, capture_output=True, check=True,
    )
    return result.stdout.strip()


def request(path: str, key: str, method: str = "GET", body: dict | None = None) -> dict:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        CANVAS_URL + path, data=data, method=method,
        headers={"X-Session-API-Key": key, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            raw = response.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:500]
        raise RuntimeError(f"Canvas {method} {path} -> {exc.code}: {detail}") from exc


def start(workspace: str, payload: dict, tier: str, *, name: str,
          env: dict[str, str] | None = None, view: dict | None = None) -> isolation.Worker:
    """Create, label, configure and run a regular Canvas conversation."""
    checkout = Path(workspace).resolve()
    if not checkout.is_dir():
        raise RuntimeError(f"candidate workspace does not exist: {checkout}")
    projects = Path(os.environ.get("FLEET_WORKSPACE_ROOT", str(Path.home() / "openhands/projects"))).resolve()
    if checkout.parent != projects:
        raise RuntimeError(f"native Canvas checkout must be an immediate child of {projects}")
    grant_workspace_access(checkout)
    key = session_key()
    cid = conversation_id(name)
    canvas_dir = "/projects/" + checkout.name
    message = payload.get("initial_message") or {}
    # Legacy isolated prompts named /workspace; native tools see the bind at /projects.
    message = json.loads(json.dumps(message).replace("/workspace", canvas_dir))
    view = view or {}
    title = f"{view.get('repo', 'Ticket')} #{view.get('issue', '?')}: {view.get('title', 'work')}"
    tags = {"fleetworker": "1", "fleetname": name, "fleettier": "frontier" if tier != "local" else "local"}
    body = {
        "workspace": {"kind": "LocalWorkspace", "working_dir": canvas_dir},
        "conversation_id": cid,
        "agent_settings": payload["agent_settings"],
        "max_iterations": payload["max_iterations"],
        "tags": tags,
        "secrets": {k: {"kind": "StaticSecret", "value": v} for k, v in (env or {}).items()},
    }
    try:
        try:
            result = request("/api/conversations", key, "POST", body)
        except (RuntimeError, OSError):
            # A lost response must not cause a second conversation or hide a
            # live worker. The caller-chosen UUID and atomic tags identify it.
            result = request(f"/api/conversations/{cid}", key)
        if result.get("id") != cid:
            raise RuntimeError("Canvas returned a different conversation ID")
        if (result.get("tags") or {}).get("fleetname") != name:
            raise RuntimeError("Canvas conversation ID belongs to another worker")
        request(f"/api/conversations/{cid}", key, "PATCH", {"title": title[:200]})
        request(f"/api/conversations/{cid}/events", key, "POST", message)
        try:
            request(f"/api/conversations/{cid}/run", key, "POST")
        except RuntimeError as exc:
            if "-> 409:" not in str(exc):
                raise
        # Never persist the shared Canvas session key in Beads worker metadata.
        return isolation.Worker(name, CANVAS_URL, "native", cid)
    except Exception as exc:
        # Never reopen a ticket after a request may have reached Canvas. A
        # timeout can hide a live run; pause does not prove it has drained.
        detail = str(exc).replace(key, "[redacted]")
        for value in (env or {}).values():
            if value:
                detail = detail.replace(value, "[redacted]")
        raise AmbiguousLaunch(f"native Canvas launch uncertain for {cid}: {detail}") from exc


def terminal_status(worker: isolation.Worker) -> str | None:
    info = request(f"/api/conversations/{worker.conversation}", session_key())
    status = str(info.get("execution_status") or "").upper()
    return status if status in TERMINAL else None


def error_code(name: str) -> str | None:
    """Return the last Canvas error code without exposing event content."""
    cid = conversation_id(name)
    key = session_key()
    page_id = None
    last_code = None
    for _ in range(100):
        query = "?limit=100"
        if page_id:
            query += "&page_id=" + urllib.parse.quote(page_id, safe="")
        page = request(f"/api/conversations/{cid}/events/search" + query, key)
        for item in page.get("items") or []:
            if item.get("kind") == "ConversationErrorEvent":
                last_code = item.get("code")
        page_id = page.get("next_page_id")
        if not page_id:
            break
    return str(last_code)[:100] if last_code else None


def ensure_intervention_notice(name: str, title: str, text: str, marker: str) -> bool:
    """Show one controller notice in the normal Canvas conversation, no run."""
    cid = conversation_id(name)
    key = session_key()
    path = f"/api/conversations/{cid}"
    page_id = None
    while True:
        # Canvas 1.17 ignores kind as a search filter; source does work.
        query = "?source=user&limit=100"
        if page_id:
            query += "&page_id=" + urllib.parse.quote(page_id, safe="")
        page = request(path + "/events/search" + query, key)
        if any(marker in json.dumps(item) for item in page.get("items") or []):
            return False
        page_id = page.get("next_page_id")
        if not page_id:
            break
    info = request(path, key)
    if not str(info.get("title") or "").startswith("Needs intervention — "):
        request(path, key, "PATCH", {"title": ("Needs intervention — " + title)[:200]})
    request(path + "/events", key, "POST", {
        "role": "user",
        "content": [{"type": "text", "text": text + "\n\n" + marker}],
        "run": False,
    })
    return True


def stop(name: str) -> None:
    cid = conversation_id(name)
    key = session_key()
    try:
        info = request(f"/api/conversations/{cid}", key)
    except RuntimeError as exc:
        if "-> 404:" in str(exc):
            return  # Launch was recorded before Canvas created the conversation.
        raise
    if str(info.get("execution_status") or "").upper() == "FINISHED":
        return
    try:
        request(f"/api/conversations/{cid}/interrupt", key, "POST")
    except RuntimeError:
        pass
    # Canvas 1.17 reports PAUSED before an in-flight tool is drained, and
    # /interrupt suppresses its drain timeout. Keep ownership until a future
    # supported quiescence signal or a naturally FINISHED run.
    raise RuntimeError(f"Canvas conversation {cid} is not proven quiescent; candidate retained")


def running_workers() -> set[str]:
    """Find fleet conversations for the existing orphan-reaper invariant."""
    key = session_key()
    names: set[str] = set()
    page = None
    while True:
        query = "?limit=100"
        if page:
            query += "&page_id=" + urllib.parse.quote(page, safe="")
        result = request("/api/conversations/search" + query, key)
        for item in result.get("items", []):
            tags = item.get("tags") or {}
            name = tags.get("fleetname", "")
            if is_native(name) and str(item.get("execution_status") or "").upper() not in TERMINAL:
                names.add(name)
        page = result.get("next_page_id")
        if not page:
            return names
