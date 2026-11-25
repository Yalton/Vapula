"""Controller tests for orchestrator Inbox reporting: blocks as questions, finished work as digest (vap-b526.5)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from vapula import approvals, orchestrator_reports
from vapula.orchestrator_reports import (
    BLOCK_PRINCIPAL,
    DIGEST_PRINCIPAL,
    MAX_DIGEST_SUMMARY,
    ORCHESTRATOR_SCOPE,
    BlockedItem,
    FinishedItem,
    OrchestratorReporter,
)
from vapula.store import Store


class OrchestratorReportingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "vapula.db")
        self.now = [1_795_500_000.0]
        self.reporter = OrchestratorReporter(self.store, clock=lambda: self.now[0])

    def test_one_blocked_bead_becomes_one_inbox_question_and_dedups_per_work_id(self):
        batches = self.reporter.report_blocks([
            BlockedItem(
                work_id="map-abc",
                title="Deploy analytics MCP on LLCBox",
                reason="Missing bearer token on LLCBox host",
                repo="example-owner/example-app",
                url="https://gitea.example/example-owner/example-app/issues/13",
            ),
        ])
        self.assertEqual(len(batches), 1)
        inbox = self.store.approvals_for_owner()["open"]
        self.assertEqual(len(inbox), 1)
        self.assertEqual(len(inbox[0]["items"]), 1)
        q = inbox[0]["items"][0]
        self.assertIn("Deploy analytics MCP", q["title"])
        self.assertTrue(any("Missing bearer token" in p for p in q["body"]))
        self.assertGreaterEqual(len(q["options"]), 2)
        self.assertEqual(sum(1 for o in q["options"] if o["rec"]), 1)

        # Reworded reason for the same live work_id does not duplicate.
        self.assertEqual(self.reporter.report_blocks([
            BlockedItem(
                work_id="map-abc",
                title="Deploy analytics MCP on LLCBox",
                reason="Still missing bearer token (reworded)",
                repo="example-owner/example-app",
            ),
        ]), [])
        self.assertEqual(len(self.store.approvals_for_owner()["open"]), 1)

        # Reporting [A, B] skips A (live) and queues only B.
        more = self.reporter.report_blocks([
            BlockedItem(work_id="map-abc", title="A", reason="reworded"),
            BlockedItem(work_id="map-def", title="Second block", reason="Need decision"),
        ])
        self.assertEqual(len(more), 1)
        self.assertEqual(len(more[0]["items"]), 1)
        self.assertIn("Second block", more[0]["items"][0]["title"])

        # Once the owner answers/dismisses A, a new block on A is reported again.
        self.assertEqual(self.store.approval_answer(q["id"], answer="unblock", at=self.now[0] + 5), "ok")
        reblocked = self.reporter.report_blocks([
            BlockedItem(work_id="map-abc", title="Deploy analytics MCP", reason="New blocker"),
        ])
        self.assertEqual(len(reblocked), 1)

    def test_chunks_over_max_items_and_truncates_long_reason(self):
        long_reason = "x" * (approvals.MAX_BODY + 1500)
        blocks = [
            BlockedItem(work_id=f"map-b-{i}", title=f"Block {i}", reason=long_reason if i == 0 else "Need input",
                        repo="example-owner/example-repo")
            for i in range(approvals.MAX_ITEMS + 5)
        ]
        batches = self.reporter.report_blocks(blocks)
        self.assertEqual(len(batches), 2)
        self.assertEqual(len(batches[0]["items"]), approvals.MAX_ITEMS)
        self.assertEqual(len(batches[1]["items"]), 5)
        first_body = batches[0]["items"][0]["body"]
        self.assertLessEqual(sum(len(p) for p in first_body), approvals.MAX_BODY)
        self.assertTrue(first_body[0].endswith("..."))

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

        digests = self.reporter.flush_digest()
        self.assertEqual(len(digests), 1)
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
        self.assertEqual(self.reporter.flush_digest(), [])
        self.assertEqual(len(self.store.approvals_for_owner()["open"]), 1)

    def test_digest_splits_over_max_body_and_caps_summary_without_dropping_rows(self):
        big_summary = "s" * (MAX_DIGEST_SUMMARY + 200)
        for i in range(25):
            self.now[0] += 1
            self.reporter.record_finished(FinishedItem(
                work_id=f"map-big-{i:02d}",
                title=f"Completed item number {i:02d}",
                repo="example-owner/example-repo",
                summary=big_summary,
                pr_url=f"https://gitea.example/example-owner/example-repo/pulls/{200 + i}",
            ))
        digests = self.reporter.flush_digest()
        self.assertGreater(len(digests), 1)
        self.assertEqual(self.reporter.pending_finished(), [])
        all_text = "\n".join("\n".join(b["items"][0]["body"]) for b in digests)
        for i in range(25):
            self.assertIn(f"map-big-{i:02d}", all_text)
        # Summary was capped so no 400-char run of 's' appears.
        self.assertNotIn("s" * (MAX_DIGEST_SUMMARY + 10), all_text)

    def test_reopened_work_id_finishes_again_and_refreshes_finished_at(self):
        self.reporter.record_finished(FinishedItem(work_id="map-reopen", title="First pass"), at=1000.0)
        # Refresh while still undigested updates finished_at and title.
        self.reporter.record_finished(FinishedItem(work_id="map-reopen", title="First pass updated"), at=1050.0)
        pending = self.reporter.pending_finished()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["finished_at"], 1050.0)
        self.assertEqual(pending[0]["title"], "First pass updated")

        d1 = self.reporter.flush_digest(at=1100.0)
        self.assertEqual(len(d1), 1)
        self.assertEqual(self.reporter.pending_finished(), [])

        # Reopened and finished a second time -> new pending row and new digest.
        self.reporter.record_finished(FinishedItem(work_id="map-reopen", title="Second pass"), at=1200.0)
        self.assertEqual(len(self.reporter.pending_finished()), 1)
        d2 = self.reporter.flush_digest(at=1250.0)
        self.assertEqual(len(d2), 1)
        self.assertNotEqual(d2[0]["id"], d1[0]["id"])
        self.assertIn("Second pass", "\n".join(d2[0]["items"][0]["body"]))

    def test_blocks_digests_and_owner_merge_are_exempt_from_expiry(self):
        b_batch = self.reporter.report_blocks([
            BlockedItem(work_id="map-stay", title="Stay open", reason="Needs owner"),
        ], at=1000.0)[0]
        self.reporter.record_finished(FinishedItem(work_id="map-fin", title="Done"), at=1000.0)
        d_batch = self.reporter.flush_digest(at=1000.0)[0]
        _, m_batch = self.store.approval_create(
            {"id": "orchestrator", "instance_id": "orchestrator", "principal_id": "orchestrator", "repo": "example-owner/example-repo"},
            [{"title": "Merge PR", "body": ["Review"], "options": []}],
            client_ref=f"{approvals.OWNER_MERGE_PREFIX}abc", label="merge-review", at=1000.0,
        )
        _, normal_batch = self.store.approval_create(
            {"id": "sess-1", "instance_id": "inst-1", "principal_id": "agent-1", "repo": "example-owner/example-repo"},
            [{"title": "Normal", "body": ["Q"], "options": []}],
            client_ref="normal-1", label="chat", at=1000.0,
        )

        expired = self.store.approval_expire(1000.0 + approvals.EXPIRE_AFTER * 2)
        self.assertIn(normal_batch["id"], expired)
        for kept in (b_batch["id"], d_batch["id"], m_batch["id"]):
            self.assertNotIn(kept, expired)

    def test_multi_repo_blocks_use_fixed_scope_and_are_readable_via_read_block_answers(self):
        batches = self.reporter.report_blocks([
            BlockedItem(work_id="map-1", title="Map block", reason="Need choice", repo="example-owner/example-repo"),
            BlockedItem(work_id="mkt-1", title="Mkt block", reason="Need token", repo="example-owner/example-app"),
        ])
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0]["repo"], ORCHESTRATOR_SCOPE)
        readable = self.reporter.read_block_answers()
        self.assertEqual([b["id"] for b in readable], [batches[0]["id"]])

    def test_owner_merge_quota_cannot_starve_blocks_or_digests_and_flush_is_atomic(self):
        # Saturate the shared "orchestrator" principal (used by owner-merge).
        for i in range(approvals.MAX_OPEN_BATCHES):
            self.store.approval_create(
                {"id": "orchestrator", "instance_id": "orchestrator", "principal_id": "orchestrator",
                 "repo": "example-owner/example-repo"},
                [{"title": f"PR {i}", "body": ["Review"], "options": []}],
                client_ref=f"{approvals.OWNER_MERGE_PREFIX}{i}", label="merge-review", at=1000.0 + i,
            )
        # Blocks and digests still succeed under their own principals.
        b = self.reporter.report_blocks([BlockedItem(work_id="map-ok", title="Still works", reason="Isolated")])
        self.assertEqual(len(b), 1)
        self.assertEqual(b[0]["principal_id"], BLOCK_PRINCIPAL)

        self.reporter.record_finished(FinishedItem(work_id="map-d-ok", title="Still digests"))
        d = self.reporter.flush_digest()
        self.assertEqual(len(d), 1)
        self.assertEqual(d[0]["principal_id"], DIGEST_PRINCIPAL)

        # If the digest principal itself hits MAX_OPEN_BATCHES, flush_digest rolls back atomically.
        for i in range(approvals.MAX_OPEN_BATCHES - 1):
            self.store.approval_create(
                {"id": DIGEST_PRINCIPAL, "instance_id": DIGEST_PRINCIPAL, "principal_id": DIGEST_PRINCIPAL,
                 "repo": ORCHESTRATOR_SCOPE},
                [{"title": f"Old digest {i}", "body": ["x"], "options": []}],
                client_ref=f"{approvals.ORCH_DIGEST_PREFIX}fill-{i}", label="orchestrator-digest", at=2000.0 + i,
            )
        self.reporter.record_finished(FinishedItem(work_id="map-atomic", title="Must not be lost"))
        with self.assertRaises(approvals.ApprovalError):
            self.reporter.flush_digest()
        self.assertEqual([r["work_id"] for r in self.reporter.pending_finished()], ["map-atomic"])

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
