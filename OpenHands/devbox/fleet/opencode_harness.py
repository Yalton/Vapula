"""Translate a local OpenCode session into the fleet harness contract.

Adapted from background-agents' opencode_stream.py at commit
1fdbd907c03fa6e9531f1896b8eb242ddef5fe25. See OPEN_INSPECT_LICENSE.txt.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import json
from typing import Any

from fleet.harness_contract import EventSink, HarnessPrompt, TurnOutcome, forward_activity
from fleet.opencode_client import OpenCodeClient
from fleet.opencode_event_size import truncate_tool_call
from fleet.opencode_identifier import OpenCodeIdentifier


def part_activity(part: dict[str, Any], message_id: str) -> tuple[str, dict[str, Any]] | None:
    """One OpenCode message part as an activity and its content-addressed source ID.

    A part is re-sent as it grows, so the source ID covers its content: each
    new version is a new activity, and Messenger shows the latest per part.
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
        activity = truncate_tool_call(activity)
    elif kind == "step-start":
        activity = {"type": "step_start", "messageId": message_id, "stepId": part_id}
    elif kind == "step-finish":
        activity = {"type": "step_finish", "messageId": message_id, "stepId": part_id,
                    "tokens": part.get("tokens", {}), "cost": part.get("cost", 0)}
    else:
        return None
    encoded = json.dumps(activity, sort_keys=True, default=str)
    return part_id + ":" + hashlib.sha256(encoded.encode()).hexdigest(), activity


class OpenCodeEventTranslator:
    """Attribute parent-session events to one prompt and deduplicate SSE replays."""

    def __init__(self, session_id: str, prompt_user_id: str, message_id: str) -> None:
        self.session_id = session_id
        self.prompt_user_id = prompt_user_id
        self.message_id = message_id
        self.assistants: set[str] = set()
        self.pending: dict[str, list[dict[str, Any]]] = {}
        self.seen: set[str] = set()
        self.error: str | None = None

    def feed(self, event: dict[str, Any], *, cancelled: bool = False) -> tuple[list[tuple[str, dict[str, Any]]], bool]:
        kind = event.get("type")
        props = event.get("properties")
        if not isinstance(props, dict):
            return [], False
        part = props.get("part")
        if kind == "message.part.updated" and not isinstance(part, dict):
            return [], False
        event_session = props.get("sessionID") or (part if isinstance(part, dict) else {}).get("sessionID")
        if event_session != self.session_id:
            return [], False
        if kind == "message.updated":
            info = props.get("info")
            if not isinstance(info, dict):
                return [], False
            assistant_id = info.get("id")
            if info.get("role") == "assistant" and info.get("parentID") == self.prompt_user_id and isinstance(assistant_id, str):
                self.assistants.add(assistant_id)
                pending = self.pending.pop(assistant_id, [])
                output: list[tuple[str, dict[str, Any]]] = []
                for saved in pending:
                    output.extend(self._part(saved))
                if info.get("error"):
                    self.error = str(info["error"])
                    output.extend(self._unique("error:" + assistant_id, {"type": "error", "error": self.error}))
                return output, False
            return [], False
        if kind == "message.part.updated":
            assistant_id = part.get("messageID")
            if not isinstance(assistant_id, str):
                return [], False
            if assistant_id not in self.assistants:
                buffered = self.pending.setdefault(assistant_id, [])
                if len(buffered) < 2000:
                    buffered.append(part)
                return [], False
            return self._part(part), False
        if kind == "session.compacted":
            return self._unique("compacted:" + self.session_id, {"type": "compaction", "messageId": self.message_id}), False
        if kind == "session.error":
            error = props.get("error")
            self.error = str(error) if error else "OpenCode session error"
            return self._unique("session-error:" + self.error, {"type": "error", "error": self.error}), True
        if kind == "session.idle" or (kind == "session.status" and isinstance(props.get("status"), dict) and props["status"].get("type") == "idle"):
            return [], cancelled or bool(self.assistants)
        return [], False

    def _part(self, part: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        translated = part_activity(part, self.message_id)
        return self._unique(*translated) if translated else []

    def _unique(self, source_id: str, activity: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        if source_id in self.seen:
            return []
        self.seen.add(source_id)
        return [(source_id, activity)]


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

    def __post_init__(self) -> None:
        self.stops_done.set()


class OpenCodeHarness:
    def __init__(self, client: OpenCodeClient, *, provider: str, model: str,
                 max_duration_seconds: float = 3600, inactivity_timeout_seconds: float = 60) -> None:
        if max_duration_seconds <= 0 or inactivity_timeout_seconds <= 0:
            raise ValueError("OpenCode prompt budgets must be positive")
        self.client = client
        self.provider = provider
        self.model = model
        self.max_duration_seconds = max_duration_seconds
        self.inactivity_timeout_seconds = inactivity_timeout_seconds
        self.session_id: str | None = None
        self._submit_lock = asyncio.Lock()
        self._turn: _TurnState | None = None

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

    async def run_prompt(self, prompt: HarnessPrompt, emit: EventSink) -> TurnOutcome:
        if not self.session_id:
            raise RuntimeError("create or resume an OpenCode session before prompting")
        if self._turn is not None:
            raise RuntimeError("an OpenCode prompt is already running")
        turn = _TurnState(self.session_id)
        self._turn = turn
        duration = min(prompt.max_duration_seconds or self.max_duration_seconds, self.max_duration_seconds)
        stream = self.client.events(inactivity_timeout=min(duration, self.inactivity_timeout_seconds))
        user_id = OpenCodeIdentifier.ascending("message")
        translator = OpenCodeEventTranslator(self.session_id, user_id, prompt.message_id)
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
                async for event in stream:
                    activities, done = translator.feed(event, cancelled=turn.abort_requested)
                    for source_id, activity in activities:
                        await forward_activity(activity, emit, message_id=prompt.message_id, source_event_id=source_id)
                    if done:
                        if turn.abort_requested:
                            await turn.abort_done.wait()
                            if turn.abort_error:
                                raise RuntimeError("OpenCode abort was not acknowledged") from turn.abort_error
                            return TurnOutcome(success=False, cancelled=True)
                        if translator.error:
                            return TurnOutcome(success=False, error=translator.error)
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
            await stream.aclose()
            turn.active = False
            await turn.stops_done.wait()
            if self._turn is turn:
                self._turn = None

    async def _abort_after_failure(self, turn: _TurnState) -> None:
        """Bound cleanup after a possibly submitted prompt."""
        async with asyncio.timeout(10):
            async with self._submit_lock:
                if not turn.abort_done.is_set() or turn.abort_error is not None:
                    await self._abort_locked(turn)

    async def _abort_locked(self, turn: _TurnState) -> None:
        """Call while holding the submission lock; result belongs only to this turn."""
        try:
            await self.client.abort(turn.session_id)
        except BaseException as exc:
            turn.abort_error = exc
            raise
        else:
            turn.abort_error = None
        finally:
            turn.abort_done.set()
