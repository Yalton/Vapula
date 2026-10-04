"""Which OpenCode messages belong to one prompt: compaction chains and Task children.

Adapted from background-agents at commit 1fdbd907c03fa6e9531f1896b8eb242ddef5fe25:
packages/sandbox-runtime/src/sandbox_runtime/message_attribution.py (MessageAttribution)
and packages/sandbox-runtime/src/sandbox_runtime/child_activity.py
(ChildActivityCorrelator), https://github.com/ColeMurray/background-agents.
MIT License, Copyright (c) 2024 Open-Inspect Contributors; the full notice is
in OPEN_INSPECT_LICENSE.txt next to this file.

Local changes: user messages are adopted only when created after the prompt
started (a resumed session can re-announce an earlier turn's user message),
and the time fallback is off when the prompt start is unknown.

The behaviour the fixtures in fixtures/opencode/ show (OpenCode 1.18.29):
compaction writes a user message holding a `compaction` part, a summary
assistant message (`summary: true`) parented to it, then a synthetic
"Continue..." user message that the rest of the turn's assistants answer.
A Task tool part names its child session in `state.metadata.sessionId`
once it is running; the child session is announced by `session.created`
with the parent session as `parentID`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Final

MAX_PENDING_CHILD_ACTIVITY: Final = 2000


def created_epoch_ms(info: object) -> int | None:
    """A message's `time.created`, or None when it is missing or not a number."""
    times = info.get("time") if isinstance(info, dict) else None
    created = times.get("created") if isinstance(times, dict) else None
    if isinstance(created, bool) or not isinstance(created, (int, float)):
        return None
    return int(created)


class AssistantMessageDisposition(Enum):
    REJECT = "reject"
    ERROR_ONLY = "error_only"
    OUTPUT = "output"


@dataclass
class MessageAttribution:
    """Message eligibility for one prompt and its compaction chain."""

    prompt_user_message_id: str
    # OpenCode stamps `time.created` from the host clock the harness also reads,
    # so this is the boundary the compaction fallback orders against.
    prompt_started_epoch_ms: int | None = None
    _user_message_ids: set[str] = field(default_factory=set, init=False)
    _allowed_assistant_message_ids: set[str] = field(default_factory=set, init=False)
    _correlated_summary_ids: set[str] = field(default_factory=set, init=False)
    _compaction_occurred: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        self._user_message_ids.add(self.prompt_user_message_id)

    def add_user_message(self, message_id: str, created_epoch_ms: int | None) -> bool:
        """Adopt a user message this prompt produced (compaction, synthetic continue, steering)."""
        if message_id in self._user_message_ids:
            return False
        if not self._after_prompt_start(created_epoch_ms):
            return False
        self._user_message_ids.add(message_id)
        return True

    def parent_matches(self, parent_id: object) -> bool:
        return isinstance(parent_id, str) and parent_id in self._user_message_ids

    def allow_assistant(self, message_id: str) -> None:
        self._allowed_assistant_message_ids.add(message_id)

    def is_assistant_allowed(self, message_id: object) -> bool:
        return isinstance(message_id, str) and message_id in self._allowed_assistant_message_ids

    @property
    def is_compacted(self) -> bool:
        return self._compaction_occurred

    def mark_compacted(self) -> None:
        self._compaction_occurred = True

    def assistant_disposition(self, message_id: str, parent_id: object, *, is_summary: bool,
                              created_epoch_ms: int | None) -> AssistantMessageDisposition:
        parent_matches = self.parent_matches(parent_id)
        if is_summary and parent_matches:
            self._correlated_summary_ids.add(message_id)
        if message_id in self._correlated_summary_ids:
            # A summary is OpenCode's bookkeeping, not the agent's answer; only
            # its failure matters to the turn.
            return AssistantMessageDisposition.ERROR_ONLY
        if is_summary:
            return AssistantMessageDisposition.REJECT
        if (parent_matches or self.is_assistant_allowed(message_id)
                or (self._compaction_occurred and self._after_prompt_start(created_epoch_ms))):
            self.allow_assistant(message_id)
            return AssistantMessageDisposition.OUTPUT
        return AssistantMessageDisposition.REJECT

    def _after_prompt_start(self, created_epoch_ms: int | None) -> bool:
        """Order by creation time, never by message ID.

        OpenCode IDs encode a 48-bit truncation of their creation time, so they
        stop sorting monotonically every ~795 days. Strictly greater, because the
        boundary is truncated to whole milliseconds and is taken before the
        prompt is posted; a message without a timestamp is not claimed.
        """
        if self.prompt_started_epoch_ms is None or created_epoch_ms is None:
            return False
        return created_epoch_ms > self.prompt_started_epoch_ms


