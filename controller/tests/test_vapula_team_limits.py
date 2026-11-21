"""Team jobs that run for days: limits count open work and stalls, not a job's lifetime."""

import dataclasses
import json
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from vapula import engine, lead, team_messages
from fleet.opencode_harness import OpenCodeEventTranslator
from vapula.config import TEAM_LIMITS
from team_fixture import TeamCase, piece


class LongJobCase(TeamCase):
    def setUp(self):
        super().setUp()
        self.git.pull.return_value = {"state": "open", "merged": True}  # every published PR merges

    def lead_state(self):
        return json.loads((Path(self.live("lead")["workspace"]) / lead.STATE_FILE).read_text())

    def merge_all(self):
        """Build, review and merge every unfinished piece; the job must never need you on the way."""
        for _ in range(200):
            rows = self.store.pieces(self.job)
            if all(p["state"] == "merged" for p in rows):
                return
            for p in rows:
                if p["state"] == "building" and self.live("builder", p["id"]):
                    self.finish("builder", p["id"])
                elif p["state"] == "reviewing" and self.live("piece-review", p["id"]):
                    self.finish("piece-review", p["id"], {".fleet-review.json": {"verdict": "approve"}})
            self.tick()
            self.assertNotEqual(self.thread()["state"], "needs-you", self.thread()["reason"])
        self.fail(f"pieces never merged: {[(p['id'], p['state']) for p in self.store.pieces(self.job)]}")

    def wake_lead(self):
        """The merges woke the lead; start it if it is not running already."""
        if self.live("lead") is None:
            self.tick()
        self.assertIsNotNone(self.live("lead"))


class PieceLimitTests(LongJobCase):
    def test_a_job_adds_thirty_pieces_in_batches_without_parking(self):
        self.tick()
        for batch in range(5):
            ids = range(batch * 6 + 1, batch * 6 + 7)
            self.wake_lead()
            self.lead_says({"add_pieces": [piece(f"p{i}") for i in ids]})
            self.assertEqual(len(self.store.pieces(self.job)), batch * 6 + 6, self.thread()["reason"])
            self.merge_all()
        self.assertEqual(sum(p["state"] == "merged" for p in self.store.pieces(self.job)), 30)

    def test_pieces_left_counts_only_unfinished_pieces(self):
        self.tick()
        self.lead_says({"add_pieces": [piece(f"p{i}") for i in range(1, 9)]})
        self.merge_all()
        self.wake_lead()
        self.lead_says({"add_pieces": [piece("p9"), piece("p10", deps=["p9"])]})
        self.tick()  # p9 builds, p10 waits for it
        self.store.add_checkpoint(self.job, "owner-message")
        self.wake_lead()
        self.assertEqual(self.lead_state()["limits"]["pieces_left"], self.cfg.limit("pieces") - 2)

    def test_too_many_unfinished_pieces_are_still_refused(self):
        self.tick()
        self.lead_says({"add_pieces": [piece(f"p{i}") for i in range(1, self.cfg.limit("pieces") + 2)]})
        self.assertEqual(self.store.pieces(self.job), [])
        self.assertIn("unfinished pieces", self.thread()["reason"])


class LeadRunLimitTests(LongJobCase):
    def test_a_merge_resets_the_lead_run_count(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        self.store.set_state(self.job, self.thread()["state"], "", lead_runs=self.cfg.limit("lead_runs"))
        self.merge_all()  # the merge wakes the lead, which starts counting again from one
        self.wake_lead()
        self.assertEqual((self.thread()["state"], self.thread()["lead_runs"]), ("leading", 1))
        self.assertEqual(self.lead_state()["limits"]["lead_runs_left"], self.cfg.limit("lead_runs") - 1)

    def test_a_piece_done_already_is_not_progress(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        self.store.set_state(self.job, self.thread()["state"], "", lead_runs=5)
        attempt = self.live("builder", "p1")
        unchanged = MagicMock(changed=False, workspace=Path(attempt["workspace"]))
        self.gated[attempt["id"]] = engine.Gate(unchanged, None, engine.NO_CHANGE, True)
        self.finish("builder", "p1", {".fleet-bead.json": {"done_already": True, "why": "it is already there"}})
        self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "merged")
        self.assertGreaterEqual(self.thread()["lead_runs"], 5)  # no pull request merged: the count goes on

    def test_a_job_whose_lead_runs_without_a_merge_parks(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})  # p1 builds and never finishes
        for _ in range(self.cfg.limit("lead_runs") - 1):
            self.eng.post_message(self.job, "how is it going?")
            self.tick()
            self.lead_says({"say": "still building"})
            self.assertNotEqual(self.thread()["state"], "needs-you", self.thread()["reason"])
        self.eng.post_message(self.job, "and now?")
        self.tick()
        job = self.thread()
        self.assertEqual((job["state"], job["lead_runs"]), ("needs-you", self.cfg.limit("lead_runs")))
        self.assertIn("without a piece merging", job["reason"])


