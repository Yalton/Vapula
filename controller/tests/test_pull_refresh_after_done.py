"""Tests for map-kmtf.10: refresh open pulls on finished threads when merged on Gitea."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vapula import config, engine, jobs  # noqa: E402
from vapula.store import Store  # noqa: E402


class PullRefreshAfterDoneTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / "vapula.db")

    def test_pull_merged_on_forge_after_job_done_is_recorded_with_time(self):
        cfg = config.Config(
            (config.Contact("frontier", "Frontier", "claude", None, ("direct",)),),
            ("acme/*",),
            config.hash_password("pw"),
        )
        forge = MagicMock()
        forge.pull.return_value = {
            "number": 42,
            "state": "closed",
            "merged": True,
            "merged_at": "2026-11-28T20:15:00Z",
        }
        now_ts = [1000.0]
        eng = engine.Engine(
            self.store,
            cfg,
            forge,
            MagicMock(),
            workspace_root=self.root,
            token="tok",
            clock=lambda: now_ts[0],
        )

        tid = self.store.create_direct("frontier", "example-owner/example-repo", "Test job")
        self.store.set_state(
            tid,
            "done",
            "PR left to owner",
            pr_number=42,
            pr_url="https://gitea.example/example-owner/example-repo/pulls/42",
        )
        # Before refresh, pull is open and merged_at is empty.
        pulls_before = self.store.pulls(tid)
        self.assertEqual(len(pulls_before), 1)
        self.assertEqual(pulls_before[0]["state"], "open")
        self.assertEqual(pulls_before[0].get("merged_at", ""), "")
        self.assertEqual(self.store.thread(tid)["merged_at"], "")

        # Run engine tick -> refreshes open pull on finished thread.
        eng.tick()
        forge.pull.assert_called_once_with("example-owner/example-repo", 42)

        pulls_after = self.store.pulls(tid)
        self.assertEqual(pulls_after[0]["state"], "merged")
        self.assertEqual(pulls_after[0]["merged_at"], "2026-11-28T20:15:00Z")
        self.assertEqual(self.store.thread(tid)["merged_at"], "2026-11-28T20:15:00Z")

        # job_status view reflects pr_state == 'merged'.
        detail = self.store.job_details([self.store.thread(tid)])[0]
        view = jobs.view(detail)
        self.assertEqual(view["pr_state"], "merged")

        # Subsequent ticks do not re-poll already merged pull.
        now_ts[0] += 120.0
        eng.tick()
        forge.pull.assert_called_once()


if __name__ == "__main__":
    unittest.main()
