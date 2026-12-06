"""Scanner-owned OpenCode workers that keep running after the scan exits.

The scanner is a short timer job, so it cannot hold a prompt open the way
Vapula's runtime does. It starts the worker, submits the issue prompt
without waiting, and later scans read the outcome back from the worker's
OpenCode server. OpenCode lists a session in /session/status only while it is
busy; once idle, the last assistant reply says whether the turn finished or
failed. A worker that outlives its deadline is aborted and reported ERROR, so
the controller stops it and reconciles the checkout like any failed worker.
"""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import time
import urllib.error
import urllib.request

from fleet import broker_client, isolation, launch, usage
from fleet import remote_mcp
from fleet import settings as fleet_settings
from fleet.harness_contract import stable_event_id
from fleet.opencode_config import (REJECT_MESSAGE, SEARCH_MCP_NAME, TEAM_MCP_NAME, TEAM_TOOLS, headless_permission,
                                   local_model_api_key,
    local_model_config, mcp_servers, team_mcp)
from fleet.opencode_docker import start_opencode_worker
from fleet.opencode_attribution import created_epoch_ms
from fleet.opencode_harness import child_part_activity, error_message, part_activity, task_child_session
from fleet.opencode_identifier import OpenCodeIdentifier
from fleet import worker_limits

MODEL = os.environ.get("FLEET_OPENCODE_MODEL", "")
# The install configuration sets it; with neither it nor an agent endpoint, a local job fails clearly.
BASE_URL = os.environ.get("FLEET_OPENCODE_BASE_URL", "")
# OpenCode can report the session idle for a moment after prompt_async returns,
# before its first reply exists. Only a reply-less idle past this is a failure.
START_GRACE_SECONDS = 180
REQUEST_TIMEOUT = 15


def read_only_permission(writable: tuple[str, ...] = (), *, local: bool = False,
                         team: bool = False) -> dict:
    """OpenCode permission rules for a worker that may only read the checkout.

    `edit` covers OpenCode's write, edit and patch tools; its patterns match
    the path relative to OpenCode's worktree, and the last matching rule wins,
    so the named files stay writable and nothing else is. The worktree is
    /workspace when git accepts the checkout (SERVE_COMMAND sets
    safe.directory for it); should git refuse it, OpenCode falls back to "/",
    making the path `workspace/<name>`. Both spellings are allowed.

    Bash is denied outright rather than allowlisted: read, glob and grep cover
    reading, and a shell allowlist still lets redirections and `find -exec`
    write. Everything is denied, never `ask`: a headless server has no one to
    answer, and a denial reaches the model as a tool error it can act on. The
    headless_permission() rules (doom_loop and external_directory denied,
    reads allowed) still apply.

    *team* allows the team endpoint's three tools by name (team_send_to_agent,
    team_read_inbox, team_list_team): they carry messages and cannot touch files.
    """
    edit = {"*": "deny"}
    for name in launch.writable_names(writable):
        edit[name] = edit[f"workspace/{name}"] = "allow"
    # task is denied too: a reviewer told it cannot run commands delegated them to
    # a Task subagent, which had the same denials and looped until the deadline.
    # Claude Code's read-only workers have no Task tool either.
    rules = {**headless_permission(), "edit": edit, "bash": "deny", "webfetch": "deny",
             "websearch": "deny", "task": "deny", f"{SEARCH_MCP_NAME}_*": "deny"}
    # Local read-only reviewers have repeatedly loaded unrelated skills instead
    # of returning a verdict. They need repository reads, not the skill tool.
    if local:
        rules["skill"] = "deny"
    if team:
        rules.update({f"{TEAM_MCP_NAME}_{tool}": "allow" for tool in TEAM_TOOLS})
    return rules


