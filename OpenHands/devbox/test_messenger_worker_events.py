"""Reading worker events into the messenger cache."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet.isolation import Worker
from messenger import worker_events
from messenger.store import Store

W = Worker("fleet-direct-a", "http://w", "k", "conv")


class WorkerEventsTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "m.db")
        self.tid = self.store.create_direct("local", "o/r", "x")

    def tearDown(self):
        self.dir.cleanup()

    def test_fetch_follows_pages_and_passes_since(self):
        pages = [{"items": [{"id": "a"}], "next_page_id": "p2"}, {"items": [{"id": "b"}]}]
        with patch("fleet.isolation._request", side_effect=pages) as req:
            got = worker_events.fetch_events(W, "2026-10-02T00:00:00")
        self.assertEqual([e["id"] for e in got], ["a", "b"])
        first, second = req.call_args_list[0].args[2], req.call_args_list[1].args[2]
        self.assertIn("timestamp__gte=2026-10-02T00%3A00%3A00", first)
        self.assertIn("page_id=p2", second)

    def test_poll_caches_new_events_and_survives_a_bad_worker(self):
        bad = Worker("fleet-direct-b", "http://bad", "k", "c")
        other = self.store.create_direct("local", "o/r", "y")

        def fake(endpoint, key, path, *a, **k):
            if endpoint == "http://bad":
                raise RuntimeError("down")
            return {"items": [{"id": "e1", "timestamp": "t1"}]}

        with patch("fleet.isolation._request", side_effect=fake):
            self.assertEqual(worker_events.poll_once(self.store, [(other, bad, 0), (self.tid, W, 2)]), 1)
            self.assertEqual(worker_events.poll_once(self.store, [(self.tid, W, 2)]), 0)
        self.assertEqual([(r["event"]["id"], r["bead_seq"]) for r in self.store.events(self.tid)], [("e1", 2)])

    def test_delayed_worker_events_keep_the_captured_series(self):
        attempt_id = self.store.new_attempt(self.tid, "b", "/w", "local", bead_seq=2)
        captured_series = self.store.attempt(attempt_id)["series"]

        def delayed_fetch(_worker, _since):
            self.store.set_state(self.tid, "queued", followups=1)
            return [{"id": "old-series", "timestamp": "t1"}]

        with patch("messenger.worker_events.fetch_events", side_effect=delayed_fetch):
            self.assertEqual(worker_events.poll_once(
                self.store, [(self.tid, W, 2)], series_by_thread={self.tid: captured_series}), 1)
        self.assertEqual(self.store.events(self.tid)[0]["series"], 0)

    def test_send_message_posts_user_text_and_tolerates_429(self):
        with patch("fleet.isolation._request") as req:
            worker_events.send_message(W, "use pytest")
        args = req.call_args.args
        self.assertEqual(args[2:4], ("/api/conversations/conv/events", "POST"))
        self.assertEqual(args[4]["content"][0]["text"], "use pytest")
        self.assertTrue(args[4]["run"])
        with patch("fleet.isolation._request", side_effect=RuntimeError("POST x -> 429: busy")):
            worker_events.send_message(W, "again")  # saved by the server; no raise