class AgentWakeTests(LongJobCase):
    def test_a_merge_gives_the_lead_its_urgent_wakes_back(self):
        # The store counts urgent messages to the lead since the last merge, so nothing resets.
        self.cfg._cfg = dataclasses.replace(self.cfg._cfg, team_limits=(("agent_wakes", 1),))
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2")]})
        sent = [team_messages.send(self.store, self.cfg, self.job, self.live("builder", pid)["id"], "lead",
                                   f"{pid} is blocked", urgent=True) for pid in ("p1", "p2")]
        self.assertEqual([(r["woke"], r["wakes_left"]) for r in sent], [(True, 0), (False, 0)])
        self.wake_lead()
        state = self.lead_state()
        self.assertEqual(state["limits"]["agent_wakes_left"], 0)
        self.assertEqual(state["checkpoint"], "agent-message:p1")  # the second woke nothing
        self.assertEqual([m["text"] for m in state["agent_messages"]], ["p1 is blocked", "p2 is blocked"])
        self.lead_says({"say": "unblock yourselves"})
        # Seconds are the stored resolution: date the messages before the merge that follows.
        earlier = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(timespec="seconds")
        with closing(self.store._connect()) as db, db:
            db.execute("UPDATE agent_messages SET created_at = ?", (earlier,))
        self.merge_all()
        self.wake_lead()
        self.assertEqual(self.lead_state()["limits"]["agent_wakes_left"], 1)
        self.assertEqual([(m["text"], m["earlier"]) for m in self.lead_state()["agent_messages"]],
                         [("p1 is blocked", True), ("p2 is blocked", True)])


EXHAUSTED = "API Error: 429 {\"error\": \"budget exhausted\"}"


