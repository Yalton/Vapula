"""Antigravity-tier workers: Google's own `agy` CLI, headless, in the fleet worker container.

The container's main process is `agy -p` writing stream-json to stdout (stderr
joined to it, so the AGY_ERROR line lands in the same log). Docker keeps that
log after the process exits, so status and activity are read from it exactly as
for a Claude Code worker (fleet/claude_worker.py).

Unlike Claude and Codex, no broker grant carries the traffic: Antigravity's
terms forbid third-party software from using or refreshing its OAuth token, so
the worker holds that token itself. It gets a throwaway copy of the master
home's .gemini (fleet/antigravity.copy_home), mounted read-only and copied into
its private tmpfs home before agy starts; a token agy refreshes there dies with
the container. The copy on the host is removed when the worker stops.

UNVERIFIED until a real sign-in: the stream-json event fields beyond `type`
(init, step_update, result) are read defensively, and a read-only worker relies
on agy's settings.json permission rules (antigravity.worker_settings).
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
import uuid
from pathlib import Path

from fleet import antigravity, isolation, subscription, usage
from fleet.harness_contract import stable_event_id
from fleet.opencode_event_size import truncate_tool_call

MODEL = os.environ.get("FLEET_AGY_MODEL", "gemini-4-argon")
MAX_SECONDS = int(os.environ.get("FLEET_AGY_MAX_SECONDS", "3600"))
ENDPOINT = "docker:logs"
KEY = "none"
# Where the worker's copy of the master home is mounted, read-only.
HOME_MOUNT = "/fleet-agy"
LABEL = f"fleet.provider={antigravity.PROVIDER}"

# The copy goes into the private tmpfs home with umask 077 (the token stays the worker user's);
# umask 0007 then keeps the checkout group-writable as for every worker. The prompt and settings
# travel in the environment to avoid shell quoting.
COMMAND = (
    f'umask 0077; mkdir -p "$HOME/.gemini" && cp -R {HOME_MOUNT}/.gemini/. "$HOME/.gemini/"; '
    "umask 0007; git config --global --add safe.directory /workspace; "
    'exec agy -p "$FLEET_PROMPT" --output-format stream-json --model "$FLEET_AGY_MODEL" '
    '--print-timeout "$FLEET_AGY_TIMEOUT" --settings "$FLEET_AGY_SETTINGS" '
    "--dangerously-skip-permissions 2>&1"
)
# A read-only worker (a planner, a reviewer) runs without auto-approval: headless agy then
# refuses every tool action its settings.json does not allow (antigravity.worker_settings).
READ_ONLY_COMMAND = COMMAND.replace(" --dangerously-skip-permissions", "")


def launch_args(name: str, checkout: Path, prompt: str, session: str, home: Path, *,
                read_only: bool = False, model: str | None = None) -> tuple[list[str], dict[str, str]]:
    """The docker argv and the environment values it forwards (`isolation.env_args`)."""
    env = {
        **isolation.WORKER_PYTHON_ENV,
        "FLEET_PROMPT": prompt, "FLEET_AGY_MODEL": model or MODEL, "FLEET_SESSION": session,
        "FLEET_AGY_TIMEOUT": f"{MAX_SECONDS}s", "FLEET_AGY_SETTINGS": f"{HOME_MOUNT}/{antigravity.SESSION_SETTINGS}",
        # The image pins agy; its self-updater must never replace it mid-run.
        "AGY_CLI_DISABLE_AUTO_UPDATE": "1",
        **isolation.catalog_env(),
    }
    command = READ_ONLY_COMMAND if read_only else COMMAND
    return isolation._hardening_args(name, checkout, network=isolation.WORKER_NETWORK, detached=True) + [
        "--label", LABEL,
        "--mount", f"type=bind,src={home},dst={HOME_MOUNT},readonly",
        *isolation.env_args(env), "--entrypoint", "/bin/sh", isolation.IMAGE, "-c", command,
    ], env


def start(workspace: str | Path, prompt: str, *, name: str, read_only: bool = False,
          writable: tuple[str, ...] = (), model: str | None = None, **_unused) -> isolation.Worker:
    """Start agy on *prompt*; return once its container is running.

    Refused (antigravity.NotConfigured) before anything starts when the owner
    has not signed in. Team and remote MCP servers are not given to agy yet.
    """
    checkout = Path(workspace).resolve()
    if not checkout.is_dir():
        raise RuntimeError(f"candidate workspace does not exist: {checkout}")
    home = antigravity.claim_home(None, None, name, read_only=read_only, writable=writable)
    session = str(uuid.uuid4())
    values = None
    try:
        args, values = launch_args(name, checkout, prompt, session, home, read_only=read_only, model=model)
        isolation._run(args, env=values, timeout=60)
    except subprocess.CalledProcessError as exc:
        isolation.stop_worker(name)
        raise RuntimeError(f"antigravity worker {name} failed to start: docker run exited {exc.returncode}: "
                           f"{isolation.launch_diagnostic(exc.stderr, values)}") from None
    except BaseException:
        isolation.stop_worker(name)
        raise
    return isolation.Worker(name, ENDPOINT, KEY, session, isolation.ANTIGRAVITY)


def _messages(lines):
    """(stamp, line, JSON object or None) for each log line."""
    for stamp, line in lines:
        try:
            message = json.loads(line)
        except ValueError:
            message = None
        yield stamp, line, message if isinstance(message, dict) else None


def _failed(result: dict) -> bool:
    status = str(result.get("status") or result.get("subtype") or "").lower()
    return bool(result.get("is_error") or result.get("error") or result.get("finished_reason")
                or status in ("error", "failed", "failure"))


def terminal_status(worker: isolation.Worker) -> str | None:
    """FINISHED once agy exits 0 without an error result; ERROR otherwise.

    agy exits 3 (with an AGY_ERROR line) when a turn ends on a model or agent
    failure, and its result carries finished_reason when a turn was cut short.
    A running worker past its deadline is ERROR. An unanswered Docker reads as running.
    """
    from fleet import claude_worker
    try:
        state, code, started = claude_worker._inspect(worker.container)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None
    if state == "running":
        # agy's own --print-timeout ends the turn first; this is the backstop.
        return "ERROR" if started is None or time.time() - started > MAX_SECONDS + 300 else None
    if state != "exited" or code != 0:
        return "ERROR"
    try:
        results = [message for _, _, message in _messages(claude_worker._log_lines(worker.container))
                   if message is not None and message.get("type") == "result"]
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return "ERROR"
    return "ERROR" if results and _failed(results[-1]) else "FINISHED"


def _text(message: dict):
    for source in (message, message.get("step") if isinstance(message.get("step"), dict) else {}):
        for key in ("text", "content", "delta", "message", "output", "response", "result"):
            value = source.get(key)
            if isinstance(value, str) and value:
                return value
    return ""


def _tool_status(message: dict) -> str:
    status = str(message.get("status") or message.get("state") or "").lower()
    if any(word in status for word in ("error", "fail", "denied", "cancel")):
        return "error"
    if any(word in status for word in ("done", "complete", "success", "finished")):
        return "completed"
    return "running"


def _error_line(line: str) -> bool:
    flat = line.strip().lower()
    return (flat.startswith(("agy_error", "error:", "fatal")) or usage.limit_error(line) or usage.capacity_error(line)
            or any(sign in flat for sign in usage.AUTH_SIGNS))


def _activities(message: dict | None, line: str, session: str):
    """agy's stream-json (or its plain stderr lines) as the activity events Vapula shows."""
    if message is None:
        if _error_line(line):
            yield 0, {"type": "error", "error": line.strip()[:2000], "messageId": session}
        return
    kind = message.get("type")
    if kind == "step_update":
        step = message.get("step") if isinstance(message.get("step"), dict) else {}
        tool = message.get("tool_name") or step.get("tool_name")
        text = _text(message)
        if tool:
            args = message.get("tool_info") if isinstance(message.get("tool_info"), dict) else {}
            yield 0, truncate_tool_call({
                "type": "tool_call", "tool": str(tool), "args": args,
                "callId": str(message.get("step_id") or message.get("id") or ""),
                "status": _tool_status(message), "output": text, "messageId": session})
        elif text:
            yield 0, {"type": "token", "content": text, "messageId": session,
                      "partId": str(message.get("step_id") or message.get("id") or "")}
    elif kind == "result":
        if _failed(message):
            why = (message.get("error") if isinstance(message.get("error"), str) else "") or _text(message) \
                or str(message.get("finished_reason") or "agy ended with an error")
            yield 0, {"type": "error", "error": why[:2000], "messageId": session}
        else:
            text = _text(message)
            if text:
                yield 2, {"type": "token", "content": text, "messageId": session, "partId": "result"}
        yield 1, {"type": "step_finish", "messageId": session, "stepId": "result",
                  "tokens": message.get("usage") if isinstance(message.get("usage"), dict) else {}, "cost": 0}
    elif kind == "error":
        yield 0, {"type": "error", "error": (_text(message) or json.dumps(message))[:2000], "messageId": session}


def fetch_events(worker: isolation.Worker, since: str | None = None, timeout: float = 4) -> list[dict]:
    """Activity at or after *since*; event IDs depend only on the log line."""
    from fleet import claude_worker
    events = []
    for stamp, line, message in _messages(claude_worker._log_lines(worker.container, since, timeout)):
        digest = hashlib.sha256(f"{stamp} {line}".encode()).hexdigest()
        for index, activity in _activities(message, line, worker.conversation):
            events.append({**_redacted(activity), "id": stable_event_id(worker.conversation, f"{digest}:{index}"),
                           "timestamp": stamp})
    return events


def _redacted(value):
    """*value* with every string passed through subscription.redact: the agent holds a
    Google token, and anything it prints is stored and shown."""
    if isinstance(value, str):
        return subscription.redact(value)
    if isinstance(value, dict):
        return {key: _redacted(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redacted(item) for item in value]
    return value
