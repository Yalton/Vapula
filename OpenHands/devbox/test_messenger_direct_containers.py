"""The deploy-time report on running fleet-direct containers."""

import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from messenger import direct_containers
from messenger.store import Store


class DirectContainerReportTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.db = Path(self.tempdir.name) / "messenger.db"
        store = Store(self.db)
        thread = store.create_direct("local", "lab/repo", "task")
        live = store.new_attempt(thread, "main", "/w1", "local")
        store.update_attempt(live, container="fleet-direct-live")
        done = store.new_attempt(thread, "main", "/w2", "local")
        store.update_attempt(done, container="fleet-direct-done")
        store.update_attempt(done, status="DONE", finished_at="2026-10-04T00:00:00+00:00")

    def test_names_are_classified_by_what_the_store_recorded(self):
        self.assertEqual(
            direct_containers.classify(
                ["fleet-direct-live", "fleet-direct-done", "fleet-direct-legacy"], self.db),
            {"fleet-direct-live": "live", "fleet-direct-done": "finished",
             "fleet-direct-legacy": "unrecorded"})

    def test_the_store_is_read_without_being_written(self):
        before = self.db.stat().st_mtime_ns
        self.db.chmod(0o400)
        self.addCleanup(self.db.chmod, 0o600)
        direct_containers.classify(["fleet-direct-legacy"], self.db)
        self.assertEqual(self.db.stat().st_mtime_ns, before)

    def test_a_missing_store_recorded_nothing(self):
        missing = Path(self.tempdir.name) / "absent.db"
        self.assertEqual(direct_containers.classify(["fleet-direct-x"], missing),
                         {"fleet-direct-x": "unrecorded"})
        self.assertFalse(missing.exists())

    def test_main_prints_one_tab_separated_line_per_name(self):
        out = io.StringIO()
        with patch.dict(os.environ, {"FLEET_MESSENGER_DB": str(self.db)}), redirect_stdout(out):
            self.assertEqual(direct_containers.main(["fleet-direct-done", "fleet-direct-legacy"]), 0)
        self.assertEqual(out.getvalue().splitlines(),
                         ["fleet-direct-done\tfinished", "fleet-direct-legacy\tunrecorded"])


if __name__ == "__main__":
    unittest.main()