def config(provider: str = "local", token: str | None = None, *, read_only: bool = False,
           writable: tuple[str, ...] = (), model: str | None = None,
           base_url: str | None = None, team_token: str | None = None,
           agent_id: str | None = None) -> tuple[str, dict]:
    """OPENCODE_CONFIG_CONTENT and the prompt's model for one tier.

    Every agent gets headless_permission(), so nothing waits on an answer;
    *read_only* uses read_only_permission(*writable*) instead.

    Codex reaches the subscription only through the broker: the grant token is
    its API key, and the broker swaps in the real credential on the host. The
    title model is pinned to the same model, which the broker allows.

    *model* and *base_url* (local only) come from the agent's settings; the
    env defaults serve when they are not given. *team_token* is a team
    worker's /team-mcp token; it adds the team entry (opencode_config.team_mcp),
    which a read-only worker keeps too.
    """
    if provider == "codex":
        if not token:
            raise ValueError("a codex worker needs a broker grant")
        model_id = model or launch.CODEX_MODEL
        name = f"openai/{model_id}"
        content = json.dumps({
            "model": name, "small_model": name,
            # Declared, so a model newer than OpenCode's bundled catalog still resolves (vap-a677).
            "provider": {"openai": {"options": {"baseURL": f"{broker_client.BROKER_URL}/v1",
                                                "apiKey": token},
                                    "models": {model_id: {}}}},
            "permission": headless_permission(),
            "mcp": {**mcp_servers(), **team_mcp(team_token),
                    **remote_mcp.servers(agent_id, harness="opencode")},
        })
        return _limited(content, read_only, writable), prompt_model(provider, model)
    if provider in usage.PROVIDERS:
        raise ValueError(f"no OpenCode configuration for {provider}")
    url = base_url or BASE_URL or fleet_settings.default_endpoint()
    content = local_model_config(
        model or MODEL, url, context_tokens=131072, output_tokens=16384,
        api_key=local_model_api_key(url), team_token=team_token,
        agent_id=agent_id,
    )
    return _limited(content, read_only, writable, local=True), prompt_model(provider, model)


def _limited(content: str, read_only: bool, writable: tuple[str, ...], *, local: bool = False) -> str:
    if not read_only:
        return content
    # The permission rules do not cover MCP tools, and Serena's can edit. The
    # team entry stays: its tools only carry messages.
    parsed = json.loads(content)
    team = {name: entry for name, entry in (parsed.pop("mcp", None) or {}).items() if name == TEAM_MCP_NAME}
    if team:
        parsed["mcp"] = team
    return json.dumps({**parsed, "permission": read_only_permission(writable, local=local, team=bool(team))})


def prompt_model(provider: str = "local", model: str | None = None) -> dict:
    """The model a prompt to this tier's worker names; needs no grant."""
    if provider == "codex":
        return {"providerID": "openai", "modelID": model or launch.CODEX_MODEL}
    return {"providerID": "fleet", "modelID": model or MODEL}


def start(workspace: str | Path, prompt: str, *, name: str, provider: str = "local",
          token: str | None = None, read_only: bool = False, writable: tuple[str, ...] = (),
          model: str | None = None, base_url: str | None = None,
          team_token: str | None = None, agent_id: str | None = None,
          compute_env: dict[str, str] | None = None) -> isolation.Worker:
    """Start the worker and submit *prompt*; return once OpenCode has accepted it."""
    return asyncio.run(_start(workspace, prompt, name,
                              *config(provider, token, read_only=read_only, writable=writable,
                                      model=model, base_url=base_url, team_token=team_token,
                                      agent_id=agent_id),
                              compute_env=compute_env if not read_only else None))


async def _start(workspace, prompt, name, content, model, *, compute_env: dict[str, str] | None = None):
    extra = {"compute_env": compute_env} if compute_env else {}
    worker = await start_opencode_worker(workspace, content, name=name, health_timeout=45, **extra)
    client = worker.client()
    try:
        session = await client.create_session()
        await client.post_prompt(session, {
            "messageID": OpenCodeIdentifier.ascending("message"),
            "parts": [{"type": "text", "text": prompt}],
            "model": model,
        })
        return isolation.Worker(worker.container, worker.endpoint, worker.password, session,
                                isolation.OPENCODE)
    except BaseException:
        await worker.stop()
        raise
    finally:
        await client.aclose()


def _request(worker: isolation.Worker, path: str, method: str = "GET", timeout: float = REQUEST_TIMEOUT,
             payload: dict | None = None):
    credentials = base64.b64encode(f"opencode:{worker.key}".encode()).decode()
    headers = {"Authorization": f"Basic {credentials}"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(worker.endpoint + path, method=method, headers=headers,
                                     data=json.dumps(payload).encode() if payload is not None else None)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"OpenCode {method} {path} -> {exc.code}") from exc
    return json.loads(body) if body else None


