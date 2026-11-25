"""Translate a local OpenCode session into the fleet harness contract.

Adapted from background-agents' opencode_stream.py at commit
1fdbd907c03fa6e9531f1896b8eb242ddef5fe25 (MIT). See OPEN_INSPECT_LICENSE.txt.
The context-overflow handling follows its _on_session_error and
_unrecovered_overflow_events, and accumulating text deltas per part follows
its _handle_part cumulative_text (packages/sandbox-runtime/src/sandbox_runtime/
harness/opencode_stream.py).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import json
import time
from typing import Any, Callable

import httpx

from fleet.harness_contract import EventSink, HarnessPrompt, TurnOutcome, forward_activity
from fleet.opencode_attribution import (
    AssistantMessageDisposition, ChildActivityCorrelator, MessageAttribution, MessageDisposition,
    PendingChildActivity, PendingChildError, created_epoch_ms,
)
from fleet.opencode_client import OpenCodeClient
from fleet.opencode_config import REJECT_MESSAGE
from fleet.opencode_event_size import truncate_tool_call
from fleet.opencode_identifier import OpenCodeIdentifier

CONTEXT_OVERFLOW_ERROR = "ContextOverflowError"
# covers_pushes reads which queued users one model request answers from the
# run loop of this OpenCode release (packages/opencode/src/session/prompt.ts,
# runLoop and filterCompactedEffect). test_opencode_harness checks it against
# the worker image's pin, so a version bump fails until the rule is re-checked.
PUSH_COVERAGE_OPENCODE_VERSION = "1.18.29"
# After an idle that leaves an accepted push unanswered, how long the turn waits
# for OpenCode to take it up before treating it as dropped.
PUSH_GRACE_SECONDS = 60

# A streaming text part is stored as whole-text snapshots, so each one costs a
# row holding everything so far. One per part per second at most, and only
# once the text has grown by a quarter since the last: a part's rows then sum
# to about five times its final length, however long it streams. The final
# text always follows when the part completes.
SNAPSHOT_INTERVAL_SECONDS = 1.0
SNAPSHOT_GROWTH = 0.25
TOOL_ERROR_CHARS = 4000  # a failed tool call's error text kept on its event


def _session_activity(event: dict[str, Any], own_users: set[str] | list[str] = ()) -> bool:
    """Whether *event* shows OpenCode working (a message or part, or a busy or retrying status),
    as opposed to an idle, a heartbeat or the connection. OpenCode's echo of a user message
    this harness posted (*own_users*: its IDs) is not work: storing a queued push says nothing
    about whether it will be answered."""
    kind = event.get("type")
    props = event.get("properties")
    props = props if isinstance(props, dict) else {}
    if kind in ("message.updated", "message.part.updated", "message.part.delta"):
        info = props.get("info") if isinstance(props.get("info"), dict) else {}
        part = props.get("part") if isinstance(props.get("part"), dict) else {}
        message_id = info.get("id") or part.get("messageID") or props.get("messageID")
        return message_id not in own_users
    status = props.get("status")
    return kind == "session.status" and isinstance(status, dict) and status.get("type") != "idle"


def is_context_overflow(error: object) -> bool:
    """OpenCode's NamedError for a request the model's context could not hold."""
    return isinstance(error, dict) and error.get("name") == CONTEXT_OVERFLOW_ERROR


def error_message(error: object) -> str | None:
    """The message of an OpenCode NamedError ({"name", "data": {"message"}}), or the error as text."""
    if isinstance(error, dict):
        data = error.get("data")
        if isinstance(data, dict) and data.get("message"):
            return str(data["message"])
        message = error.get("message") or error.get("name")
        return str(message) if message else None
    return str(error) if error else None


def part_activity(part: dict[str, Any], message_id: str,
                  extra: dict[str, Any] | None = None) -> tuple[str, dict[str, Any]] | None:
    """One OpenCode message part as an activity and its content-addressed source ID.

    A part is re-sent as it grows, so the source ID covers its content: each
    new version is a new activity, and Vapula shows the latest per part.
    *extra* fields (a child's parentCallId, a task's childSessionId) are part
    of that content.
    """
    part_id = part.get("id")
    if not isinstance(part_id, str) or not part_id:
        return None
    kind = part.get("type")
    if kind == "text":
        content = part.get("text")
        if not isinstance(content, str) or not content:
            return None
        activity = {"type": "token", "content": content, "messageId": message_id, "partId": part_id}
    elif kind == "tool":
        state = part.get("state")
        if not isinstance(state, dict):
            return None
        if state.get("status") in (None, "pending") and not state.get("input"):
            return None
        activity = {
            "type": "tool_call", "tool": part.get("tool", ""), "args": state.get("input", {}),
            "callId": part.get("callID", ""), "status": state.get("status", ""),
            "output": state.get("output", ""), "messageId": message_id,
        }
        # A failed call has no output: OpenCode puts the tool's error text, an MCP error result's
        # content included, in state.error. Kept bounded, so the store can tell a /team-mcp refusal.
        if state.get("status") == "error" and isinstance(state.get("error"), str) and state["error"]:
            activity["error"] = state["error"][:TOOL_ERROR_CHARS]
        activity = truncate_tool_call(activity)
    elif kind == "step-start":
        activity = {"type": "step_start", "messageId": message_id, "stepId": part_id}
    elif kind == "step-finish":
        activity = {"type": "step_finish", "messageId": message_id, "stepId": part_id,
                    "tokens": part.get("tokens", {}), "cost": part.get("cost", 0)}
    else:
        return None
    if extra:
        activity.update(extra)
    encoded = json.dumps(activity, sort_keys=True, default=str)
    return part_id + ":" + hashlib.sha256(encoded.encode()).hexdigest(), activity


def task_child_session(part: dict[str, Any]) -> str | None:
    """The child session a Task tool part delegated to, once OpenCode has started it."""
    if part.get("type") != "tool" or part.get("tool") != "task":
        return None
    state = part.get("state")
    metadata = state.get("metadata") if isinstance(state, dict) else None
    child = metadata.get("sessionId") if isinstance(metadata, dict) else None
    return child if isinstance(child, str) and child else None


def child_part_activity(part: dict[str, Any], message_id: str, child_session_id: str,
                        task_call_id: str | None) -> tuple[str, dict[str, Any]] | None:
    """A Task child's tool call, tagged with the parent task call it belongs to.

    Only tool calls are shown: the child's final text already comes back as
    the task tool's output, and step markers are not displayed.
    """
    if part.get("type") != "tool":
        return None
    extra: dict[str, Any] = {"childSessionId": child_session_id}
    if task_call_id:
        extra["parentCallId"] = task_call_id
    return part_activity(part, message_id, extra)


@dataclass
class _StreamingText:
    """A parent text part's text so far, rebuilt from message.part.delta."""

    message_id: str
    text: str
    last_snapshot_at: float
    last_snapshot_length: int = 0


