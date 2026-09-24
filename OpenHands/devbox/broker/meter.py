"""Count vendor-reported tokens from a proxied response.

Anthropic streams usage in ``message_start`` and ``message_delta`` events;
OpenAI's Responses API reports it once in ``response.completed``. A response
that ends before its usage arrives is charged the input seen plus the request's
output limit, so cutting a stream short can never dodge the budget.
"""

from __future__ import annotations

import json

CODEX_OUTPUT_ESTIMATE = 32_000


def _int(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


class Meter:
    def __init__(self, provider: str, streaming: bool, request_max_tokens: int | None):
        self.provider, self.streaming = provider, streaming
        self.request_max_tokens = request_max_tokens
        self.input_tokens = self.output_tokens = 0
        self.complete = False
        self._buffer = b""

    @staticmethod
    def max_tokens_from(provider: str, body: dict) -> int | None:
        value = body.get("max_tokens" if provider == "claude" else "max_output_tokens")
        return value if _int(value) else None

    def feed(self, chunk: bytes) -> None:
        self._buffer += chunk
        if not self.streaming:
            return
        while b"\n" in self._buffer:
            line, self._buffer = self._buffer.split(b"\n", 1)
            if line.startswith(b"data:"):
                self._event(line[5:].strip())

    def _event(self, raw: bytes) -> None:
        try:
            event = json.loads(raw)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        if self.provider == "claude":
            if kind == "message_start":
                self._claude_usage((event.get("message") or {}).get("usage") or {})
            elif kind == "message_delta":
                self._claude_usage(event.get("usage") or {})
            elif kind == "message_stop":
                self.complete = True
        elif kind == "response.completed":
            self._openai_usage((event.get("response") or {}).get("usage") or {})

    def _claude_usage(self, usage: dict) -> None:
        if "input_tokens" in usage:
            self.input_tokens = (_int(usage.get("input_tokens")) +
                                 _int(usage.get("cache_creation_input_tokens")) +
                                 _int(usage.get("cache_read_input_tokens")))
        if "output_tokens" in usage:
            self.output_tokens = _int(usage.get("output_tokens"))

    def _openai_usage(self, usage: dict) -> None:
        self.input_tokens = _int(usage.get("input_tokens"))
        self.output_tokens = _int(usage.get("output_tokens"))
        self.complete = True

    def finish(self) -> tuple[int, int]:
        if not self.streaming:
            try:
                usage = (json.loads(self._buffer) or {}).get("usage") or {}
            except (ValueError, AttributeError):
                usage = None
            if isinstance(usage, dict) and usage:
                if self.provider == "claude":
                    self._claude_usage(usage)
                else:
                    self._openai_usage(usage)
                self.complete = True
        if self.complete:
            return self.input_tokens, self.output_tokens
        estimate = self.request_max_tokens or (CODEX_OUTPUT_ESTIMATE if self.provider == "codex" else 0)
        return self.input_tokens, max(self.output_tokens, estimate)
