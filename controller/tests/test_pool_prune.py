"""Tests for vapula pool prune [--host NAME] [--all] (vap-oq6f.46)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vapula import compute, config  # noqa: E402
from vapula.store import Store  # noqa: E402


class PoolPruneTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "vapula.db", compute=True)
        self.runner1 = config.ComputeRunner(name="box1", token_sha256="a" * 64, ticket_secret="s" * 40)
        self.runner2 = config.ComputeRunner(name="box2", token_sha256="b" * 64, ticket_secret="t" * 40)
        comp = config.ComputeConfig(enabled=True, runners=(self.runner1, self.runner2), images=("run-python:local",))
        self.cfg = type("Cfg", (), {"compute": comp})()
        self.router = compute.Router(lambda: self.cfg, self.store)
        for runner, url in ((self.runner1, "http://127.0.0.1:8787"), (self.runner2, "http://127.0.0.1:8788")):
            self.router.register(runner, {
                "cores": 4, "host_cores": 4, "memory_mb": 8192, "labels": ["linux", "python"],
                "version": "1", "data_url": url,
                "max_runs": 1, "max_run_cpus": 4, "max_run_memory_bytes": 4 * 1024 ** 3,
                "warm_slots": True,
            })

    def test_request_prune_delivers_on_heartbeat_and_clears_on_result(self):
        queued = self.router.request_prune("box1", all_volumes=True)
        self.assertEqual(len(queued["queued"]), 1)
        pid = queued["queued"][0]["id"]
        self.assertEqual(queued["queued"][0]["host"], "box1")
        self.assertTrue(queued["queued"][0]["all"])

        hb1 = self.router.heartbeat(self.runner1, {"running_runs": [], "pressure": 0.0})
        self.assertEqual(hb1["prune"], {"id": pid, "all": True})
        hb2 = self.router.heartbeat(self.runner2, {"running_runs": [], "pressure": 0.0})
        self.assertNotIn("prune", hb2)

        hb1_done = self.router.heartbeat(self.runner1, {
            "running_runs": [], "pressure": 0.0,
            "prune_result": {"id": pid, "slots_removed": 2, "caches_removed": 1, "images_removed": 0, "failures": 0},
        })
        self.assertNotIn("prune", hb1_done)
        self.assertEqual(self.router._prune_results["box1"]["slots_removed"], 2)

    def test_request_prune_all_hosts_and_unknown_host_404(self):
        queued = self.router.request_prune(None, all_volumes=False)
        self.assertEqual(sorted(item["host"] for item in queued["queued"]), ["box1", "box2"])
        with self.assertRaises(compute.Refused) as ctx:
            self.router.request_prune("no-such-box", all_volumes=False)
        self.assertEqual(ctx.exception.status, 404)


if __name__ == "__main__":
    unittest.main()
