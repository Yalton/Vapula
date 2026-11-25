"""Controller tests for orchestrator Inbox reporting: blocks as questions, finished work as digest (vap-b526.5)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from vapula import approvals, orchestrator_reports
from vapula.orchestrator_reports import BlockedItem, FinishedItem, OrchestratorReporter
from vapula.store import Store


class OrchestratorReportingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "vapula.db")
        self.now = [1_795_500_000.0]
        self.reporter = OrchestratorReporter(self.store, clock=lambda: self.now[0])

    def test_one_blocked_bead_becomes_one_inbox_question_with_options_and_recommendation(self):
        batch = self.reporter.report_blocks([
            BlockedItem(
                work_id="map-abc",
                title="Deploy analytics MCP on LLCBox",
                reason="Missing bearer token on LLCBox host",
                repo="example-owner/example-app",
                url="https://gitea.example/example-owner/example-app/issues/13",
            ),
        ])
        self.assertIsNotNone(batch)
        inbox = self.store.approvals_for_owner()["open"]
        self.assertEqual(len(inbox), 1)
        self.assertEqual(len(inbox[0]["items"]), 1)
        q = inbox[0]["items"][0]
        self.assertIn("Deploy analytics MCP", q["title"])
        self.assertTrue(any("Missing bearer token" in p for p in q["body"]))
        self.assertGreaterEqual(len(q["options"]), 2)
        self.assertEqual(sum(1 for o in q["options"] if o["rec"]), 1)

        # Idempotent retry does not create a duplicate Inbox batch.
        again = self.reporter.report_blocks([
            BlockedItem(
                work_id="map-abc",
                title="Deploy analytics MCP on LLCBox",
                reason="Missing bearer token on LLCBox host",
                repo="example-owner/example-app",
                url="https://gitea.example/example-owner/example-app/issues/13",
            ),
        ])
        self.assertEqual(again["id"], batch["id"])
        self.assertEqual(len(self.store.approvals_for_owner()["open"]), 1)

    def test_multiple_blocked_beads_go_in_one_batch(self):
        batch = self.reporter.report_blocks([
            BlockedItem(work_id="map-1", title="First block", reason="Need choice A or B", repo="example-owner/example-repo"),
            BlockedItem(work_id="map-2", title="Second block", reason="Need credential", repo="example-owner/example-repo"),
        ])
        self.assertIsNotNone(batch)
        inbox = self.store.approvals_for_owner()["open"]
        self.assertEqual(len(inbox), 1)
        self.assertEqual(len(inbox[0]["items"]), 2)
        for q in inbox[0]["items"]:
            self.assertGreaterEqual(len(q["options"]), 2)
            self.assertEqual(sum(1 for o in q["options"] if o["rec"]), 1)

    def test_five_finished_beads_become_one_short_digest(self):
        for i in range(1, 6):
            self.now[0] += 10
            self.reporter.record_finished(FinishedItem(
                work_id=f"map-done-{i}",
                title=f"Finished task {i}",
                repo="example-owner/example-repo",
                pr_url=f"https://gitea.example/example-owner/example-repo/pulls/{100 + i}",
            ))
        # Recording finished work does not spam one Inbox message per bead.
        self.assertEqual(self.store.approvals_for_owner()["open"], [])
        self.assertEqual(len(self.reporter.pending_finished()), 5)

        digest = self.reporter.flush_digest()
        self.assertIsNotNone(digest)
        inbox = self.store.approvals_for_owner()["open"]
        self.assertEqual(len(inbox), 1)
        self.assertEqual(len(inbox[0]["items"]), 1)
        item = inbox[0]["items"][0]
        self.assertIn("5 finished items", item["title"])
        body_joined = "\n".join(item["body"])
        for i in range(1, 6):
            self.assertIn(f"map-done-{i}", body_joined)
            self.assertIn(f"pulls/{100 + i}", body_joined)

        # Second flush is a no-op once all 5 are digested.
        self.assertEqual(self.reporter.pending_finished(), [])
        self.assertIsNone(self.reporter.flush_digest())
        self.assertEqual(len(self.store.approvals_for_owner()["open"]), 1)

    def test_block_question_requires_options_and_single_recommendation(self):
        with self.assertRaises(approvals.ApprovalError):
            self.reporter.report_blocks([
                BlockedItem("map-bad", "Bad", "no rec", options=[
                    {"key": "a", "label": "A", "rec": False},
                    {"key": "b", "label": "B", "rec": False},
                ]),
            ])


if __name__ == "__main__":
    unittest.main()
