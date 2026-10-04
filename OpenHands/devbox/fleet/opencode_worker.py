"""Scanner-owned OpenCode workers that keep running after the scan exits.

The scanner is a short timer job, so it cannot hold a prompt open the way
Messenger's runtime does. It starts the worker, submits the issue prompt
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
from fleet.harness_contract import stable_event_id
from fleet.opencode_config import local_model_config
from fleet.opencode_docker import start_opencode_worker
from fleet.opencode_harness import part_activity
from fleet.opencode_identifier import OpenCodeIdentifier

MODEL = os.environ.get("FLEET_OPENCODE_MODEL", "nemotron-lightning:128k")
BASE_URL = os.environ.get("FLEET_OPENCODE_BASE_URL", "http://172.17.0.1:8787/v1")
# The 2026-10-03 spike finished a real multi-file issue in about five minutes.
MAX_SECONDS = int(os.environ.get("FLEET_OPENCODE_MAX_SECONDS", "3600"))
# OpenCode can report the session idle for a moment after prompt_async returns,
# before its first reply exists. Only a reply-less idle past this is a failure.
START_GRACE_SECONDS = 180
REQUEST_TIMEOUT = 15


def config(provider: str = "local", token: str | None = None) -> tuple[str, dict]:
    """OPENCODE_CONFIG_CONTENT and the prompt's model for one tier.

    Codex reaches the subscription only through the broker: the grant token is
    its API key, and the broker swaps in the real credential on the host. The
    title model is pinned to the same model, which the broker allows.
    """
    if provider == "codex":
        if not token:
            raise ValueError("a codex worker needs a broker grant")
        model = f"openai/{launch.CODEX_MODEL}"
        content = json.dumps({
            "model": model, "small_model": model,
            "provider": {"openai": {"options": {"baseURL": f"{broker_client.BROKER_URL}/v1",
                                                "apiKey": token}}},
        })
        return content, {"providerID": "openai", "modelID": launch.CODEX_MODEL}
    if provider in usage.PROVIDERS:
        raise ValueError(f"no OpenCode configuration for {provider}")
    content = local_model_config(
        MODEL, BASE_URL, context_tokens=131072, output_tokens=16384,
        api_key="headroom-local" if "8787" in BASE_URL else None,
    )
    return content, {"providerID": "fleet", "modelID": MODEL}


def start(workspace: str | Path, prompt: str, *, name: str, provider: str = "local",
          token: str | None = None) -> isolation.Worker:
    """Start the worker and submit *prompt*; return once OpenCode has accepted it."""
    return asyncio.run(_start(workspace, prompt, name, *config(provider, token)))


async def _start(workspace, prompt, name, content, model):
    worker = await start_opencode_worker(workspace, content, name=name, health_timeout=45)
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


def _request(worker: isolation.Worker, path: str, method: str = "GET", timeout: float = REQUEST_TIMEOUT):
    credentials = base64.b64encode(f"opencode:{worker.key}".encode()).decode()
    request = urllib.request.Request(worker.endpoint + path, method=method,
                                     headers={"Authorization": f"Basic {credentials}"})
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


def _replies(messages):
    return [message.get("info") or {} for message in messages or []
            if isinstance(message, dict) and (message.get("info") or {}).get("role") == "assistant"]


def terminal_status(worker: isolation.Worker) -> str | None:
    """FINISHED or ERROR once the worker's turn is over; None while it runs.

    An unanswered API with the container still running is ambiguous, so it
    reads as running until the deadline: never duplicate work.
    """
    try:
        state, started = _container(worker.container)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None
    if state != "running":
        return "ERROR"
    # An unreadable start time fails closed: past the grace and the deadline,
    # rather than never timing out a stuck worker.
    elapsed = time.time() - started if started is not None else float("inf")
    try:
        busy = (_request(worker, "/session/status") or {}).get(worker.conversation)
        if not busy or busy.get("type") == "idle":
            replies = _replies(_request(worker, f"/session/{worker.conversation}/message"))
            if replies and replies[-1].get("error"):
                return "ERROR"
            if replies and (replies[-1].get("time") or {}).get("completed"):
                return "FINISHED"
            if elapsed > START_GRACE_SECONDS:
                return "ERROR"
    except (OSError, ValueError, RuntimeError):
        pass
    if elapsed > MAX_SECONDS:
        try:
            _request(worker, f"/session/{worker.conversation}/abort", "POST")
        except (OSError, ValueError, RuntimeError):
            pass  # The controller's stop removes the container regardless.
        return "ERROR"
    return None


def fetch_events(worker: isolation.Worker, timeout: float = 4) -> list[dict]:
    """The session's activity so far, in the shape Messenger stores for OpenCode.

    Each poll rereads the whole session; the store keeps one row per event ID,
    and a part's ID changes only when its content does.
    """
    events = []
    for message in _request(worker, f"/session/{worker.conversation}/message", timeout=timeout) or []:
        info = message.get("info") if isinstance(message, dict) else None
        if not isinstance(info, dict) or info.get("role") != "assistant":
            continue
        prompt_id = info.get("parentID") or info.get("id") or worker.conversation
        created = (info.get("time") or {}).get("created")
        timestamp = (datetime.fromtimestamp(created / 1000, timezone.utc).isoformat()
                     if isinstance(created, (int, float)) else None)
        found = [part_activity(part, prompt_id) for part in message.get("parts") or []
                 if isinstance(part, dict)]
        if info.get("error"):
            error = json.dumps(info["error"], default=str)[:2000]
            found.append(("error:" + str(info.get("id")), {"type": "error", "error": error,
                                                         "messageId": prompt_id}))
        for source_id, activity in filter(None, found):
            events.append({**activity, "id": stable_event_id(prompt_id, source_id),
                           "messageId": prompt_id, "timestamp": timestamp})
    return events
