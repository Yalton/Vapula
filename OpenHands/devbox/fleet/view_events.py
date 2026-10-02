"""Turn a worker's agent-server events into the steps the Canvas Fleet page shows.

Pure functions: fleet-view fetches events and writes files.  This module
decides what someone watching a worker sees, and what they must never see.
Canvas is reachable LAN-wide without a login, so text is redacted before it
is clipped; clipping first could leave a fragment of a secret behind.
"""

from __future__ import annotations

import json
import re

DETAIL_LIMIT = 4096
SUMMARY_LIMIT = 300
STEP_LIMIT = 500
REDACTED = "[redacted]"
# Credential variables a worker's environment can hold, in shell (NAME=value,
# NAME='value') and JSON ("NAME": "value") spellings.
_ASSIGNMENT = re.compile(
    r"((?<![A-Za-z0-9_])(?:ANTHROPIC_API_KEY|ANTHROPIC_AUTH_TOKEN|OPENAI_API_KEY|CODEX_API_KEY"
    r"|OH_SESSION_API_KEYS_\w+|SESSION_API_KEY)[\"']?\s*[=:]\s*[\"']?)([^\s\"',]+)")
_DROPPED = {"SystemPromptEvent", "ConversationStateUpdateEvent", "ObservationEvent"}


def utc(timestamp: str) -> str:
    """Mark a naive agent-server timestamp (UTC in the container) as UTC."""
    if not isinstance(timestamp, str):
        return ""
    if timestamp and not timestamp.endswith("Z") and "+" not in timestamp[10:] and "-" not in timestamp[10:]:
        return timestamp + "Z"
    return timestamp


def redact(text: str, secrets) -> str:
    # Sort secrets by length descending to replace longer ones first,
    # preventing a shorter secret that is a prefix from leaving the longer one's tail
    for secret in sorted((s for s in secrets if s), key=len, reverse=True):
        text = text.replace(secret, REDACTED)
    return _ASSIGNMENT.sub(lambda match: match.group(1) + REDACTED, text)


def _text(parts) -> str:
    if isinstance(parts, str):
        return parts
    return "".join(part.get("text", "") for part in parts or [] if isinstance(part, dict))


def _first_line(text: str) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


def _dump(value) -> str:
    return value if isinstance(value, str) else json.dumps(value, indent=1, ensure_ascii=False)


def _step(event, kind, summary, detail="", clip="head"):
    return {"time": utc(event.get("timestamp") or ""), "type": kind, "summary": summary,
            "detail": detail, "clip": clip}


def _action(event, results):
    steps = []
    thought = _text(event.get("thought")).strip() or (event.get("reasoning_content") or "").strip()
    if thought:
        steps.append(_step(event, "message", _first_line(thought), thought))
    action = event.get("action") or {}
    kind = action.get("kind")
    observation = (results.get(event.get("tool_call_id")) or {}).get("observation") or {}
    output = _text(observation.get("content"))
    if kind == "TerminalAction":
        command = action.get("command", "")
        steps.append(_step(event, "command", "$ " + _first_line(command), f"$ {command}\n{output}", "tail"))
    elif kind == "FileEditorAction":
        if action.get("file_text") is not None:
            detail = action["file_text"]
        elif action.get("old_str") is not None:
            detail = f"--- old\n{action['old_str']}\n+++ new\n{action.get('new_str') or ''}"
        else:
            detail = output
        steps.append(_step(event, "file", f"{action.get('command', 'edit')} {action.get('path', '')}", detail))
    elif kind == "TaskTrackerAction":
        tasks = action.get("task_list") or observation.get("task_list") or []
        done = sum(1 for task in tasks if task.get("status") == "done")
        current = next((task.get("title", "") for task in tasks if task.get("status") == "in_progress"), "")
        summary = f"plan: {done}/{len(tasks)}" + (f", {current}" if current else "")
        detail = "\n".join(f"[{task.get('status', '?')}] {task.get('title', '')}" for task in tasks)
        steps.append(_step(event, "plan", summary, detail))
    elif kind == "FinishAction":
        message = action.get("message", "")
        steps.append(_step(event, "finish", _first_line(message) or "finished", message))
    else:
        steps.append(_step(event, "message", event.get("tool_name") or kind or "action",
                           _dump(action) + (f"\n{output}" if output else "")))
    return steps


def _acp(event):
    raw_input = event.get("raw_input") if isinstance(event.get("raw_input"), dict) else {}
    title = event.get("title") or event.get("tool_kind") or "tool"
    kind = event.get("tool_kind")
    status = event.get("status", "")
    # Append " (running)" to summary if this is a pending ACP call
    running_suffix = " (running)" if status == "pending" else ""
    if kind == "execute":
        command = raw_input.get("command") or title
        summary = "$ " + _first_line(command) + running_suffix
        return [_step(event, "command", summary,
                      f"$ {command}\n{_dump(event.get('raw_output') or '')}", "tail")]
    if kind in ("edit", "read"):
        return [_step(event, "file", title + running_suffix,
                      _dump(raw_input.get("content") or event.get("raw_output") or raw_input))]
    return [_step(event, "message", title + running_suffix, _dump(event.get("raw_output") or raw_input))]


def _steps(event, results, acp):
    kind = event.get("kind")
    if kind in _DROPPED:
        return []
    if kind == "MessageEvent":
        content = _text(event["llm_message"]["content"])
        if event.get("source") == "user":
            return [_step(event, "task", "Task: " + _first_line(content), content)]
        return [_step(event, "message", _first_line(content), content)]
    if kind == "ActionEvent":
        return _action(event, results)
    if kind == "ACPToolCallEvent":
        return _acp(event) if acp.get(event.get("tool_call_id")) is event else []
    if kind and kind.endswith("ErrorEvent"):
        detail = str(event.get("detail", ""))
        return [_step(event, "error", f"{event.get('code', kind)}: {_first_line(detail)}", detail)]
    return []


def steps_from_events(events: list[dict]) -> list[dict]:
    events = [event for event in events if isinstance(event, dict)]
    # Only index events with string tool_call_id to avoid unhashable types
    results = {event.get("tool_call_id"): event for event in events
               if event.get("kind") == "ObservationEvent" and isinstance(event.get("tool_call_id"), str)}
    # An ACP call reports pending, then completed or failed; keep the latest report for each id.
    # Later events overwrite earlier ones, so we show only the most recent status for each tool_call_id.
    acp = {event.get("tool_call_id"): event for event in events
           if event.get("kind") == "ACPToolCallEvent" and isinstance(event.get("tool_call_id"), str)}
    steps = []
    for event in events:
        try:
            steps.extend(_steps(event, results, acp))
        except Exception:  # noqa: BLE001 - one odd event must not blank the stream
            steps.append(_step(event, "error", "unreadable event"))
    return steps


def publish(steps: list[dict], secrets) -> tuple[list[dict], int]:
    """Redact, then clip and cap, steps bound for a file Canvas serves."""
    hidden = max(0, len(steps) - STEP_LIMIT)
    published = []
    for step in steps[hidden:]:
        detail = redact(str(step["detail"]), secrets)
        if len(detail) > DETAIL_LIMIT:
            cut = len(detail) - DETAIL_LIMIT
            detail = (f"[{cut} earlier characters cut]\n" + detail[-DETAIL_LIMIT:] if step["clip"] == "tail"
                      else detail[:DETAIL_LIMIT] + f"\n[{cut} more characters cut]")
        published.append({"time": step["time"], "type": step["type"],
                          "summary": redact(str(step["summary"]), secrets)[:SUMMARY_LIMIT], "detail": detail})
    return published, hidden
