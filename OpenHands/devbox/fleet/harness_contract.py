"""Small local boundary between a coding harness and the fleet controller.

Adapted from the Open Inspect harness seam:
https://github.com/ColeMurray/background-agents/blob/1fdbd907c03fa6e9531f1896b8eb242ddef5fe25/packages/sandbox-runtime/src/sandbox_runtime/harness/base.py

The harness emits activity; the controller owns the one terminal event. This
keeps a restarted worker from reporting two completed turns to Messenger.
See OPEN_INSPECT_LICENSE.txt for the upstream MIT notice.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
import hashlib
import json
from typing import Any, Protocol


BridgeEvent = dict[str, Any]
EventSink = Callable[[BridgeEvent], Awaitable[None]]


@dataclass(frozen=True)
class HarnessPrompt:
    message_id: str
    text: str
    model: str | None = None
    max_duration_seconds: float | None = None

    def __post_init__(self) -> None:
        if not self.message_id:
            raise ValueError("a prompt needs a message ID")
        if self.max_duration_seconds is not None and self.max_duration_seconds <= 0:
            raise ValueError("prompt duration must be positive")


@dataclass(frozen=True)
class TurnOutcome:
    success: bool
    error: str | None = None
    cancelled: bool = False

    def __post_init__(self) -> None:
        if self.success and (self.error or self.cancelled):
            raise ValueError("a successful turn cannot have an error or be cancelled")
        if not self.success and not (self.error or self.cancelled):
            raise ValueError("a failed turn needs an error or cancellation")


class AgentHarness(Protocol):
    session_id: str | None

    async def resume_session(self, persisted_id: str) -> bool: ...

    async def create_session(self) -> None: ...

    async def run_prompt(self, prompt: HarnessPrompt, emit: EventSink) -> TurnOutcome: ...

    async def stop_execution(self, timeout_seconds: float) -> bool: ...


class TurnSettlement:
    """Produce at most one terminal event for a prompt, even after retries."""

    def __init__(self, message_id: str) -> None:
        if not message_id:
            raise ValueError("a turn needs a message ID")
        self.message_id = message_id
        self._settled = False

    def terminal_event(self, outcome: TurnOutcome) -> BridgeEvent | None:
        if self._settled:
            return None
        self._settled = True
        return {
            "id": stable_event_id(self.message_id, "terminal", kind="terminal"),
            "type": "execution_complete",
            "messageId": self.message_id,
            "success": outcome.success,
            "cancelled": outcome.cancelled,
            "error": outcome.error,
        }


def stable_event_id(message_id: str, source_event_id: str, *, kind: str = "activity") -> str:
    """Give a replayed source event the same local cache identity."""
    if not message_id or not source_event_id:
        raise ValueError("event identity needs message and source IDs")
    source = json.dumps([kind, message_id, source_event_id], separators=(",", ":"))
    return "harness-" + hashlib.sha256(source.encode()).hexdigest()


async def forward_activity(
    event: Mapping[str, Any], emit: EventSink, *, message_id: str, source_event_id: str
) -> None:
    """Keep terminal selection with the controller, never with a harness."""
    if event.get("type") == "execution_complete":
        raise ValueError("harnesses cannot emit execution_complete")
    forwarded = dict(event)
    forwarded["id"] = stable_event_id(message_id, source_event_id)
    forwarded["messageId"] = message_id
    await emit(forwarded)
