"""The controller must own exactly one terminal result per harness turn."""

import asyncio
import unittest

from fleet.harness_contract import (
    HarnessPrompt, TurnOutcome, TurnSettlement, forward_activity, stable_event_id,
)


class HarnessContractTests(unittest.TestCase):
    def test_activity_then_single_terminal_result(self):
        events = []

        async def emit(event):
            events.append(event)

        asyncio.run(forward_activity(
            {"type": "tool_call", "callId": "a"}, emit,
            message_id="message-1", source_event_id="part-1",
        ))
        settlement = TurnSettlement("message-1")
        terminal = settlement.terminal_event(TurnOutcome(success=True))
        self.assertIsNone(settlement.terminal_event(TurnOutcome(success=True)))
        events.append(terminal)
        self.assertEqual([event["type"] for event in events], ["tool_call", "execution_complete"])
        self.assertEqual(events[-1]["messageId"], "message-1")
        self.assertNotEqual(events[0]["id"], events[-1]["id"])

    def test_harness_cannot_choose_terminal_result(self):
        events = []

        async def emit(event):
            events.append(event)

        with self.assertRaisesRegex(ValueError, "harnesses cannot emit"):
            asyncio.run(forward_activity(
                {"type": "execution_complete"}, emit,
                message_id="m", source_event_id="x",
            ))
        self.assertEqual(events, [])

    def test_replayed_source_event_keeps_cache_identity(self):
        self.assertEqual(stable_event_id("m", "e"), stable_event_id("m", "e"))
        self.assertNotEqual(stable_event_id("m", "e"), stable_event_id("m", "e2"))
        self.assertNotEqual(stable_event_id("m", "e"), stable_event_id("m2", "e"))

    def test_invalid_outcomes_and_prompt_budget_are_rejected(self):
        with self.assertRaises(ValueError):
            TurnOutcome(success=True, cancelled=True)
        with self.assertRaises(ValueError):
            TurnOutcome(success=False)
        with self.assertRaises(ValueError):
            HarnessPrompt("m", "task", max_duration_seconds=0)


if __name__ == "__main__":
    unittest.main()