def _container(name: str) -> tuple[str, float | None]:
    """Docker's state and start time for *name*; ("", None) once it is gone."""
    result = subprocess.run(
        [isolation.DOCKER, "inspect", "--format", "{{.State.Status}} {{.State.StartedAt}}", name],
        text=True, capture_output=True, check=False, timeout=20)
    if result.returncode:
        detail = result.stderr.lower()
        if "no such object" in detail or "no such container" in detail:
            return "", None
        raise RuntimeError(f"could not inspect {name}: {result.stderr.strip()[:200]}")
    state, _, started = result.stdout.strip().partition(" ")
    try:
        # Docker reports nanoseconds; fromisoformat accepts at most microseconds.
        stamp = re.sub(r"(\.\d{6})\d+", r"\1", started).replace("Z", "+00:00")
        return state.lower(), datetime.fromisoformat(stamp).timestamp()
    except ValueError:
        return state.lower(), None


def terminal_status(worker: isolation.Worker) -> str | None:
    """FINISHED or ERROR once the worker's turn is over; None while it runs.

    An unanswered API with the container still running is ambiguous, so it
    reads as running: never duplicate work. A busy session quiet past its
    agent's idle limit, or past its agent's time limit, is aborted
    (fleet/worker_limits); there is no fixed wall-clock cap.
    """
    try:
        state, started = _container(worker.container)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None
    if state != "running":
        return "ERROR"
    # An unreadable start time fails closed: past the start grace, and counted
    # as quiet when no activity is seen, rather than never timing out a stuck worker.
    elapsed = time.time() - started if started is not None else float("inf")
    reject_permissions(worker)
    try:
        busy = (_request(worker, "/session/status") or {}).get(worker.conversation)
        if not busy or busy.get("type") == "idle":
            messages = [message.get("info") or {} for message in
                        _request(worker, f"/session/{worker.conversation}/message") or []
                        if isinstance(message, dict)]
            last = messages[-1] if messages else {}
            if last.get("role") == "assistant" and last.get("error"):
                return "ERROR"
            if last.get("role") == "assistant" and (last.get("time") or {}).get("completed"):
                return "FINISHED"
            # A prompt with no reply yet (the first, or a later steering
            # message) gets the same start grace, counted from when it was sent.
            waited = elapsed
            created = (last.get("time") or {}).get("created") if last.get("role") == "user" else None
            if isinstance(created, (int, float)):
                waited = time.time() - created / 1000
            if waited > START_GRACE_SECONDS:
                return "ERROR"
    except (OSError, ValueError, RuntimeError):
        pass
    if elapsed > worker_limits.soonest(worker.container) and _stopped(worker, started):
        try:
            _request(worker, f"/session/{worker.conversation}/abort", "POST")
        except (OSError, ValueError, RuntimeError):
            pass  # The controller's stop removes the container regardless.
        return "ERROR"
    return None


def _stopped(worker: isolation.Worker, started: float | None) -> bool:
    """Whether the worker must stop (fleet/worker_limits.stopped), its session's
    messages and parts being the activity record. An unanswered API is ambiguous:
    it is not counted as quiet, so only the time limit can stop the worker."""
    try:
        messages = _request(worker, f"/session/{worker.conversation}/message", timeout=60) or []
        last = worker_limits.last_session_activity(messages)
    except (OSError, ValueError, RuntimeError):
        last = time.time()
    return worker_limits.stopped(worker.container, last, started)


def reject_permissions(worker: isolation.Worker) -> int:
    """Refuse every pending OpenCode permission request; return how many.

    The worker's configuration never asks (headless_permission), so this is
    a backstop for a rule a future OpenCode adds: an unanswered request would
    hold the turn until the deadline. The container serves only this worker,
    so every request, including a Task child session's, is its own.
    """
    try:
        pending = _request(worker, "/permission") or []
    except (OSError, ValueError, RuntimeError):
        return 0
    rejected = 0
    for request in pending:
        request_id = request.get("id") if isinstance(request, dict) else None
        if not isinstance(request_id, str) or not request_id:
            continue
        try:
            _request(worker, f"/permission/{request_id}/reply", "POST",
                     payload={"reply": "reject", "message": REJECT_MESSAGE})
            rejected += 1
        except (OSError, ValueError, RuntimeError):
            pass  # Already answered, or the next scan retries.
    return rejected


def send_prompt(worker: isolation.Worker, text: str, model: dict, timeout: float = REQUEST_TIMEOUT) -> None:
    """Queue *text* on the worker's session; OpenCode picks it up after the current step.

    prompt_async returns once the message is accepted, so a busy session
    continues into it rather than ending its turn.
    """
    _request(worker, f"/session/{worker.conversation}/prompt_async", "POST", timeout, {
        "messageID": OpenCodeIdentifier.ascending("message"),
        "parts": [{"type": "text", "text": text}],
        "model": model,
    })


