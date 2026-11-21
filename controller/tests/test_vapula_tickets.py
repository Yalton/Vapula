"""Ticket threads mirrored from the scanner's worker registry."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from vapula import tickets
from vapula import worker_events
from vapula.config import Contact
from vapula.store import Store

ENTRY = {"container": "fleet-worker-1", "endpoint": "http://e", "key": "k", "conversation": "c",
         "tier": "local", "repo": "o/r", "issue": 3, "title": "Fix it",
         "started_at": "2026-10-02T00:00:00+00:00", "stopped_at": None}


class TicketTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "m.db")

    def tearDown(self):
        tickets._missing_since.clear()
        self.dir.cleanup()

    def test_sync_creates_threads_and_returns_live_workers(self):
        stopped = dict(ENTRY, container="fleet-worker-2", stopped_at="2026-10-02T01:00:00+00:00")
        with patch("fleet.view_registry.load", return_value={"fleet-worker-1": ENTRY,
                                                             "fleet-worker-2": stopped}):
            live = tickets.sync(self.store)
        self.assertEqual([(tid, seq) for tid, _, seq in live], [("t-fleet-worker-1", 0)])
        self.assertEqual(live[0][1].key, "k")
        self.assertEqual(self.store.thread("t-fleet-worker-2")["state"], "finished")
        self.assertEqual(self.store.thread("t-fleet-worker-1")["title"], "Fix it")

    def test_a_bead_ticket_is_titled_by_its_bead_id(self):
        entry = dict(ENTRY, issue=None, source_bead="vap-1")
        with patch("fleet.view_registry.load", return_value={"fleet-worker-1": entry}):
            tickets.sync(self.store)
        thread = self.store.thread("t-fleet-worker-1")
        self.assertIsNone(thread["issue"])
        self.assertEqual(thread["title"], "vap-1 Fix it")

    def test_a_reviewer_run_of_a_bead_is_titled_as_its_review(self):
        entry = dict(ENTRY, issue=None, source_bead="vap-1", attempt="review")
        with patch("fleet.view_registry.load", return_value={"fleet-worker-1": entry}):
            tickets.sync(self.store)
        self.assertEqual(self.store.thread("t-fleet-worker-1")["title"], "vap-1 Review: Fix it")

    def test_sync_records_each_run_as_a_stage_of_its_bead(self):
        """vap-z0az: the ticket list groups runs by bead and labels each with its stage."""
        running = dict(ENTRY, bead="fleet-89zx", attempt="repair")
        with patch("fleet.view_registry.load", return_value={"fleet-worker-1": running}):
            tickets.sync(self.store)
        row = self.store.thread("t-fleet-worker-1")
        self.assertEqual((row["ticket_bead"], row["ticket_attempt"], row["ticket_outcome"], row["ticket_tokens"]),
                         ("fleet-89zx", "repair", "", None))
        # Outcome and usage arrive when the run stops, after the row already exists.
        stopped = dict(running, stopped_at="2026-10-02T01:00:00+00:00", terminal_status="ERROR",
                       broker_usage={"input_tokens": 2_763_206, "output_tokens": 15_021, "denied": 11})
        with patch("fleet.view_registry.load", return_value={"fleet-worker-1": stopped}):
            tickets.sync(self.store)
        row = self.store.thread("t-fleet-worker-1")
        self.assertEqual(row["state"], "finished")
        self.assertEqual(row["ticket_outcome"], "error; broker refused 11 requests")
        self.assertEqual(row["ticket_tokens"], 2_778_227)

    def test_a_reviews_verdict_is_part_of_its_outcome(self):
        """vap-1wpq: what a review decided, recorded by the scanner."""
        entry = dict(ENTRY, bead="fleet-89zx", attempt="review", stopped_at="2026-10-02T01:00:00+00:00",
                     terminal_status="FINISHED", review_verdict="approve")
        with patch("fleet.view_registry.load", return_value={"fleet-worker-1": entry}):
            tickets.sync(self.store)
        self.assertEqual(self.store.thread("t-fleet-worker-1")["ticket_outcome"], "finished; approved")

    def test_the_registry_keeps_a_recorded_verdict_and_refuses_unknown_ones(self):
        registry = Path(self.dir.name) / "registry.json"
        with patch.dict("os.environ", {"FLEET_VIEW_REGISTRY": str(registry)}):
            from fleet import view_registry
            view_registry._write({ENTRY["container"]: dict(ENTRY, attempt="review")})
            view_registry.review_verdict(ENTRY["container"], "changes")
            view_registry.review_verdict("gone", "approve")  # a pruned run is no error
            with self.assertRaises(ValueError):
                view_registry.review_verdict(ENTRY["container"], "maybe")
            self.assertEqual(view_registry.load()[ENTRY["container"]]["review_verdict"], "changes")

    def test_runs_recorded_before_stages_are_read_from_their_prompt_and_order(self):
        """MarketingStack #7 as recorded: review repairs said "repair", reviews had no verdict."""
        def run(n, attempt, prompt, **extra):
            return {"container": f"w{n}", "bead": "fleet-89zx", "started_at": f"2026-11-20T0{n}:00:00+00:00",
                    "attempt": attempt, "prompt": prompt, **extra}
        retained = "Repair the retained candidate for issue #7. Original issue: ..."
        review_fix = tickets.REVIEW_REPAIR_PROMPT + ":\n- add a test"
        runs = [run(1, "normal", "Work issue #7 ..."), run(2, "repair", retained),
                run(3, "review", "Review ..."), run(4, "repair", review_fix), run(5, "repair", retained),
                run(6, "review", "Review ..."), run(7, "repair", review_fix), run(8, "review", "Review ..."),
                run(9, "review", "Review ...", review_verdict="approve")]
        stages = tickets.run_stages({r["container"]: r for r in runs})
        self.assertEqual([stages[f"w{n}"] for n in range(1, 10)],
                         [("normal", ""), ("repair", ""), ("review", "changes"), ("review-repair", ""),
                          ("repair", ""), ("review", "changes"), ("review-repair", ""), ("review", ""),
                          ("review", "approve")])

    def test_a_failed_verdict_is_part_of_the_outcome(self):
        entry = dict(ENTRY, bead="fleet-89zx", attempt="normal", stopped_at="2026-10-02T01:00:00+00:00",
                     terminal_status="FINISHED", result_failed=True,
                     result="Candidate needs repair: Traceback (most recent call last):")
        self.assertEqual(tickets.run_outcome(entry), "finished; Candidate needs repair")
        self.assertIsNone(tickets.run_tokens(entry))
        self.assertEqual(tickets.run_outcome(dict(entry, stopped_at=None)), "")
        self.assertIsNone(tickets.run_tokens(dict(entry, broker_usage={"input_tokens": True, "output_tokens": 1})))

    def test_sync_backfills_finished_ticket_agent_without_losing_events(self):
        entry = dict(ENTRY, stopped_at="2026-10-02T01:00:00+00:00", agent_id="codex")
        self.store.upsert_ticket("t-fleet-worker-1", contact_tier="frontier", repo="o/r",
                                 title="Fix it", issue=3, container="fleet-worker-1",
                                 started_at=entry["started_at"], stopped_at=entry["stopped_at"])
        self.store.add_events("t-fleet-worker-1", [{"id": "existing", "type": "fleet.say",
                                                    "timestamp": entry["started_at"], "text": "Earlier work"}])
        before = self.store.thread("t-fleet-worker-1")
        with patch("fleet.view_registry.load", return_value={entry["container"]: entry}):
            tickets.sync(self.store)
            after = self.store.thread("t-fleet-worker-1")
            self.assertEqual(after["contact"], "codex")
            self.assertGreater(after["version"], before["version"])
            self.assertEqual(after["created_at"], before["created_at"])
            self.assertEqual(len(self.store.events("t-fleet-worker-1")), 1)
            tickets.sync(self.store)
        self.assertEqual(self.store.thread("t-fleet-worker-1")["version"], after["version"])
        self.assertEqual([r["id"] for r in self.store.threads_for("codex", set())], ["t-fleet-worker-1"])
        self.assertEqual(self.store.threads_for("frontier", {"frontier"}), [])

    def test_malformed_entries_are_skipped(self):
        with patch("fleet.view_registry.load", return_value={"x": {"container": "x"}, "y": "junk"}):
            self.assertEqual(tickets.sync(self.store), [])

    def test_dead_worker_is_settled_after_failed_poll_and_not_polled_again(self):
        registry = Path(self.dir.name) / "registry.json"
        with patch.dict("os.environ", {"FLEET_VIEW_REGISTRY": str(registry)}):
            from fleet import view_registry
            view_registry._write({ENTRY["container"]: ENTRY})
            live = tickets.sync(self.store)
            with patch.object(worker_events, "fetch_events", side_effect=ConnectionError("refused")), \
                 patch("fleet.isolation.container_state", return_value="exited") as state, \
                 patch.object(tickets.time, "monotonic", side_effect=[0, 0, 11, 11]):
                worker_events.poll_once(self.store, live,
                                        on_error=lambda tid, worker, error:
                                        tickets.settle_if_dead(self.store, tid, worker, error))
                self.assertIsNone(view_registry.load()[ENTRY["container"]]["stopped_at"])
                worker_events.poll_once(self.store, live,
                                        on_error=lambda tid, worker, error:
                                        tickets.settle_if_dead(self.store, tid, worker, error))
            self.assertEqual(state.call_count, 2)
            self.assertIsNotNone(view_registry.load()[ENTRY["container"]]["stopped_at"])
            self.assertEqual(tickets.sync(self.store), [])
            self.assertEqual(self.store.thread("t-fleet-worker-1")["state"], "finished")
            self.assertEqual(len(self.store.events("t-fleet-worker-1")), 1)

    def test_controller_stop_race_shows_verified_result_without_worker_error(self):
        registry = Path(self.dir.name) / "registry.json"
        with patch.dict("os.environ", {"FLEET_VIEW_REGISTRY": str(registry)}):
            from fleet import view_registry
            view_registry._write({ENTRY["container"]: ENTRY})
            live = tickets.sync(self.store)
            with patch.object(worker_events, "fetch_events", side_effect=ConnectionError("refused")), \
                 patch("fleet.isolation.container_state", return_value=""):
                worker_events.poll_once(self.store, live,
                                        on_error=lambda tid, worker, error:
                                        tickets.settle_if_dead(self.store, tid, worker, error))
                view_registry.stopping(ENTRY["container"])
                with patch.object(tickets.time, "monotonic", return_value=100):
                    worker_events.poll_once(self.store, live,
                                            on_error=lambda tid, worker, error:
                                            tickets.settle_if_dead(self.store, tid, worker, error))
            self.assertEqual(self.store.events("t-fleet-worker-1"), [])
            view_registry.stopped(ENTRY["container"], status="FINISHED")
            view_registry.result(ENTRY["container"], "Candidate verified and published for CI review.")
            self.assertEqual(tickets.sync(self.store), [])
            self.assertEqual(tickets.sync(self.store), [])
            events = [item["event"] for item in self.store.events("t-fleet-worker-1")]
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["type"], "fleet.say")
            self.assertIn("published", events[0]["text"])

    def test_verified_result_replaces_a_racing_transport_error(self):
        registry = Path(self.dir.name) / "registry.json"
        with patch.dict("os.environ", {"FLEET_VIEW_REGISTRY": str(registry)}):
            from fleet import view_registry
            view_registry._write({ENTRY["container"]: ENTRY})
            live = tickets.sync(self.store)
            with patch.object(worker_events, "fetch_events", side_effect=ConnectionError("refused")), \
                 patch("fleet.isolation.container_state", return_value=""), \
                 patch.object(tickets.time, "monotonic", side_effect=[0, 0, 11, 11]):
                for _ in range(2):
                    worker_events.poll_once(self.store, live,
                                            on_error=lambda tid, worker, error:
                                            tickets.settle_if_dead(self.store, tid, worker, error))
            self.assertEqual(self.store.events("t-fleet-worker-1")[0]["event"]["type"], "error")
            view_registry.result(ENTRY["container"], "Candidate verified and published.")
            tickets.sync(self.store)
            events = [item["event"] for item in self.store.events("t-fleet-worker-1")]
            self.assertEqual([event["type"] for event in events], ["fleet.say"])

    def test_controller_failed_worker_shows_failure(self):
        registry = Path(self.dir.name) / "registry.json"
        with patch.dict("os.environ", {"FLEET_VIEW_REGISTRY": str(registry)}):
            from fleet import view_registry
            view_registry._write({ENTRY["container"]: ENTRY})
            view_registry.stopped(ENTRY["container"], status="ERROR")
            view_registry.result(ENTRY["container"], "Worker ended without a candidate.", failed=True)
            self.assertEqual(tickets.sync(self.store), [])
            events = [item["event"] for item in self.store.events("t-fleet-worker-1")]
            self.assertEqual(events[0]["type"], "error")
            self.assertIn("without a candidate", events[0]["error"])

    def test_successful_poll_clears_an_earlier_missing_worker_observation(self):
        registry = Path(self.dir.name) / "registry.json"
        with patch.dict("os.environ", {"FLEET_VIEW_REGISTRY": str(registry)}):
            from fleet import view_registry
            view_registry._write({ENTRY["container"]: ENTRY})
            live = tickets.sync(self.store)
            with patch.object(worker_events, "fetch_events", side_effect=ConnectionError("refused")), \
                 patch("fleet.isolation.container_state", return_value=""), \
                 patch.object(tickets.time, "monotonic", return_value=0):
                worker_events.poll_once(self.store, live, on_error=lambda tid, worker, error:
                                        tickets.settle_if_dead(self.store, tid, worker, error))
            self.assertIn(ENTRY["container"], tickets._missing_since)
            with patch.object(worker_events, "fetch_events", return_value=[]):
                worker_events.poll_once(self.store, live, on_success=tickets.poll_succeeded)
            self.assertNotIn(ENTRY["container"], tickets._missing_since)

    def test_failed_poll_does_not_settle_a_running_worker_or_unknown_docker_state(self):
        registry = Path(self.dir.name) / "registry.json"
        with patch.dict("os.environ", {"FLEET_VIEW_REGISTRY": str(registry)}):
            from fleet import view_registry
            view_registry._write({ENTRY["container"]: ENTRY})
            live = tickets.sync(self.store)
            for docker_result in ("running", RuntimeError("Docker unavailable")):
                with patch.object(worker_events, "fetch_events", side_effect=ConnectionError("refused")), \
                     patch("fleet.isolation.container_state", side_effect=(docker_result if isinstance(docker_result, Exception) else None),
                           return_value=(docker_result if isinstance(docker_result, str) else None)):
                    worker_events.poll_once(self.store, live,
                                            on_error=lambda tid, worker, error:
                                            tickets.settle_if_dead(self.store, tid, worker, error))
                self.assertIsNone(view_registry.load()[ENTRY["container"]]["stopped_at"])
                self.assertEqual(len(tickets.sync(self.store)), 1)

    def test_the_recorded_prompt_is_the_threads_first_message_once(self):
        registry = Path(self.dir.name) / "registry.json"
        with patch.dict("os.environ", {"FLEET_VIEW_REGISTRY": str(registry)}):
            from fleet import isolation, view_registry
            worker = isolation.Worker("fleet-worker-1", "http://e", "worker-key-123", "c", isolation.OPENCODE)
            view_registry.record(worker, tier="local", broker_token="grant-token-456", repo="o/r", issue=3,
                                 title="Fix it", bead="b", attempt="normal",
                                 prompt="Fix issue #3\nkey worker-key-123, grant grant-token-456",
                                 prompt_at="2026-10-02T00:00:00+00:00")
            tickets.sync(self.store)
            tickets.sync(self.store)
            self.store.add_events("t-fleet-worker-1", [{"id": "e1", "type": "token", "content": "I'll start",
                                                        "timestamp": "2026-10-02T00:00:01+00:00"}])
            view_registry.stopped("fleet-worker-1")
            tickets.sync(self.store)  # finished: the thread changes state, the prompt stays single
        events = [item["event"] for item in self.store.events("t-fleet-worker-1")]
        self.assertEqual([e["id"] for e in events], ["prompt-fleet-worker-1", "e1"])
        self.assertEqual(events[0]["type"], worker_events.PROMPT_TYPE)
        self.assertEqual(events[0]["timestamp"], "2026-10-02T00:00:00+00:00")
        self.assertEqual(events[0]["text"], "Fix issue #3\nkey [redacted], grant [redacted]")

    def test_a_failed_prompt_write_is_retried_by_a_later_sync(self):
        entry = dict(ENTRY, prompt="Fix issue #3", prompt_at="2026-10-02T00:00:00+00:00")
        with patch("fleet.view_registry.load", return_value={"fleet-worker-1": entry}):
            with patch.object(self.store, "add_events", side_effect=OSError("database is locked")), \
                    patch("builtins.print"):
                tickets.sync(self.store)  # the ticket is created; its prompt is not
            self.assertEqual(self.store.events("t-fleet-worker-1"), [])
            tickets.sync(self.store)  # nothing about the ticket changed, but the prompt is written now
            tickets.sync(self.store)
        events = [item["event"] for item in self.store.events("t-fleet-worker-1")]
        self.assertEqual([(e["id"], e["text"]) for e in events], [("prompt-fleet-worker-1", "Fix issue #3")])

    def test_the_gitea_token_is_redacted_from_a_mirrored_prompt(self):
        entry = dict(ENTRY, prompt="push with gitea-token-789 please")
        with patch("fleet.view_registry.load", return_value={"fleet-worker-1": entry}):
            tickets.sync(self.store, "gitea-token-789")
        events = [item["event"] for item in self.store.events("t-fleet-worker-1")]
        self.assertEqual(events[0]["text"], "push with [redacted] please")

    def test_the_registry_redacts_the_gitea_token_and_never_stores_it(self):
        registry = Path(self.dir.name) / "registry.json"
        with patch.dict("os.environ", {"FLEET_VIEW_REGISTRY": str(registry)}):
            from fleet import isolation, view_registry
            worker = isolation.Worker("fleet-worker-1", "http://e", "worker-key-123", "c", isolation.OPENCODE)
            view_registry.record(worker, tier="local", broker_token="", repo="o/r", issue=3, title="Fix it",
                                 bead="b", attempt="normal", prompt="token gitea-token-789",
                                 gitea_token="gitea-token-789")
            self.assertNotIn("gitea-token-789", registry.read_text())
            self.assertEqual(view_registry.load()["fleet-worker-1"]["prompt"], "token [redacted]")

    def test_an_entry_without_a_prompt_adds_no_message(self):
        with patch("fleet.view_registry.load", return_value={"fleet-worker-1": ENTRY}):
            tickets.sync(self.store)
        self.assertEqual(self.store.events("t-fleet-worker-1"), [])

    def test_prompts_lose_credentials_and_stay_bounded(self):
        from fleet import view_registry
        text = ("clone https://oauth2:abcdef123456@gitea.local/o/r.git\n"
                "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9\n"
                "use sk-ant-api03-ABCDEFGHIJKLMNOPQRSTUV and ghp_ABCDEFGHIJKLMNOPQRSTUVWX and the-secret-value\n"
                "api_key = os.environ['KEY']")
        shown = view_registry.redact_prompt(text, ("the-secret-value", "", None, "short"))
        for secret in ("abcdef123456", "eyJhbGciOiJIUzI1NiJ9", "sk-ant-api03", "ghp_ABC", "the-secret-value"):
            self.assertNotIn(secret, shown)
        self.assertIn("https://[redacted]@gitea.local/o/r.git", shown)
        self.assertIn("api_key = os.environ['KEY']", shown)  # ordinary code in an issue body is kept
        long = view_registry.redact_prompt("x" * (view_registry.PROMPT_LIMIT + 10))
        self.assertTrue(long.endswith("[prompt truncated]"))
        self.assertLess(len(long), view_registry.PROMPT_LIMIT + 40)

    def test_ticket_tiers_follow_contact_modes(self):
        self.assertEqual(tickets.ticket_tiers(Contact("l", "L", "local", None, ("tickets", "direct"))), {"local"})
        self.assertEqual(tickets.ticket_tiers(Contact("c", "C", "frontier", "claude", ("direct",))), set())
        self.assertEqual(tickets.ticket_tiers(Contact("f", "F", "frontier", None, ("direct",))), set())
