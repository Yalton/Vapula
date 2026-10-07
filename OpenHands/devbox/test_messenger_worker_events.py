"""Reading worker events into the messenger cache."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import isolation
from fleet.isolation import Worker
from messenger import worker_events
from messenger.store import Store

W = Worker("fleet-direct-a", "http://w", "k", "conv", isolation.OPENCODE)


class WorkerEventsTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "m.db")
        self.tid = self.store.create_direct("local", "o/r", "x")

    def tearDown(self):
        self.dir.cleanup()

    def test_a_legacy_worker_has_no_events_to_read(self):
        legacy = Worker("fleet-direct-l", "http://l", "k", "c")
        with patch("fleet.opencode_worker.fetch_events") as opencode, \
             patch("fleet.claude_worker.fetch_events") as claude:
            self.assertEqual(worker_events.fetch_events(legacy, None), [])
        opencode.assert_not_called()
        claude.assert_not_called()

    def test_poll_caches_new_events_and_survives_a_bad_worker(self):
        bad = Worker("fleet-direct-b", "http://bad", "k", "c", isolation.OPENCODE)
        other = self.store.create_direct("local", "o/r", "y")

        def fake(worker, **_kwargs):
            if worker.endpoint == "http://bad":
                raise RuntimeError("down")
            return [{"id": "e1", "timestamp": "t1"}]

        with patch("fleet.opencode_worker.fetch_events", side_effect=fake):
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

    def test_team_entries_tag_their_events(self):
        store = MagicMock()
        store.last_event_timestamp.return_value = None
        with patch.object(worker_events, "fetch_events", return_value=[{"id": "e"}]):
            worker_events.poll_once(store, [("j-1", W, 0, "p2", "builder")])
        store.last_event_timestamp.assert_called_once_with("j-1", piece_id="p2", role="builder")
        self.assertEqual(store.add_events.call_args.kwargs["role"], "builder")

    def test_a_legacy_worker_refuses_a_message(self):
        with self.assertRaises(RuntimeError):
            worker_events.send_message(Worker("fleet-direct-l", "http://l", "k", "c"), "use pytest")