class OpenCodeEventTranslator:
    """Attribute one prompt's events, including compaction and Task children, and deduplicate replays.

    Parent-session assistants count when they answer a user message of this
    prompt or, after compaction, were created after the prompt started (see
    fleet/opencode_attribution.py). Child sessions started by the Task tool
    are followed too; their tool calls are emitted tagged with the task's
    callID, and activity seen before the task names its child waits in a
    bounded queue.

    OpenCode streams text as message.part.delta events between a text part's
    start and completion updates; those are accumulated per part and emitted
    as throttled token snapshots (see SNAPSHOT_INTERVAL_SECONDS).
    """

    def __init__(self, session_id: str, prompt_user_id: str, message_id: str, *,
                 prompt_started_epoch_ms: int | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.session_id = session_id
        self.prompt_user_id = prompt_user_id
        self.message_id = message_id
        self.attribution = MessageAttribution(prompt_user_id, prompt_started_epoch_ms)
        self.children = ChildActivityCorrelator()
        self.assistants: set[str] = set()
        self.responded_user_ids: set[str] = set()
        self.user_order: dict[str, int] = {}
        self.compaction_users: set[str] = set()
        self.compaction_continuations: set[str] = set()
        self.replayed_users: set[str] = set()
        self.input_texts: dict[str, str] = {}
        self.completed_summaries: set[str] = set()
        self.compacted_users: set[str] = set()
        self.pending: dict[str, list[dict[str, Any]]] = {}
        self.seen: set[str] = set()
        self.error: str | None = None
        # A swallowed context overflow, cleared once its compaction lands.
        self.pending_overflow: str | None = None
        self.clock = clock
        self.streaming: dict[str, _StreamingText] = {}

    def register_input(self, user_id: str, text: str) -> None:
        self.input_texts[user_id] = text

    def feed(self, event: dict[str, Any], *, cancelled: bool = False) -> tuple[list[tuple[str, dict[str, Any]]], bool]:
        kind = event.get("type")
        props = event.get("properties")
        if not isinstance(props, dict):
            return [], False
        if kind == "session.created":
            info = props.get("info")
            if isinstance(info, dict) and info.get("parentID") == self.session_id and isinstance(info.get("id"), str):
                self.children.track(info["id"])
            return [], False
        part = props.get("part")
        if kind == "message.part.updated" and not isinstance(part, dict):
            return [], False
        event_session = props.get("sessionID") or (part if isinstance(part, dict) else {}).get("sessionID")
        if event_session != self.session_id:
            if self.children.is_tracked(event_session):
                return self._child_event(kind, props, event_session), False
            return [], False
        if kind == "message.updated":
            info = props.get("info")
            if not isinstance(info, dict) or not isinstance(info.get("id"), str):
                return [], False
            message_id = info["id"]
            if info.get("role") == "user":
                self.user_order.setdefault(message_id, len(self.user_order))
                self.attribution.add_user_message(message_id, created_epoch_ms(info))
                return [], False
            if info.get("role") != "assistant":
                return [], False
            disposition = self.attribution.assistant_disposition(
                message_id, info.get("parentID"), is_summary=info.get("summary") is True,
                created_epoch_ms=created_epoch_ms(info))
            if disposition is AssistantMessageDisposition.REJECT:
                return [], False
            self.assistants.add(message_id)
            if info.get("summary") is True and info.get("finish") and not info.get("error"):
                self.completed_summaries.add(info.get("parentID"))
            elif isinstance(info.get("parentID"), str) and not info.get("error"):
                self.responded_user_ids.add(info["parentID"])
            output: list[tuple[str, dict[str, Any]]] = []
            pending = self.pending.pop(message_id, [])
            if disposition is AssistantMessageDisposition.OUTPUT:
                for saved in pending:
                    output.extend(self._part(saved))
            if info.get("error"):
                self.error = error_message(info["error"]) or "OpenCode message error"
                output.extend(self._unique("error:" + message_id, {"type": "error", "error": self.error}))
            return output, False
        if kind == "message.part.delta":
            return self._delta(props), False
        if kind == "message.part.updated":
            message_id = part.get("messageID")
            if not isinstance(message_id, str):
                return [], False
            if (part.get("type") == "text" and message_id not in self.input_texts
                    and part.get("text") in self.input_texts.values()):
                # Overflow recovery copies the prior user's parts into a new
                # user message rather than marking a synthetic continuation.
                self.replayed_users.add(message_id)
            if part.get("type") == "compaction":
                self.compaction_users.add(message_id)
            if (part.get("type") == "text" and part.get("synthetic") is True
                    and isinstance(part.get("metadata"), dict)
                    and part["metadata"].get("compaction_continue") is True):
                self.compaction_continuations.add(message_id)
            self._track_text(part, message_id)
            child = task_child_session(part)
            call_id = part.get("callID")
            if child and isinstance(call_id, str) and call_id:
                self.children.associate(child, call_id)
            if self.attribution.is_assistant_allowed(message_id):
                output = self._part(part)
            else:
                self._buffer(message_id, part)
                output = []
            if child and isinstance(call_id, str) and call_id:
                for activity in self.children.release(child):
                    output.extend(self._pending_child(activity))
            if part.get("tool") == "task" and (part.get("state") or {}).get("status") in ("completed", "error"):
                self.children.close(str(call_id or ""))
            return output, False
        if kind == "session.compacted":
            self.attribution.mark_compacted()
            self.compacted_users.update(self.compaction_users & self.completed_summaries)
            self.pending_overflow = None
            return self._unique("compacted:" + self.session_id, {"type": "compaction", "messageId": self.message_id}), False
        if kind == "session.error":
            error = props.get("error")
            if is_context_overflow(error):
                # With automatic compaction on (OpenCode's default), this
                # announces recovery: session.compacted and more work follow.
                # Kept so an idle that never compacted still fails the turn.
                self.pending_overflow = error_message(error) or "Context overflow"
                return [], False
            self.error = error_message(error) or "OpenCode session error"
            return self._unique("session-error:" + self.error, {"type": "error", "error": self.error}), True
        if kind == "session.idle" or (kind == "session.status" and isinstance(props.get("status"), dict) and props["status"].get("type") == "idle"):
            done = cancelled or bool(self.assistants)
            output = []
            if done:
                # Children whose task never named them still show, untagged.
                for activity in self.children.flush():
                    output.extend(self._pending_child(activity))
                output.extend(self.unrecovered_overflow())
            return output, done
        return [], False

    def covers_pushes(self, accepted: list[str]) -> bool:
        """Whether the completed answer's model input included the accepted users.

        The pinned OpenCode run loop passes its complete un-compacted message
        stream to the model. During auto-compaction, its synthetic continuation
        is created after the summary and any retained tail, and that stream is
        passed to the next ordinary assistant. SSE user creation order identifies
        pushes admitted before that continuation; a later push cannot be covered
        by the earlier chain.
        """
        if not accepted:
            return True
        latest = accepted[-1]
        if latest in self.responded_user_ids:
            return True
        latest_order = self.user_order.get(latest)
        if latest_order is None:
            return False
        for continuation in (self.compaction_continuations | self.replayed_users) & self.responded_user_ids:
            continuation_order = self.user_order.get(continuation)
            if continuation_order is None or continuation_order <= latest_order:
                continue
            if any(self.user_order.get(compaction, continuation_order) < continuation_order
                   for compaction in self.compacted_users):
                return True
        return False

    def unanswered_pushes(self, accepted: list[str]) -> list[str]:
        """The tail of *accepted* (in submission order) no completed answer covered."""
        for count in range(len(accepted), 0, -1):
            if self.covers_pushes(accepted[:count]):
                return list(accepted[count:])
        return list(accepted)

    def _child_event(self, kind: object, props: dict[str, Any], child: str) -> list[tuple[str, dict[str, Any]]]:
        if kind == "message.updated":
            info = props.get("info")
            if not isinstance(info, dict) or info.get("role") != "assistant" or not isinstance(info.get("id"), str):
                return []
            disposition = self.children.authorize_or_queue_message(child, info["id"])
            if disposition is not MessageDisposition.AUTHORIZED:
                return []
            self.attribution.allow_assistant(info["id"])
            return self._drain_child(info["id"], child)
        if kind == "message.part.updated":
            part = props["part"]
            message_id = part.get("messageID")
            if not isinstance(message_id, str):
                return []
            if self.attribution.is_assistant_allowed(message_id):
                return self._child_part(part, child)
            self._buffer(message_id, part)
            return []
        if kind == "session.error":
            if is_context_overflow(props.get("error")):
                return []  # The child compacts and carries on, as the parent does.
            # The parent carries on after a failed sub-task; show it, never fail the turn.
            error = error_message(props.get("error")) or "Sub-task error"
            task_call_id = self.children.task_for_activity(child)
            if not task_call_id:
                self.children.queue_error(child, error)
                return []
            return self._child_error(child, error, task_call_id)
        return []

    def _track_text(self, part: dict[str, Any], message_id: str) -> None:
        """Follow a parent text part between its start and completion updates."""
        part_id = part.get("id")
        if part.get("type") != "text" or not isinstance(part_id, str) or not part_id:
            return
        if (part.get("time") or {}).get("end") is not None:
            self.streaming.pop(part_id, None)  # Its final text is emitted as a whole.
            return
        text = part.get("text") if isinstance(part.get("text"), str) else ""
        stream = self.streaming.get(part_id)
        if stream is None:
            self.streaming[part_id] = _StreamingText(message_id, text, self.clock())
        elif len(text) >= len(stream.text):
            stream.text = text

    def _delta(self, props: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        """Grow a text part from one delta; emit a snapshot when the throttle allows.

        Deltas for parts whose start was not seen (reasoning, or a part from
        before the subscription) are ignored: the completed part carries its
        whole text anyway.
        """
        part_id, delta = props.get("partID"), props.get("delta")
        stream = self.streaming.get(part_id) if isinstance(part_id, str) else None
        if stream is None or props.get("field") != "text" or not isinstance(delta, str) or not delta:
            return []
        stream.text += delta
        now = self.clock()
        if (now - stream.last_snapshot_at < SNAPSHOT_INTERVAL_SECONDS
                or len(stream.text) < stream.last_snapshot_length * (1 + SNAPSHOT_GROWTH)
                or not self.attribution.is_assistant_allowed(stream.message_id)):
            return []
        stream.last_snapshot_at = now
        stream.last_snapshot_length = len(stream.text)
        return self._part({"id": part_id, "type": "text", "text": stream.text})

    def unrecovered_overflow(self) -> list[tuple[str, dict[str, Any]]]:
        """The swallowed overflow as the turn's error when its compaction never came."""
        if self.pending_overflow is None or self.error is not None:
            return []
        self.error = self.pending_overflow
        return self._unique("session-error:" + self.error, {"type": "error", "error": self.error})

    def _child_part(self, part: dict[str, Any], child: str) -> list[tuple[str, dict[str, Any]]]:
        task_call_id = self.children.task_for_message(str(part.get("messageID")))
        translated = child_part_activity(part, self.message_id, child, task_call_id)
        return self._unique(*translated) if translated else []

    def _drain_child(self, message_id: str, child: str) -> list[tuple[str, dict[str, Any]]]:
        output: list[tuple[str, dict[str, Any]]] = []
        for saved in self.pending.pop(message_id, []):
            output.extend(self._child_part(saved, child))
        return output

    def _pending_child(self, activity: PendingChildActivity) -> list[tuple[str, dict[str, Any]]]:
        if isinstance(activity, PendingChildError):
            return self._child_error(activity.child_session_id, activity.error, self.children.task_for_pending(activity))
        self.attribution.allow_assistant(activity.message_id)
        return self._drain_child(activity.message_id, activity.child_session_id)

    def _child_error(self, child: str, error: str, task_call_id: str | None) -> list[tuple[str, dict[str, Any]]]:
        activity: dict[str, Any] = {"type": "error", "error": error, "childSessionId": child}
        if task_call_id:
            activity["parentCallId"] = task_call_id
        return self._unique(f"child-error:{child}:{error}", activity)

    def _buffer(self, message_id: str, part: dict[str, Any]) -> None:
        buffered = self.pending.setdefault(message_id, [])
        if len(buffered) < 2000:
            buffered.append(part)

    def _part(self, part: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        child = task_child_session(part)
        translated = part_activity(part, self.message_id, {"childSessionId": child} if child else None)
        return self._unique(*translated) if translated else []

    def _unique(self, source_id: str, activity: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        if source_id in self.seen:
            return []
        self.seen.add(source_id)
        return [(source_id, activity)]


async def reconcile_transcript(client: OpenCodeClient, session_id: str, prompt_user_id: str,
                               message_id: str, started_epoch_ms: int, messages: list[dict[str, Any]],
                               emit: EventSink, *, same_turn_users: set[str] | None = None,
                               unanswered: list[str] | None = None) -> dict[str, Any] | None:
    """Replay durable OpenCode parts under the original turn's activity IDs.

    This observes an existing turn. It never posts or aborts a prompt. The store's
    event ID constraint deduplicates parts already delivered by the old process.
    The returned assistant info is evidence for settlement only after status is idle.
    """
    translator = OpenCodeEventTranslator(session_id, prompt_user_id, message_id,
                                         prompt_started_epoch_ms=started_epoch_ms)
    same_turn_users = same_turn_users or set()
    replay_inputs: set[str] = set()
    replay_allowed = False
    started = False
    last_assistant: dict[str, Any] | None = None
    children: set[str] = set()

    async def feed(event: dict[str, Any]) -> None:
        activities, _ = translator.feed(event)
        for source_id, activity in activities:
            await forward_activity(activity, emit, message_id=message_id, source_event_id=source_id)

    for entry in messages:
        info = entry.get("info") if isinstance(entry, dict) else None
        if not isinstance(info, dict):
            continue
        if info.get("id") == prompt_user_id:
            started = True
        if not started:
            continue
        parts = [part for part in entry.get("parts") or [] if isinstance(part, dict)]
        if info.get("role") == "user" and info.get("id") != prompt_user_id:
            # A real later user starts a separate turn. Compaction's synthetic
            # continuation and compaction request still belong to this one.
            if info.get("id") not in same_turn_users and not any(
                    part.get("type") == "compaction" or part.get("synthetic") is True for part in parts):
                copied = [part.get("text") for part in parts if part.get("type") == "text"]
                if not (replay_allowed and copied and all(text in replay_inputs for text in copied)):
                    break
                replay_allowed = False
        if info.get("role") == "user" and (info.get("id") == prompt_user_id or info.get("id") in same_turn_users):
            for part in parts:
                if part.get("type") == "text" and isinstance(part.get("text"), str):
                    translator.register_input(info["id"], part["text"])
                    replay_inputs.add(part["text"])
        await feed({"type": "message.updated", "properties": {"sessionID": session_id, "info": info}})
        for part in parts:
            child = task_child_session(part)
            if child:
                children.add(child)
            await feed({"type": "message.part.updated", "properties": {"sessionID": session_id, "part": part}})
        if info.get("role") == "assistant":
            if info.get("summary") is True and (info.get("time") or {}).get("completed"):
                await feed({"type": "session.compacted", "properties": {"sessionID": session_id}})
                replay_allowed = True
            elif info.get("summary") is not True:
                last_assistant = info
                replay_allowed = False

    for child in children:
        try:
            child_messages = await client.messages(child)
        except (httpx.HTTPError, RuntimeError):
            continue  # The parent task part still reports its state.
        for entry in child_messages:
            info = entry.get("info") if isinstance(entry, dict) else None
            if not isinstance(info, dict):
                continue
            await feed({"type": "message.updated", "properties": {"sessionID": child, "info": info}})
            for part in entry.get("parts") or []:
                if isinstance(part, dict):
                    await feed({"type": "message.part.updated", "properties": {"sessionID": child,
                                                                                  "part": part}})
    if unanswered is not None:
        accepted = [entry["info"]["id"] for entry in messages if isinstance(entry, dict)
                    and isinstance(entry.get("info"), dict)
                    and entry["info"].get("id") in same_turn_users]
        unanswered[:] = translator.unanswered_pushes(accepted)
    return last_assistant if started else None


TOOL_LOOP_IDENTICAL_LIMIT = 4  # consecutive identical (tool, args) calls before aborting
TOOL_LOOP_NOOP_EDIT_LIMIT = 3  # consecutive no-op edits (oldString == newString) before aborting
TOOL_LOOP_CYCLE_REPEATS = 3    # repeats of a 2- or 3-step identical tool-call cycle before aborting


class _ToolLoopDetector:
    """Detect degenerate local-model tool-call loops in real time (vap-fd1o)."""

    def __init__(self) -> None:
        self._recent: list[tuple[str, str]] = []
        self._noop_edits = 0

    def observe(self, activity: dict[str, Any]) -> str | None:
        if activity.get("type") != "tool_call" or activity.get("childSessionId"):
            return None
        tool = str(activity.get("tool") or "")
        args = activity.get("args")
        if (tool == "edit" and isinstance(args, dict)
                and isinstance(args.get("oldString"), str)
                and args.get("oldString") == args.get("newString")):
            self._noop_edits += 1
            if self._noop_edits >= TOOL_LOOP_NOOP_EDIT_LIMIT:
                target = args.get("filePath") or "file"
                return f"aborted: agent stuck in repeated no-op edit loop on {target}"
        else:
            self._noop_edits = 0
        sig = (tool, json.dumps(args, sort_keys=True, separators=(",", ":"), default=str))
        self._recent.append(sig)
        if len(self._recent) > 24:
            self._recent = self._recent[-24:]
        if (len(self._recent) >= TOOL_LOOP_IDENTICAL_LIMIT
                and all(item == sig for item in self._recent[-TOOL_LOOP_IDENTICAL_LIMIT:])):
            return f"aborted: agent stuck in repeated tool-call loop ({tool})"
        for period in (2, 3):
            need = period * TOOL_LOOP_CYCLE_REPEATS
            if len(self._recent) >= need:
                tail = self._recent[-need:]
                unit = tail[:period]
                if len(set(unit)) > 1 and all(tail[i] == unit[i % period] for i in range(need)):
                    tools = " -> ".join(item[0] for item in unit)
                    return f"aborted: agent stuck in repeating {period}-step tool-call cycle ({tools})"
        return None


@dataclass
class _TurnState:
    session_id: str
    may_have_submitted: bool = False
    abort_requested: bool = False
    abort_error: BaseException | None = None
    abort_done: asyncio.Event = field(default_factory=asyncio.Event)
    stops_done: asyncio.Event = field(default_factory=asyncio.Event)
    stop_inflight: int = 0
    active: bool = True
    translator: OpenCodeEventTranslator | None = None
    pending_pushes: set[str] = field(default_factory=set)
    accepted_pushes: set[str] = field(default_factory=set)
    submitted_pushes: list[str] = field(default_factory=list)
    pushes_done: asyncio.Event = field(default_factory=asyncio.Event)

    def __post_init__(self) -> None:
        self.stops_done.set()
        self.pushes_done.set()


class OpenCodeHarness:
    def __init__(self, client: OpenCodeClient, *, provider: str, model: str,
                 max_duration_seconds: float | None = 3600, inactivity_timeout_seconds: float = 60,
                 push_grace_seconds: float = PUSH_GRACE_SECONDS) -> None:
        # max_duration_seconds None: a turn has no wall-clock cap, only the event stream's
        # inactivity timeout (a prompt may still set its own cap).
        if ((max_duration_seconds is not None and max_duration_seconds <= 0)
                or inactivity_timeout_seconds <= 0 or push_grace_seconds <= 0):
            raise ValueError("OpenCode prompt budgets must be positive")
        self.client = client
        self.provider = provider
        self.model = model
        self.max_duration_seconds = max_duration_seconds
        self.inactivity_timeout_seconds = inactivity_timeout_seconds
        self.push_grace_seconds = push_grace_seconds
        # The accepted pushes the last finished turn never answered (take_unanswered_pushes).
        self._unanswered_pushes: list[str] = []
        # time.monotonic() of the last event showing OpenCode at work, None before one. A long
        # reasoning stream stores no events, so callers that judge idleness by stored events read this.
        self.last_activity_at: float | None = None
        self.session_id: str | None = None
        self._submit_lock = asyncio.Lock()
        self._turn: _TurnState | None = None
        # Set once this harness has asked OpenCode to abort; cleared by an instance dispose.
        self._aborted = False

    async def resume_session(self, persisted_id: str) -> bool:
        if await self.client.session_exists(persisted_id):
            self.session_id = persisted_id
            return True
        return False

    async def create_session(self) -> None:
        self.session_id = await self.client.create_session()

    async def stop_execution(self, timeout_seconds: float) -> bool:
        turn = self._turn
        if turn is None or not turn.active:
            return False
        turn.stop_inflight += 1
        turn.stops_done.clear()
        try:
            async with asyncio.timeout(timeout_seconds):
                async with self._submit_lock:
                    if self._turn is not turn or not turn.active:
                        return False
                    turn.abort_requested = True
                    if not turn.may_have_submitted:
                        turn.abort_done.set()
                        return True
                    await self._abort_locked(turn)
                    return True
        finally:
            turn.stop_inflight -= 1
            if turn.stop_inflight == 0:
                turn.stops_done.set()

    async def push_prompt(self, prompt: HarnessPrompt, *, user_id: str | None = None) -> bool:
        """Queue a prompt behind the current step without aborting the active turn.

        OpenCode's prompt_async endpoint accepts another user message while a
        session is busy and runs it after the current assistant step. The
        active translator adopts that user message so the existing turn owns
        the queued response and does not settle before it completes.
        """
        turn = self._turn
        if turn is None or not turn.active or not turn.may_have_submitted or turn.translator is None:
            return False
        user_id = user_id or OpenCodeIdentifier.ascending("message")
        turn.pending_pushes.add(user_id)
        turn.pushes_done.clear()
        started = turn.translator.attribution.prompt_started_epoch_ms or 0
        turn.translator.attribution.add_user_message(user_id, max(int(time.time() * 1000), started + 1))
        turn.translator.register_input(user_id, prompt.text)
        model = prompt.model or self.model
        provider, model_id = model.split("/", 1) if "/" in model else (self.provider, model)
        body = {"messageID": user_id, "parts": [{"type": "text", "text": prompt.text}],
                "model": {"providerID": provider, "modelID": model_id}}
        try:
            async with self._submit_lock:
                if self._turn is not turn or not turn.active or turn.abort_requested:
                    return False
                # OpenCode may answer several queued users in one model step.
                # Record transport order; message IDs are not a safe ordering key.
                turn.submitted_pushes.append(user_id)
                await self.client.post_prompt(turn.session_id, body)
            return True
        except httpx.HTTPStatusError as exc:
            if 400 <= exc.response.status_code < 500:
                return False
            raise

    def finish_push(self, user_id: str, *, accepted: bool = False) -> bool:
        """Release a push's settlement gate after durable delivery is resolved.

        Only an *accepted* push holds the turn open for its answer. One whose
        delivery is uncertain is not an error: its message stays reserved, and
        unread, until the attempt settles. Returns whether a live turn took the
        result; False means the turn already ended, so an accepted push will
        not be answered by it (and take_unanswered_pushes does not list it).
        """
        turn = self._turn
        if turn is None or user_id not in turn.pending_pushes:
            return False
        turn.pending_pushes.remove(user_id)
        if not turn.pending_pushes:
            turn.pushes_done.set()
        if not turn.active:
            return False
        if accepted:
            turn.accepted_pushes.add(user_id)
        return True

    def take_unanswered_pushes(self) -> list[str]:
        """The user IDs of accepted pushes the last turn settled without answering, once."""
        unanswered, self._unanswered_pushes = self._unanswered_pushes, []
        return unanswered

    async def run_prompt(self, prompt: HarnessPrompt, emit: EventSink, *,
                         user_id: str | None = None, started_epoch_ms: int | None = None) -> TurnOutcome:
        if not self.session_id:
            raise RuntimeError("create or resume an OpenCode session before prompting")
        if self._turn is not None:
            raise RuntimeError("an OpenCode prompt is already running")
        if self._aborted:
            # OpenCode 1.18 (anomalyco/opencode#30144): an abort that lands before
            # the model streams its first part leaves the server instance aborted,
            # so every later prompt, in any session, ends at once with
            # MessageAbortedError. Disposing the instance clears it; the session
            # is stored and survives. Done before this turn subscribes, because a
            # dispose silences open event streams.
            await self.client.dispose_instance()
            self._aborted = False
        turn = _TurnState(self.session_id)
        self._turn = turn
        self._unanswered_pushes = []
        caps = [cap for cap in (prompt.max_duration_seconds, self.max_duration_seconds) if cap]
        duration = min(caps) if caps else None
        stream = self.client.events(inactivity_timeout=min(duration or self.inactivity_timeout_seconds,
                                                           self.inactivity_timeout_seconds))
        user_id = user_id or OpenCodeIdentifier.ascending("message")
        # Taken before posting: after compaction, the turn's assistants are the
        # ones OpenCode created strictly after this instant.
        translator = OpenCodeEventTranslator(self.session_id, user_id, prompt.message_id,
                                             prompt_started_epoch_ms=started_epoch_ms or int(time.time() * 1000))
        loop_detector = _ToolLoopDetector()
        turn.translator = translator
        translator.register_input(user_id, prompt.text)
        model = prompt.model or self.model
        provider, model_id = model.split("/", 1) if "/" in model else (self.provider, model)
        body = {"messageID": user_id, "parts": [{"type": "text", "text": prompt.text}],
                "model": {"providerID": provider, "modelID": model_id}}
        try:
            async with asyncio.timeout(duration):
                # Opening the SSE subscription before posting avoids missing short turns.
                await anext(stream)
                async with self._submit_lock:
                    if turn.abort_requested:
                        return TurnOutcome(success=False, cancelled=True)
                    turn.may_have_submitted = True
                    await self.client.post_prompt(turn.session_id, body)
                loop = asyncio.get_running_loop()
                # Set by an idle that left an accepted push unanswered: OpenCode
                # must take it up by then, or it dropped it.
                grace_deadline: float | None = None
                while True:
                    try:
                        if grace_deadline is None:
                            event = await anext(stream)
                        else:
                            async with asyncio.timeout_at(grace_deadline):
                                event = await anext(stream)
                    except StopAsyncIteration:
                        break
                    except TimeoutError:
                        # The grace ran out, or the stream went quiet during it.
                        if grace_deadline is None:
                            raise
                        # The original prompt was answered; the unanswered pushes are
                        # reported when the turn ends (see finally). An error seen
                        # during the grace still fails the turn, as at an idle: a
                        # context overflow whose compaction never came is one.
                        for source_id, activity in translator.unrecovered_overflow():
                            await forward_activity(activity, emit, message_id=prompt.message_id,
                                                   source_event_id=source_id)
                        if translator.error:
                            return TurnOutcome(success=False, error=translator.error)
                        # A push submitted during the grace resolves first (bounded by the
                        # turn's own timeout, as at an idle), so an accepted one is reported
                        # unanswered rather than refused as late.
                        await turn.pushes_done.wait()
                        return TurnOutcome(success=True)
                    if _session_activity(event, turn.submitted_pushes):
                        grace_deadline = None
                        self.last_activity_at = time.monotonic()
                    if event.get("type") == "permission.asked":
                        await self._reject_permission(event)
                    activities, done = translator.feed(event, cancelled=turn.abort_requested)
                    loop_reason = None
                    for source_id, activity in activities:
                        await forward_activity(activity, emit, message_id=prompt.message_id, source_event_id=source_id)
                        if loop_reason is None:
                            loop_reason = loop_detector.observe(activity)
                    if loop_reason is not None and not turn.abort_requested:
                        if turn.may_have_submitted:
                            await self._abort_after_failure(turn)
                        return TurnOutcome(success=False, error=loop_reason)
                    if done:
                        if turn.abort_requested:
                            await turn.abort_done.wait()
                            if turn.abort_error:
                                raise RuntimeError("OpenCode abort was not acknowledged") from turn.abort_error
                            return TurnOutcome(success=False, cancelled=True)
                        # An idle from the original step can arrive while the
                        # urgent POST is pending or before its queued answer.
                        await turn.pushes_done.wait()
                        if translator.error:
                            return TurnOutcome(success=False, error=translator.error)
                        accepted = [user for user in turn.submitted_pushes if user in turn.accepted_pushes]
                        # The pinned OpenCode run loop feeds all un-compacted
                        # user messages to one model request, while parenting
                        # its assistant to the newest user. An answer to the
                        # last accepted push therefore covers earlier pushes.
                        if not translator.covers_pushes(accepted):
                            # Its answer may still come; if OpenCode dropped
                            # it, the grace settles the turn and reports it.
                            grace_deadline = loop.time() + self.push_grace_seconds
                            continue
                        return TurnOutcome(success=True)
            if turn.may_have_submitted:
                await self._abort_after_failure(turn)
            return TurnOutcome(success=False, error="OpenCode event stream ended before session idle")
        except TimeoutError:
            if turn.may_have_submitted:
                await self._abort_after_failure(turn)
            return TurnOutcome(success=False, error="OpenCode prompt timed out")
        except BaseException:
            if turn.may_have_submitted:
                await self._abort_after_failure(turn)
            raise
        finally:
            turn.active = False
            # Every way the turn ends reports the accepted pushes it never answered. A push
            # still in flight now is refused by finish_push and reported by its caller.
            accepted = [user for user in turn.submitted_pushes if user in turn.accepted_pushes]
            self._unanswered_pushes = translator.unanswered_pushes(accepted)
            await stream.aclose()
            await turn.stops_done.wait()
            if self._turn is turn:
                self._turn = None

    async def _reject_permission(self, event: dict[str, Any]) -> None:
        """Refuse a permission request: no one is there to answer it.

        The worker's configuration never asks (headless_permission); this is a
        backstop so a new `ask` rule cannot hold the turn until its timeout.
        The server is this worker's alone, so child sessions' requests count.
        """
        props = event.get("properties")
        request_id = props.get("id") if isinstance(props, dict) else None
        if not isinstance(request_id, str) or not request_id:
            return
        try:
            await self.client.reject_permission(request_id, REJECT_MESSAGE)
        except httpx.HTTPError:
            pass  # Already answered; otherwise the turn's timeout still ends it.

    async def _abort_after_failure(self, turn: _TurnState) -> None:
        """Bound cleanup after a possibly submitted prompt."""
        async with asyncio.timeout(10):
            async with self._submit_lock:
                if not turn.abort_done.is_set() or turn.abort_error is not None:
                    await self._abort_locked(turn)

    async def _abort_locked(self, turn: _TurnState) -> None:
        """Call while holding the submission lock; result belongs only to this turn."""
        self._aborted = True
        try:
            await self.client.abort(turn.session_id)
        except BaseException as exc:
            turn.abort_error = exc
            raise
        else:
            turn.abort_error = None
        finally:
            turn.abort_done.set()
