"""Token metering tests for the fleet credential broker."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from broker.meter import CODEX_OUTPUT_ESTIMATE, Meter


def sse(*events):
    return "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events).encode()


CLAUDE_STREAM = sse(
    ("message_start", {"type": "message_start", "message": {"usage": {
        "input_tokens": 10, "cache_creation_input_tokens": 5, "cache_read_input_tokens": 100,
        "output_tokens": 1}}}),
    ("content_block_delta", {"type": "content_block_delta", "delta": {"text": "hi"}}),
    ("message_delta", {"type": "message_delta", "usage": {"output_tokens": 42}}),
    ("message_stop", {"type": "message_stop"}),
)


class MeterTests(unittest.TestCase):
    def test_claude_stream_counts_cache_as_input_and_final_output(self):
        meter = Meter("claude", streaming=True, request_max_tokens=4096)
        for index in range(0, len(CLAUDE_STREAM), 7):  # split across arbitrary chunk borders
            meter.feed(CLAUDE_STREAM[index:index + 7])
        self.assertEqual(meter.finish(), (115, 42))

    def test_claude_json_response(self):
        meter = Meter("claude", streaming=False, request_max_tokens=100)
        meter.feed(json.dumps({"usage": {"input_tokens": 7, "output_tokens": 3}}).encode())
        self.assertEqual(meter.finish(), (7, 3))

    def test_truncated_claude_stream_is_charged_max_tokens(self):
        meter = Meter("claude", streaming=True, request_max_tokens=4096)
        meter.feed(CLAUDE_STREAM.split(b"event: message_delta")[0])
        self.assertEqual(meter.finish(), (115, 4096))

    def test_codex_stream_reads_response_completed(self):
        body = sse(("response.created", {"type": "response.created"}),
                   ("response.completed", {"type": "response.completed",
                                           "response": {"usage": {"input_tokens": 20, "output_tokens": 9}}}))
        meter = Meter("codex", streaming=True, request_max_tokens=None)
        meter.feed(body)
        self.assertEqual(meter.finish(), (20, 9))

    def test_truncated_codex_stream_uses_the_fixed_estimate(self):
        meter = Meter("codex", streaming=True, request_max_tokens=None)
        meter.feed(sse(("response.created", {"type": "response.created"})))
        self.assertEqual(meter.finish(), (0, CODEX_OUTPUT_ESTIMATE))

    def test_unparseable_json_body_is_charged_as_truncated(self):
        meter = Meter("claude", streaming=False, request_max_tokens=50)
        meter.feed(b"not json")
        self.assertEqual(meter.finish(), (0, 50))

    def test_codex_incomplete_and_failed_responses_are_charged_their_usage(self):
        for kind in ("response.incomplete", "response.failed"):
            with self.subTest(kind=kind):
                meter = Meter("codex", streaming=True, request_max_tokens=None, request_body_bytes=4000)
                meter.feed(sse((kind, {"type": kind, "response": {
                    "usage": {"input_tokens": 1234, "output_tokens": 56}}})))
                self.assertEqual(meter.finish(), (1234, 56))

    def test_truncated_stream_without_usage_charges_the_input_floor(self):
        codex = Meter("codex", streaming=True, request_max_tokens=None, request_body_bytes=4001)
        codex.feed(sse(("response.created", {"type": "response.created"})))
        self.assertEqual(codex.finish(), (1001, CODEX_OUTPUT_ESTIMATE))
        claude = Meter("claude", streaming=True, request_max_tokens=64, request_body_bytes=400)
        claude.feed(b"event: ping\n")
        self.assertEqual(claude.finish(), (100, 64))

    def test_reported_input_above_the_floor_wins(self):
        meter = Meter("claude", streaming=True, request_max_tokens=4096, request_body_bytes=40)
        meter.feed(CLAUDE_STREAM.split(b"event: message_delta")[0])
        self.assertEqual(meter.finish(), (115, 4096))

    def test_max_tokens_from_request_bodies(self):
        self.assertEqual(Meter.max_tokens_from("claude", {"max_tokens": 64}), 64)
        self.assertEqual(Meter.max_tokens_from("codex", {"max_output_tokens": 8}), 8)
        self.assertIsNone(Meter.max_tokens_from("codex", {}))
        self.assertIsNone(Meter.max_tokens_from("claude", {"max_tokens": "lots"}))


if __name__ == "__main__":
    unittest.main()
