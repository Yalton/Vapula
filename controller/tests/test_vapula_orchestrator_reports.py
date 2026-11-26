"""Controller tests for orchestrator Inbox reporting: blocks as questions, finished work as digest (vap-b526.5)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).parent))
from vapula import approvals, config, engine, orchestrator_handoff, orchestrator_reports
from vapula.config import Config, Contact, OrchestratorConfig
from vapula.orchestrator_reports import (
    BLOCK_PRINCIPAL,
    DIGEST_PRINCIPAL,
    MAX_DIGEST_SUMMARY,
    ORCHESTRATOR_SCOPE,
    BlockedItem,
    FinishedItem,
    OrchestratorReportLoop,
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


def _handoff_instruction(work_id: str, title: str, repo: str = "example-owner/example-repo") -> str:
    return orchestrator_handoff.format_work_order_task({
        "contract_version": "1.0",
        "work_id": work_id,
        "approval_id": f"app-{work_id}",
        "title": title,
        "description": f"Work on {title}",
        "repo": repo,
        "done_when": {"command": "pytest -q"},
        "goals": ["g1"],
        "budget_class": "standard",
        "git_authority_source": ".fleet.json",
        "created_at": "2026-11-24T12:00:00Z",
    })


class OrchestratorReportLoopIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / "vapula.db")
        self.cfg = Config(
            (Contact("local", "Local", "local", None, ("direct",)),),
            ("yalt/*", "business/*"),
            config.hash_password("pw"),
            public_url="https://vapula.test",
            orchestrator=OrchestratorConfig(daily_cap=20, timezone="America/Chicago", digest_interval_seconds=600),
        )
        self.eng = engine.Engine(
            self.store, self.cfg, MagicMock(), MagicMock(), workspace_root=self.root, token="tok",
        )
        self.now = [1_795_500_000.0]
        self.loop = OrchestratorReportLoop(
            self.store, self.eng, self.cfg, gitea_url="https://gitea.example", clock=lambda: self.now[0],
        )
        # Seed empty DB so subsequent threads created in each test are post-deploy.
        self.loop.run_once()

    def _create_handoff_direct(self, work_id: str, title: str, state: str, *, reason: str = "",
                               repo: str = "example-owner/example-repo", pr_url: str = "", pr_state: str = "",
                               pr_number: int = 42) -> str:
        tid, _ = self.store.create_job(
            "desk", f"ref-{work_id}-{self.now[0]}", "local", repo,
            _handoff_instruction(work_id, title, repo=repo), handoff=True,
        )
        kwargs = {}
        if pr_url:
            kwargs["pr_url"] = pr_url
            kwargs["pr_number"] = pr_number
        if pr_state:
            kwargs["pr_closed"] = pr_state == "closed"
        self.store.set_state(tid, state, reason, **kwargs)
        if pr_url:
            pull_state = pr_state or ("merged" if state == "merged" else "open")
            self.store.record_pull(tid, 0, pr_number, pr_url, state=pull_state)
        return tid

    def test_blocked_detection_skips_usage_wait_and_unblock_answer_resumes_thread(self):
        stalled_tid = self._create_handoff_direct(
            "map-blk-1", "Fix LLCBox token", "stalled", reason="Missing bearer token",
            repo="example-owner/example-app",
        )
        # usage-wait must NOT generate an Inbox question (vap-b526.3).
        self._create_handoff_direct(
            "map-wait-1", "Waiting on daily cap", "usage-wait", reason="Usage gate paused",
        )
        # Non-handoff thread is ignored by orchestrator loop.
        non_handoff = self.store.create_direct("local", "example-owner/example-repo", "normal chat")
        self.store.set_state(non_handoff, "stalled", "ordinary stall")

        summary = self.loop.run_once()
        self.assertEqual(summary["blocks_reported"], 1)
        inbox = self.store.approvals_for_owner()["open"]
        self.assertEqual(len(inbox), 1)
        self.assertEqual(inbox[0]["principal_id"], BLOCK_PRINCIPAL)
        q = inbox[0]["items"][0]
        self.assertIn("Fix LLCBox token", q["title"])

        # Repeated tick does not duplicate.
        self.assertEqual(self.loop.run_once()["blocks_reported"], 0)

        # Owner answers "unblock" with guidance note -> note posted, thread retried, answer marked acted.
        self.assertEqual(
            self.store.approval_answer(q["id"], answer="unblock", note="Token is now in /etc/llcbox",
                                       at=self.now[0] + 10),
            "ok",
        )
        res = self.loop.run_once()
        self.assertEqual(res["answers_acted"], 1)
        self.assertEqual(res["blocks_reported"], 0)
        # Direct thread is marked retry requested (not re-reported as blocked) and owner note is delivered.
        self.assertEqual(self.store.thread(stalled_tid)["reason"], engine.RETRY_REQUESTED)
        msgs = self.store.messages(stalled_tid)
        self.assertTrue(any("Token is now in /etc/llcbox" in m["text"] for m in msgs))
        # Answer is locked so a subsequent tick does not act again.
        self.assertEqual(self.loop.run_once()["answers_acted"], 0)
        self.assertEqual(self.loop.reporter.read_block_answers(), [])

    def test_cancel_and_reassign_answers_stop_blocked_threads(self):
        cancel_tid = self._create_handoff_direct("map-can", "Cancel me", "stalled", reason="Stuck")
        reassign_tid = self._create_handoff_direct("map-rea", "Reassign me", "stalled", reason="Wrong approach")

        self.assertEqual(self.loop.run_once()["blocks_reported"], 2)
        items = self.store.approvals_for_owner()["open"][0]["items"]
        by_title = {i["title"]: i["id"] for i in items}

        self.store.approval_answer(by_title["Blocked: Cancel me"], answer="cancel", at=self.now[0] + 5)
        self.store.approval_answer(by_title["Blocked: Reassign me"], answer="reassign",
                                   note="Use local model instead", at=self.now[0] + 6)
        res = self.loop.run_once()
        self.assertEqual(res["answers_acted"], 2)
        self.assertEqual(self.store.thread(cancel_tid)["state"], "stopped")
        self.assertEqual(self.store.thread(reassign_tid)["state"], "stopped")
        self.assertTrue(any("Use local model instead" in m["text"] for m in self.store.messages(reassign_tid)))

    def test_finished_handoff_threads_batch_into_cadenced_digest_and_skip_open_prs(self):
        # 5 merged handoff threads should wait for digest_interval, then flush as 1 digest.
        for i in range(1, 6):
            self.now[0] += 5
            self._create_handoff_direct(
                f"map-fin-{i}", f"Completed bead {i}", "merged",
                reason=f"Merged PR #{100 + i}",
                pr_url=f"https://gitea.example/example-owner/example-repo/pulls/{100 + i}",
            )
        # A 'done' thread with an open PR (pr_open) is NOT finished yet.
        self._create_handoff_direct(
            "map-open-pr", "Waiting on owner merge", "done",
            pr_url="https://gitea.example/example-owner/example-repo/pulls/999",
        )

        first = self.loop.run_once()
        self.assertEqual(first["finished_recorded"], 5)
        self.assertEqual(first["digests_flushed"], 0)
        self.assertEqual(self.store.approvals_for_owner()["open"], [])

        # Before digest_interval (600s), no flush and no duplicate recording.
        self.now[0] += 300
        mid = self.loop.run_once()
        self.assertEqual(mid["finished_recorded"], 0)
        self.assertEqual(mid["digests_flushed"], 0)

        # Past digest_interval -> 1 short digest for all 5 merged beads.
        self.now[0] += 350
        flushed = self.loop.run_once()
        self.assertEqual(flushed["digests_flushed"], 1)
        inbox = self.store.approvals_for_owner()["open"]
        self.assertEqual(len(inbox), 1)
        self.assertEqual(inbox[0]["principal_id"], DIGEST_PRINCIPAL)
        body = "\n".join(inbox[0]["items"][0]["body"])
        for i in range(1, 6):
            self.assertIn(f"map-fin-{i}", body)
        self.assertNotIn("map-open-pr", body)

        # Subsequent passes do NOT re-record or re-digest the same finished threads.
        self.now[0] += 1000
        again = self.loop.run_once()
        self.assertEqual(again["finished_recorded"], 0)
        self.assertEqual(again["digests_flushed"], 0)

        # A reopened bead (new thread for map-fin-1) DOES get recorded and flushed on next cadence.
        self._create_handoff_direct("map-fin-1", "Completed bead 1 (reopened)", "merged", reason="Second merge")
        self.assertEqual(self.loop.run_once()["finished_recorded"], 1)
        self.now[0] += 650
        self.assertEqual(self.loop.run_once()["digests_flushed"], 1)

    def test_orchestrator_config_validates_digest_interval_seconds(self):
        cfg = config._orchestrator({"daily_cap": 15, "timezone": "America/Chicago", "digest_interval_seconds": 900})
        self.assertEqual(cfg.digest_interval_seconds, 900)
        with self.assertRaises(config.ConfigError):
            config._orchestrator({"digest_interval_seconds": 0})
        with self.assertRaises(config.ConfigError):
            config._orchestrator({"digest_interval_seconds": True})

    def test_stale_answer_is_ignored_when_thread_already_resumed_or_updated(self):
        tid = self._create_handoff_direct("map-stale", "Stale test", "stalled", reason="Temp hiccup")
        self.assertEqual(self.loop.run_once()["blocks_reported"], 1)
        item = self.store.approvals_for_owner()["open"][0]["items"][0]

        # Thread recovers to running before owner answers late "cancel".
        self.store.set_state(tid, "running", "Recovered")
        self.store.approval_answer(item["id"], answer="cancel", at=self.now[0] + 10)
        res = self.loop.run_once()
        self.assertEqual(res["answers_acted"], 1)
        # Healthy running thread must NOT be stopped by a stale cancel!
        self.assertEqual(self.store.thread(tid)["state"], "running")
        acted_item = self.store.approval_batch(item["batch_id"])["items"][0]
        self.assertIn("stale, ignored", acted_item["acted"])

    def test_failed_thread_offers_only_reassign_or_cancel_and_refuses_unblock(self):
        tid = self._create_handoff_direct("map-fail", "Broken build", "failed", reason="Unrecoverable")
        self.assertEqual(self.loop.run_once()["blocks_reported"], 1)
        item = self.store.approvals_for_owner()["open"][0]["items"][0]
        option_keys = [o["key"] for o in item["options"]]
        self.assertEqual(option_keys, ["reassign", "cancel"])

        # Direct call to _act_on_answer with "unblock" on a failed thread never falsely claims "resumed".
        asked_at = self.store.thread(tid)["updated_at"]
        outcome = self.loop._act_on_answer(tid, asked_at, "unblock", "")
        self.assertIn("cannot resume", outcome)
        self.assertEqual(self.store.thread(tid)["state"], "failed")

    def test_first_deploy_seeds_historic_threads_without_flooding_inbox(self):
        fresh_store = Store(self.root / "fresh.db")
        fresh_eng = engine.Engine(
            fresh_store, self.cfg, MagicMock(), MagicMock(), workspace_root=self.root, token="tok",
        )
        # Pre-populate historic stalled, failed, and merged handoff threads before loop ever runs.
        for wid, st in (("map-old-1", "stalled"), ("map-old-2", "failed"), ("map-old-3", "merged")):
            tid, _ = fresh_store.create_job(
                "desk", f"old-{wid}", "local", "example-owner/example-repo", _handoff_instruction(wid, wid), handoff=True,
            )
            fresh_store.set_state(tid, st, f"historic {st}")

        now = [1_795_500_000.0]
        fresh_loop = OrchestratorReportLoop(fresh_store, fresh_eng, self.cfg, clock=lambda: now[0])
        first = fresh_loop.run_once(force_digest=True)
        self.assertEqual(first["blocks_reported"], 0)
        self.assertEqual(first["finished_recorded"], 0)
        self.assertEqual(first["digests_flushed"], 0)
        self.assertEqual(fresh_store.approvals_for_owner()["open"], [])

        # A brand-new thread after first deploy IS reported normally.
        new_tid, _ = fresh_store.create_job(
            "desk", "new-1", "local", "example-owner/example-repo", _handoff_instruction("map-new", "New blocker"), handoff=True,
        )
        fresh_store.set_state(new_tid, "stalled", "New problem")
        second = fresh_loop.run_once()
        self.assertEqual(second["blocks_reported"], 1)

    def test_two_threads_for_same_work_id_do_not_collide_in_blocks_or_finished(self):
        t1 = self._create_handoff_direct("map-dup", "Dup work attempt 1", "stalled", reason="Stall 1")
        self.now[0] += 1
        t2 = self._create_handoff_direct("map-dup", "Dup work attempt 2", "stalled", reason="Stall 2")

        self.assertEqual(self.loop.run_once()["blocks_reported"], 2)
        items = self.store.approvals_for_owner()["open"][0]["items"]
        self.assertEqual(len(items), 2)
        by_title = {i["title"]: i["id"] for i in items}

        # Answering the older thread acts on t1 without dropping or touching t2.
        self.store.approval_answer(by_title["Blocked: Dup work attempt 1"], answer="cancel", at=self.now[0] + 5)
        self.assertEqual(self.loop.run_once()["answers_acted"], 1)
        self.assertEqual(self.store.thread(t1)["state"], "stopped")
        self.assertEqual(self.store.thread(t2)["state"], "stalled")

        # Two distinct threads for the same work_id finishing in the same digest window both stay buffered.
        self.now[0] += 1
        f1 = self._create_handoff_direct("map-dup-fin", "Fin 1", "merged", reason="Merged 1")
        self.now[0] += 1
        f2 = self._create_handoff_direct("map-dup-fin", "Fin 2", "merged", reason="Merged 2")
        self.assertNotEqual(f1, f2)
        self.assertEqual(self.loop.run_once()["finished_recorded"], 2)
        self.assertEqual(len(self.loop.reporter.pending_finished()), 2)

    def test_dismissed_block_silences_reask_until_thread_updates(self):
        tid = self._create_handoff_direct("map-dis", "Dismiss me", "stalled", reason="Noisy stall")
        self.assertEqual(self.loop.run_once()["blocks_reported"], 1)
        item = self.store.approvals_for_owner()["open"][0]["items"][0]

        # Owner dismisses -> must NOT re-ask on subsequent ticks while thread is unchanged.
        self.assertEqual(self.store.approval_answer(item["id"], dismissed=True, at=self.now[0] + 5), "ok")
        self.assertEqual(self.loop.run_once()["blocks_reported"], 0)
        self.assertEqual(self.loop.run_once()["blocks_reported"], 0)
        self.assertEqual(self.store.approvals_for_owner()["open"], [])

        # Once the thread updates (new updated_at), a new stall IS reported again.
        with self.store._connect() as db, db:
            db.execute("UPDATE threads SET updated_at = '2099-01-01T00:00:00Z', reason = 'New stall' WHERE id = ?",
                       (tid,))
        self.assertEqual(self.loop.run_once()["blocks_reported"], 1)

    def test_closed_pr_is_recognized_as_finished_and_answer_errors_are_isolated(self):
        # A 'done' thread whose PR was closed unmerged has pr_state='closed' via job_details -> finished.
        self._create_handoff_direct(
            "map-closed-pr", "Closed PR work", "done",
            pr_url="https://gitea.example/example-owner/example-repo/pulls/77", pr_state="closed", pr_number=77,
        )
        self.assertEqual(self.loop.run_once()["finished_recorded"], 1)

        # Per-item exception isolation in _consume_block_answers: one raising item does not stall the second.
        t1 = self._create_handoff_direct("map-iso-1", "Iso 1", "stalled", reason="S1")
        self.now[0] += 1
        t2 = self._create_handoff_direct("map-iso-2", "Iso 2", "stalled", reason="S2")
        self.assertEqual(self.loop.run_once()["blocks_reported"], 2)
        items = self.store.approvals_for_owner()["open"][0]["items"]
        self.store.approval_answer(items[0]["id"], answer="cancel", at=self.now[0] + 5)
        self.store.approval_answer(items[1]["id"], answer="cancel", at=self.now[0] + 6)
        orig = self.loop._act_on_answer

        def flaky(thread_id, asked_at, answer, note):
            if thread_id == t1:
                raise RuntimeError("boom")
            return orig(thread_id, asked_at, answer, note)

        self.loop._act_on_answer = flaky
        res = self.loop.run_once()
        self.assertEqual(res["answers_acted"], 2)
        self.assertEqual(self.store.thread(t2)["state"], "stopped")
        # Failure notice for t1 was buffered for the next digest so the owner hears about it.
        pending_titles = [r["title"] for r in self.loop.reporter.pending_finished()]
        self.assertTrue(any("Action failed" in t and "Iso 1" in t for t in pending_titles))

    def test_deferred_block_at_cap_is_reported_once_cap_clears(self):
        # Saturate BLOCK_PRINCIPAL at MAX_OPEN_BATCHES so the next block report is deferred.
        created_batches = []
        for i in range(approvals.MAX_OPEN_BATCHES):
            _, batch = self.store.approval_create(
                {"id": BLOCK_PRINCIPAL, "instance_id": BLOCK_PRINCIPAL, "principal_id": BLOCK_PRINCIPAL,
                 "repo": ORCHESTRATOR_SCOPE},
                [{"title": f"Existing block {i}", "body": ["waiting"], "options": []}],
                client_ref=f"{approvals.ORCH_BLOCK_PREFIX}cap-{i}", label="orchestrator", at=self.now[0] + i,
            )
            created_batches.append(batch)

        self._create_handoff_direct("map-cap-wait", "Deferred at cap", "stalled", reason="Needs owner")
        # Cap hit -> deferred, scan_since must NOT advance past this thread.
        self.assertEqual(self.loop.run_once()["blocks_reported"], 0)

        # Clear one slot in the cap -> next pass picks up and reports the deferred block!
        self.assertEqual(
            self.store.approval_answer(created_batches[0]["items"][0]["id"], dismissed=True, at=self.now[0] + 100),
            "ok",
        )
        self.assertEqual(self.loop.run_once()["blocks_reported"], 1)
        titles = [b["items"][0]["title"] for b in self.store.approvals_for_owner()["open"]]
        self.assertTrue(any("Deferred at cap" in t for t in titles))

    def test_answered_item_with_no_state_change_is_silenced_until_thread_updates(self):
        tid = self._create_handoff_direct("map-noop", "No-op answer", "stalled", reason="Stuck")
        self.assertEqual(self.loop.run_once()["blocks_reported"], 1)
        item = self.store.approvals_for_owner()["open"][0]["items"][0]

        # Answer with a custom/no-op outcome that leaves the thread stalled at the same updated_at.
        self.store.approval_answer(item["id"], note="", answer="unblock", at=self.now[0] + 5)
        self.loop._act_on_answer = lambda *_args: "retry had no effect"
        self.assertEqual(self.loop.run_once()["answers_acted"], 1)
        # Must NOT immediately re-ask while thread updated_at is unchanged.
        self.assertEqual(self.loop.run_once()["blocks_reported"], 0)
        self.assertEqual(self.store.approvals_for_owner()["open"], [])

        # Once the thread updates, a fresh block question IS asked.
        with self.store._connect() as db, db:
            db.execute("UPDATE threads SET updated_at = '2099-02-01T00:00:00Z' WHERE id = ?", (tid,))
        self.assertEqual(self.loop.run_once()["blocks_reported"], 1)

    def test_env_blocked_faults_never_create_human_inbox_cards(self):
        """vap-5bc4: container/infra faults (submodules, unmounted /data, ModuleNotFoundError, SSH) stay out of Inbox."""
        env_reasons = [
            "git submodule update --init chef attempted to clone git@gitea.example:example-owner/example-sub.git",
            "## Blocker: `chef/` submodule (`example-owner/example-sub`) is not checked out in `/workspace`",
            "/data/projects/example-skills does not exist because /data is not mounted in this environment",
            "bead 1/1: verification failed: ModuleNotFoundError: No module named 'pydantic'",
            "Host key verification failed.",
            "env_blocked: missing runtime binary",
        ]
        for idx, reason in enumerate(env_reasons):
            self.assertTrue(orchestrator_reports.is_env_blocked(reason), msg=reason)
            self._create_handoff_direct(f"env-{idx}", f"Env fault {idx}", "stalled", reason=reason)
        # Genuine human product/design question must STILL create a human Inbox card.
        human_reason = "Should the export button default to CSV or JSON for operator downloads?"
        self.assertFalse(orchestrator_reports.is_env_blocked(human_reason))
        self._create_handoff_direct("human-1", "Choose export format", "stalled", reason=human_reason)

        res = self.loop.run_once()
        self.assertEqual(res["blocks_reported"], 1)
        open_batches = self.store.approvals_for_owner()["open"]
        self.assertEqual(len(open_batches), 1)
        self.assertIn("Choose export format", open_batches[0]["items"][0]["title"])


if __name__ == "__main__":
    unittest.main()
