"""Ticket threads mirrored from the scanner's worker registry."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from messenger import tickets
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

    def test_malformed_entries_are_skipped(self):
        with patch("fleet.view_registry.load", return_value={"x": {"container": "x"}, "y": "junk"}):
            self.assertEqual(tickets.sync(self.store), [])

    def test_ticket_tiers_follow_contact_modes(self):
        self.assertEqual(tickets.ticket_tiers(Contact("l", "L", "local", None, ("tickets", "direct"))), {"local"})
        self.assertEqual(tickets.ticket_tiers(Contact("c", "C", "frontier", "claude", ("direct",))), set())
        self.assertEqual(tickets.ticket_tiers(Contact("f", "F", "frontier", None, ("direct",))), set())