@dataclass(frozen=True)
class PendingChildMessage:
    child_session_id: str
    message_id: str
    can_correlate: bool


@dataclass(frozen=True)
class PendingChildError:
    child_session_id: str
    error: str
    can_correlate: bool


PendingChildActivity = PendingChildMessage | PendingChildError


class MessageDisposition(Enum):
    AUTHORIZED = "authorized"
    QUEUED = "queued"
    DROPPED = "dropped"


@dataclass
class ChildActivityCorrelator:
    """Task/child-session ownership and bounded pending activity for one prompt."""

    tracked_session_ids: set[str] = field(default_factory=set)
    _session_task_call_ids: dict[str, str] = field(default_factory=dict)
    _task_call_session_ids: dict[str, str] = field(default_factory=dict)
    _message_task_call_ids: dict[str, str] = field(default_factory=dict)
    _closed_session_task_call_ids: dict[str, str] = field(default_factory=dict)
    _pending: list[PendingChildActivity] = field(default_factory=list)

    def track(self, child_session_id: str) -> bool:
        is_new = child_session_id not in self.tracked_session_ids
        self.tracked_session_ids.add(child_session_id)
        return is_new

    def is_tracked(self, child_session_id: object) -> bool:
        return isinstance(child_session_id, str) and child_session_id in self.tracked_session_ids

    def associate(self, child_session_id: str, task_call_id: str) -> bool:
        is_new = self.track(child_session_id)
        self._session_task_call_ids[child_session_id] = task_call_id
        self._task_call_session_ids[task_call_id] = child_session_id
        self._closed_session_task_call_ids.pop(child_session_id, None)
        return is_new

    def active_task(self, child_session_id: str) -> str | None:
        return self._session_task_call_ids.get(child_session_id)

    def task_for_activity(self, child_session_id: str) -> str | None:
        return self.active_task(child_session_id) or self._closed_session_task_call_ids.get(child_session_id)

    def child_for_task(self, task_call_id: str) -> str | None:
        return self._task_call_session_ids.get(task_call_id)

    def task_for_message(self, message_id: str) -> str | None:
        return self._message_task_call_ids.get(message_id)

    def authorize_or_queue_message(self, child_session_id: str, message_id: str) -> MessageDisposition:
        if message_id in self._message_task_call_ids:
            return MessageDisposition.AUTHORIZED
        task_call_id = self.task_for_activity(child_session_id)
        if task_call_id:
            self._message_task_call_ids[message_id] = task_call_id
            return MessageDisposition.AUTHORIZED
        if any(isinstance(activity, PendingChildMessage) and activity.message_id == message_id
               for activity in self._pending):
            return MessageDisposition.QUEUED
        if len(self._pending) >= MAX_PENDING_CHILD_ACTIVITY:
            return MessageDisposition.DROPPED
        self._pending.append(PendingChildMessage(
            child_session_id, message_id, child_session_id not in self._closed_session_task_call_ids))
        return MessageDisposition.QUEUED

    def queue_error(self, child_session_id: str, error: str) -> bool:
        if len(self._pending) >= MAX_PENDING_CHILD_ACTIVITY:
            return False
        self._pending.append(PendingChildError(
            child_session_id, error, child_session_id not in self._closed_session_task_call_ids))
        return True

    def release(self, child_session_id: str) -> list[PendingChildActivity]:
        released: list[PendingChildActivity] = []
        remaining: list[PendingChildActivity] = []
        for activity in self._pending:
            if activity.child_session_id != child_session_id or not activity.can_correlate:
                remaining.append(activity)
                continue
            if isinstance(activity, PendingChildMessage):
                task_call_id = self.active_task(child_session_id)
                if task_call_id:
                    self._message_task_call_ids[activity.message_id] = task_call_id
            released.append(activity)
        self._pending = remaining
        return released

    def flush(self) -> list[PendingChildActivity]:
        pending, self._pending = self._pending, []
        return pending

    def task_for_pending(self, activity: PendingChildActivity) -> str | None:
        return self.active_task(activity.child_session_id) if activity.can_correlate else None

    def close(self, task_call_id: str) -> None:
        child_session_id = self.child_for_task(task_call_id)
        if child_session_id and self.active_task(child_session_id) == task_call_id:
            del self._session_task_call_ids[child_session_id]
            self._closed_session_task_call_ids[child_session_id] = task_call_id
