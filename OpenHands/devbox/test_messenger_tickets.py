"""Ticket threads mirrored from the scanner's worker registry."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from messenger import tickets
from messenger import worker_events
from messenger.config import Contact
from messenger.store import Store

ENTRY = {"container": "fleet-worker-1", "endpoint": "http://e", "key": "k", "conversation": "c",
         "tier": "local", "repo": "o/r", "issue": 3, "title": "Fix it",
         "started_at": "2026-10-02T00:00:00+00:00", "stopped_at": None}


class TicketTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "m.db")

    def tearDown(self):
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
                 patch("fleet.isolation.container_state", return_value="exited") as state:
                worker_events.poll_once(self.store, live,
                                        on_error=lambda tid, worker, error:
                                        tickets.settle_if_dead(self.store, tid, worker, error))
            state.assert_called_once_with(ENTRY["container"])
            self.assertIsNotNone(view_registry.load()[ENTRY["container"]]["stopped_at"])
            self.assertEqual(tickets.sync(self.store), [])
            self.assertEqual(self.store.thread("t-fleet-worker-1")["state"], "finished")
            self.assertEqual(len(self.store.events("t-fleet-worker-1")), 1)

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

    def test_ticket_tiers_follow_contact_modes(self):
        self.assertEqual(tickets.ticket_tiers(Contact("l", "L", "local", None, ("tickets", "direct"))), {"local"})
        self.assertEqual(tickets.ticket_tiers(Contact("c", "C", "frontier", "claude", ("direct",))), set())
        self.assertEqual(tickets.ticket_tiers(Contact("f", "F", "frontier", None, ("direct",))), set())