def _is_prompt(message: dict) -> bool:
    """A user message someone sent, not one OpenCode wrote while compacting.

    Compaction adds a user message holding a `compaction` part and then a
    synthetic "Continue..." one; the turn's later replies answer those.
    """
    parts = [part for part in message.get("parts") or [] if isinstance(part, dict)]
    if any(part.get("type") == "compaction" for part in parts):
        return False
    texts = [part for part in parts if part.get("type") == "text"]
    return not texts or not all(part.get("synthetic") is True for part in texts)


def _prompt_for(info: dict, prompts: dict[str, int | None]) -> str:
    """The prompt an assistant message answers: its parent, or after compaction
    the last prompt created strictly before it (see fleet/opencode_attribution.py)."""
    parent = info.get("parentID")
    if parent in prompts:
        return parent
    created = created_epoch_ms(info)
    if created is not None:
        earlier = [(at, prompt) for prompt, at in prompts.items() if at is not None and at < created]
        if earlier:
            return max(earlier)[1]
    return parent or info.get("id") or ""


def fetch_events(worker: isolation.Worker, timeout: float = 4) -> list[dict]:
    """The session's activity so far, in the shape Vapula stores for OpenCode.

    Each poll rereads the whole session; the store keeps one row per event ID,
    and a part's ID changes only when its content does. A compaction summary
    is OpenCode's bookkeeping, so only its error shows. Tool calls inside a
    Task's child session are read too and tagged with the task's callID.
    """
    messages = [message for message in
                _request(worker, f"/session/{worker.conversation}/message", timeout=timeout) or []
                if isinstance(message, dict) and isinstance(message.get("info"), dict)]
    prompts = {message["info"]["id"]: created_epoch_ms(message["info"]) for message in messages
               if message["info"].get("role") == "user" and isinstance(message["info"].get("id"), str)
               and _is_prompt(message)}
    events: list[dict] = []
    tasks: list[tuple[str, str, str]] = []
    for message in messages:
        info = message["info"]
        if info.get("role") != "assistant":
            continue
        prompt_id = _prompt_for(info, prompts) or worker.conversation
        parts = [part for part in message.get("parts") or [] if isinstance(part, dict)]
        found = []
        if info.get("summary") is not True:
            for part in parts:
                child = task_child_session(part)
                if child and part.get("callID"):
                    tasks.append((prompt_id, str(part["callID"]), child))
                found.append(part_activity(part, prompt_id, {"childSessionId": child} if child else None))
        if info.get("error"):
            error = (error_message(info["error"]) or json.dumps(info["error"], default=str))[:2000]
            found.append(("error:" + str(info.get("id")), {"type": "error", "error": error,
                                                         "messageId": prompt_id}))
        events.extend(_stamped(found, prompt_id, info))
    for prompt_id, call_id, child in tasks[-MAX_CHILD_SESSIONS:]:
        events.extend(_child_events(worker, prompt_id, call_id, child, timeout))
    return events


# A Task child is reread on every poll; the latest few cover what a thread shows live.
MAX_CHILD_SESSIONS = 8


def _child_events(worker: isolation.Worker, prompt_id: str, call_id: str, child: str,
                  timeout: float) -> list[dict]:
    try:
        messages = _request(worker, f"/session/{child}/message", timeout=timeout) or []
    except (OSError, ValueError, RuntimeError):
        return []  # Best effort: the parent's task tool call still shows progress.
    events: list[dict] = []
    for message in messages:
        info = message.get("info") if isinstance(message, dict) else None
        if not isinstance(info, dict) or info.get("role") != "assistant" or info.get("summary") is True:
            continue
        found = [child_part_activity(part, prompt_id, child, call_id)
                 for part in message.get("parts") or [] if isinstance(part, dict)]
        events.extend(_stamped(found, prompt_id, info))
    return events


def _stamped(found, prompt_id: str, info: dict) -> list[dict]:
    created = created_epoch_ms(info)
    timestamp = (datetime.fromtimestamp(created / 1000, timezone.utc).isoformat()
                 if created is not None else None)
    return [{**activity, "id": stable_event_id(prompt_id, source_id),
             "messageId": prompt_id, "timestamp": timestamp}
            for source_id, activity in filter(None, found)]