class BudgetTests(LongJobCase):
    def limits(self, **values):
        self.cfg._cfg = dataclasses.replace(self.cfg._cfg, team_limits=tuple(values.items()))

    def budget(self):
        return self.launch.call_args.kwargs["settings"]["broker_budget"]

    def merged_one(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        self.merge_all()
        self.wake_lead()

    def exhaust(self, role, piece_id=""):
        attempt = self.live(role, piece_id)
        self.store.add_events(self.job, [{"id": f"err-{attempt['id']}", "type": "error", "error": EXHAUSTED,
                                          "messageId": attempt["conversation"]}], piece_id=piece_id, role=role)
        self.finish(role, piece_id, status="ERROR")
        self.tick()

    def test_frontier_workers_get_the_fleet_budget_by_default(self):
        self.tick()
        self.assertEqual(self.budget(), 3_000_000)  # the repository's broker_budget, uncapped

    def test_worker_budget_caps_frontier_workers(self):
        self.limits(worker_budget=300_000)
        self.tick()
        self.assertEqual(self.budget(), 300_000)

    def test_the_final_reviewer_has_its_own_budget(self):
        self.limits(worker_budget=300_000)
        self.merged_one()
        self.lead_says({"final_review": True})
        self.assertIsNotNone(self.live("final-review"))
        self.assertEqual(self.budget(), 3_000_000)  # no final-review cap by default: the repository's
        self.limits(final_review_budget=1_000_000)
        self.finish("final-review", files={".fleet-final-review.json": {"verdict": "gaps", "gaps": ["x"]}})
        self.tick()
        self.tick()
        self.lead_says({"final_review": True})
        self.assertEqual(self.budget(), 1_000_000)

    def test_a_builder_out_of_budget_says_so_in_the_piece_note(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1", builder="codex")]})
        self.exhaust("builder", "p1")
        self.assertIn("budget exhausted", self.launch.call_args.args[1])  # the retry is told why
        self.exhaust("builder", "p1")
        p = self.store.piece(self.job, "p1")
        self.assertEqual(p["state"], "stuck")
        self.assertIn("budget exhausted", p["note"])

    def test_a_final_reviewer_out_of_budget_says_so_in_its_checkpoint(self):
        self.merged_one()
        self.lead_says({"final_review": True})
        self.exhaust("final-review")
        self.assertTrue(any(c.startswith("final-review-failed: ") and "budget exhausted" in c
                            for c in self.store.checkpoints(self.job)))

    def test_an_opencode_worker_out_of_budget_says_so_too(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1", builder="codex")]})
        for n in range(2):
            attempt = self.live("builder", "p1")
            # OpenCode tags an error with its prompt's message id, or with none at all.
            event = {"id": f"harness-{n}", "type": "error", "error": "budget exhausted"}
            if n == 0:
                event["messageId"] = "msg_0123"
            self.store.add_events(self.job, [event], piece_id="p1", role="builder")
            self.finish("builder", "p1", status="ERROR")
            self.tick()
            if n == 0:
                self.assertIn("budget exhausted", self.launch.call_args.args[1])
        self.assertEqual(self.store.piece(self.job, "p1")["note"], "the builder ended ERROR: budget exhausted")

    def test_an_earlier_attempts_exhausted_budget_is_not_blamed_on_the_next(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1", builder="codex")]})
        self.exhaust("builder", "p1")
        self.finish("builder", "p1", status="ERROR")  # the retry fails for another reason
        self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["note"], "the builder ended ERROR")

    def test_an_error_without_an_exhausted_budget_is_reported_as_before(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1", builder="codex")]})
        for _ in range(2):
            self.finish("builder", "p1", status="ERROR")
            self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["note"], "the builder ended ERROR")


REFUSAL = 'you have sent your 8 messages this run\n{"error": "you have sent your 8 messages this run", "unread": 0}'


class TeamToolRefusalTests(LongJobCase):
    """vap-7szr: a lead looped on send_to_agent with varied texts, so no result repeated, and
    456 refused calls ran on until the lead timed out."""

    def opencode_calls(self, role, piece_id, count, *, refused=True, prefix="c"):
        for n in range(count):
            for status in ("running", "completed"):
                output = (REFUSAL if refused else '{"messages": [], "unread": 0}') if status == "completed" else ""
                self.store.add_events(self.job, [{
                    "id": f"{prefix}-{n}-{status}", "type": "tool_call", "tool": "team_send_to_agent",
                    "args": {"to": "p2", "text": f"word {n}"}, "callId": f"{prefix}-{n}", "status": status,
                    "output": output}], piece_id=piece_id, role=role)

    def test_an_opencode_lead_ends_after_twenty_refused_team_calls(self):
        self.tick()
        attempt = self.live("lead")
        self.store.update_attempt(attempt["id"], runtime="opencode-worker")
        self.opencode_calls("lead", "", 8, refused=False, prefix="ok")  # accepted sends do not count
        self.opencode_calls("lead", "", 19)
        self.tick()
        self.assertIsNone(self.store.attempt(attempt["id"])["finished_at"])
        self.opencode_calls("lead", "", 20)
        self.tick()
        self.assertEqual(self.store.attempt(attempt["id"])["status"], "ERROR")
        self.assertIn("repeated refused team messages", self.thread()["reason"])
        self.assertTrue(any(e["event"].get("error", "").startswith("repeated refused team messages: 20")
                            for e in self.store.events(self.job)))

    def test_a_claude_code_builder_ends_after_twenty_refused_team_calls(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2")]})
        attempt = self.live("builder", "p1")
        for n in range(20):
            tool = ("mcp__team__send_to_agent", "mcp__team__read_inbox", "mcp__team__list_team")[n % 3]
            self.store.add_events(self.job, [
                {"id": f"use-{n}", "type": "tool_call", "tool": tool, "args": {"to": "lead"},
                 "callId": f"toolu_{n}", "status": "running", "output": ""},
                {"id": f"result-{n}", "type": "tool_call", "tool": "", "args": {}, "callId": f"toolu_{n}",
                 "status": "error", "output": REFUSAL}], piece_id="p1", role="builder")
        # Other tools' errors are not team refusals.
        self.store.add_events(self.job, [{"id": "bash-error", "type": "tool_call", "tool": "Bash", "args": {},
                                          "callId": "toolu_bash", "status": "error", "output": "exit 1"}],
                              piece_id="p1", role="builder")
        self.assertEqual(self.store.refused_team_tool_calls(attempt), 20)
        p2 = self.live("builder", "p2")
        self.assertIsNotNone(p2)
        self.assertEqual(self.store.refused_team_tool_calls(p2), 0)
        self.assertEqual(self.store.refused_team_tool_calls(None), 0)
        self.tick()
        self.assertEqual(self.store.attempt(attempt["id"])["status"], "ERROR")
        retry = self.live("builder", "p1")  # the retry's prompt says why the first one ended
        self.assertNotEqual(retry["id"], attempt["id"])
        self.assertIn("the builder ended ERROR: repeated refused team messages", self.launch.call_args.args[1])
        self.assertEqual(self.store.refused_team_tool_calls(retry), 0)  # its own count starts again
        self.assertIsNotNone(self.live("builder", "p2"))

    def test_the_refusal_limit_is_configurable_and_parked_leads_stop_too(self):
        self.tick()
        attempt = self.live("lead")
        self.store.set_state(self.job, "needs-you", "waiting for owner")
        self.opencode_calls("lead", "", 3)
        with patch.dict(TEAM_LIMITS, team_tool_refusals=3), patch("fleet.launch.stop_and_revoke") as stop:
            self.eng.team.tick()
        stop.assert_called_once_with(attempt["container"])
        self.assertEqual(self.store.attempt(attempt["id"])["status"], "ERROR")
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("repeated refused team messages while parked", self.thread()["reason"])

    def test_a_claude_code_lead_ends_after_twenty_refused_team_calls(self):
        self.tick()
        attempt = self.live("lead")
        self.assertNotEqual(attempt["runtime"], "opencode-worker")
        for n in range(20):
            use = {"id": f"use-{n}", "type": "tool_call", "tool": "mcp__team__send_to_agent",
                   "args": {"to": "p1", "text": ("ping", "bye", "ok", "stop", "end", "now")[n % 6]},
                   "callId": f"toolu_{n}", "status": "running", "output": ""}
            result = {"id": f"result-{n}", "type": "tool_call", "tool": "", "args": {}, "callId": f"toolu_{n}",
                      "status": "error", "output": REFUSAL}
            # Fetched in separate polls, the result may be stored before its tool_use.
            for event in ((result, use) if n % 2 else (use, result)):
                self.store.add_events(self.job, [event], role="lead")
        self.tick()
        self.assertEqual(self.store.attempt(attempt["id"])["status"], "ERROR")
        self.assertIn("the lead ended ERROR: repeated refused team messages", self.thread()["reason"])

    def test_an_opencode_refusal_in_the_error_field_counts(self):
        # j-6ee53bf73819's 501 refused calls: status error, output empty, the text in state.error.
        self.tick()
        attempt = self.live("lead")
        translator = OpenCodeEventTranslator("ses_1", "msg_user", "local_1")
        translator.feed({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "msg_assistant", "role": "assistant", "parentID": "msg_user"}}})
        for n, state in enumerate(({"status": "running", "input": {"to": "p2", "text": "now"}},
                                   {"status": "error", "input": {"to": "p2", "text": "now"}, "error": REFUSAL,
                                    "time": {"start": 1, "end": 2}})):
            part = {"id": "prt_send", "type": "tool", "sessionID": "ses_1", "messageID": "msg_assistant",
                    "tool": "team_send_to_agent", "callID": "call_send", "state": state}
            (source, event), = translator.feed({"type": "message.part.updated", "properties": {
                "sessionID": "ses_1", "part": part}})[0]
            self.store.add_events(self.job, [{**event, "id": source}], role="lead")
        self.assertEqual(event["output"], "")
        self.assertEqual(self.store.refused_team_tool_calls(attempt), 1)

    def test_a_claude_code_lead_looping_on_successful_reads_ends(self):
        self.tick()
        attempt = self.live("lead")
        self.store.update_attempt(attempt["id"], runtime="claude-code")
        empty = '{"messages": [], "more": false, "timed_out": false, "unread": 0}'

        def calls(prefix, count, tool, args):
            for n in range(count):
                self.store.add_events(self.job, [
                    {"id": f"{prefix}-use-{n}", "type": "tool_call", "tool": tool, "args": args(n),
                     "callId": f"{prefix}-{n}", "status": "running", "output": ""},
                    {"id": f"{prefix}-result-{n}", "type": "tool_call", "tool": "", "args": {},
                     "callId": f"{prefix}-{n}", "status": "completed", "output": empty}], role="lead")

        # Different calls with the same output are not a loop: the result takes its tool_use's arguments.
        calls("grep", 8, "Grep", lambda n: {"pattern": f"p{n}"})
        self.assertFalse(self.store.repeated_tool_result(attempt))
        self.tick()
        self.assertIsNone(self.store.attempt(attempt["id"])["finished_at"])
        calls("inbox", 8, "mcp__team__read_inbox", lambda n: {})
        self.tick()
        self.assertEqual(self.store.attempt(attempt["id"])["status"], "ERROR")
        self.assertIn("repeated identical tool results", self.thread()["reason"])

    def test_only_the_endpoints_refusals_count(self):
        self.tick()
        attempt = self.live("lead")
        outputs = [
            "MCP error -32000: Connection closed",              # transport
            '{"error": "a valid team token is required"}',      # the endpoint's 401: no unread
            "",                                                 # an error with no output
            '{"messages": [], "more": false, "unread": 2}',     # an answer, not a refusal
        ]
        for n, output in enumerate(outputs):
            self.store.add_events(self.job, [{"id": f"t-{n}", "type": "tool_call", "tool": "team_read_inbox",
                                              "args": {}, "callId": f"t-{n}", "status": "error",
                                              "output": output}], role="lead")
        self.assertEqual(self.store.refused_team_tool_calls(attempt), 0)
        # A refusal given as a dict or as content parts counts; so does one reported as completed.
        refusal = {"error": "you already have a read_inbox wait running", "unread": 0}
        for n, (status, output) in enumerate((("error", refusal), ("completed", [{"type": "text", "text": REFUSAL}]),
                                              ("completed", REFUSAL))):
            self.store.add_events(self.job, [{"id": f"r-{n}", "type": "tool_call", "tool": "team_read_inbox",
                                              "args": {}, "callId": f"r-{n}", "status": status,
                                              "output": output}], role="lead")
        self.assertEqual(self.store.refused_team_tool_calls(attempt), 3)
        # Another tool's output quoting a refusal is not one.
        self.store.add_events(self.job, [{"id": "bash", "type": "tool_call", "tool": "bash", "args": {},
                                          "callId": "bash", "status": "completed", "output": REFUSAL}], role="lead")
        self.assertEqual(self.store.refused_team_tool_calls(attempt), 3)

    def test_the_batch_sends_more_messages_than_the_tool_cap(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2"), piece("p3")]})
        self.store.add_checkpoint(self.job, "owner-message")
        self.wake_lead()
        messages = [{"message": {"to": f"p{n % 3 + 1}", "text": f"step {n}", "urgent": False}} for n in range(10)]
        self.assertGreater(len(messages), self.cfg.limit("lead_tool_messages"))
        lead_run = self.live("lead")
        self.lead_says(*messages)  # finish_worker, then _lead_finished applies the batch
        self.assertIsNotNone(self.store.attempt(lead_run["id"])["finished_at"])
        sent = [m["text"] for m in self.store.agent_messages(self.job) if m["from_role"] == "lead"]
        self.assertEqual(sent, [f"step {n}" for n in range(10)])
        self.assertEqual(self.store.lead_message_refusals(self.job, lead_run["id"]), [])
        self.assertEqual(self.thread()["invalid_batches"], 0)


if __name__ == "__main__":
    unittest.main()
