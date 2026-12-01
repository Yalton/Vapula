"""The scanner removes its own long-finished checkouts and nothing else (vap-zcju)."""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).parent))
SPEC = importlib.util.spec_from_file_location("prune_scan", ROOT / "agent-fleet-scan.py")
scan = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(scan)

import fleet_test_guard  # noqa: E402

NOW = datetime(2026, 10, 23, 12, 0, tzinfo=timezone.utc)
OLD = (NOW - timedelta(days=2)).isoformat().replace("+00:00", "Z")
RECENT = (NOW - timedelta(hours=12)).isoformat().replace("+00:00", "Z")


def bead(bead_id, *, status="closed", closed_at=OLD, labels=(), **metadata):
    return {"id": bead_id, "status": status, "closed_at": closed_at if status == "closed" else None,
            "labels": list(labels), "metadata": {"repo": "acme/watchtower", **metadata}}


class PruneFinishedWorkspacesTests(unittest.TestCase):
    def setUp(self):
        fleet_test_guard.install(self.addCleanup)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "projects"
        self.root.mkdir()
        registry = Path(temporary.name) / "registry.json"
        registry.write_text("{}")
        for patcher in (patch.object(scan, "WORKSPACE_ROOT", self.root),
                        patch.dict(os.environ, {"FLEET_VIEW_REGISTRY": str(registry)}),
                        patch.object(scan.isolation, "live_mount_sources", return_value=set()),
                        patch("builtins.print")):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.registry = registry
        # The real sudo chown is the deployment's; here every file is ours already.
        reclaim = patch.object(scan.isolation, "reclaim_candidate")
        self.reclaim = reclaim.start()
        self.addCleanup(reclaim.stop)

    def make(self, *names):
        for name in names:
            (self.root / name / ".git").mkdir(parents=True)
            (self.root / name / "file.txt").write_text("x")

    def prune(self, rows):
        return scan.prune_finished_workspaces(rows, now=NOW)

    def remaining(self):
        return sorted(path.name for path in self.root.iterdir())

    def test_old_finished_issue_workspace_and_its_siblings_are_removed(self):
        self.make("acme-watchtower-issue-46", "acme-watchtower-issue-46-controller",
                  "acme-watchtower-issue-46-references", "acme-watchtower-pr-12-cifix-1",
                  "acme-watchtower-pr-12-cifix-1-controller", "acme-watchtower-pr-12-conflict-2")
        removed = self.prune([bead("q-1", issue=46, completion_pr=12)])
        self.assertEqual(sorted(removed), sorted([
            "acme-watchtower-issue-46", "acme-watchtower-issue-46-controller",
            "acme-watchtower-issue-46-references", "acme-watchtower-pr-12-cifix-1",
            "acme-watchtower-pr-12-cifix-1-controller", "acme-watchtower-pr-12-conflict-2"]))
        self.assertEqual(self.remaining(), [])
        self.reclaim.assert_any_call(self.root.resolve() / "acme-watchtower-issue-46")

    def test_old_finished_bead_workspace_is_removed(self):
        self.make("acme-watchtower-bead-wt-7", "acme-watchtower-bead-wt-7-controller")
        rows = [bead("q-2", source_bead="wt-7", source_database="watchtower", completion_pr=3)]
        self.assertEqual(len(self.prune(rows)), 2)
        self.assertEqual(self.remaining(), [])

    def test_recently_finished_work_is_kept(self):
        self.make("acme-watchtower-issue-46")
        self.assertEqual(self.prune([bead("q-1", issue=46, closed_at=RECENT)]), [])
        self.assertEqual(self.remaining(), ["acme-watchtower-issue-46"])

    def test_unknown_finish_time_is_kept(self):
        self.make("acme-watchtower-issue-46", "acme-watchtower-issue-47")
        rows = [bead("q-1", issue=46, closed_at=None), bead("q-2", issue=47, closed_at="not a time")]
        self.assertEqual(self.prune(rows), [])
        self.assertEqual(len(self.remaining()), 2)

    def test_in_progress_work_is_kept_even_beside_an_old_closed_bead(self):
        self.make("acme-watchtower-issue-46", "acme-watchtower-issue-48")
        rows = [bead("q-1", issue=46), bead("q-2", issue=46, status="in_progress"),
                bead("q-3", issue=48, status="open")]
        self.assertEqual(self.prune(rows), [])
        self.assertEqual(len(self.remaining()), 2)

    def test_registry_worker_still_running_is_kept(self):
        self.make("acme-watchtower-issue-46")
        self.registry.write_text(json.dumps({"fleet-worker-a": {"bead": "q-1", "stopped_at": None}}))
        self.assertEqual(self.prune([bead("q-1", issue=46)]), [])
        self.assertEqual(self.remaining(), ["acme-watchtower-issue-46"])

    def test_mounted_workspace_is_kept(self):
        self.make("acme-watchtower-issue-46", "acme-watchtower-issue-47")
        mounted = {self.root.resolve() / "acme-watchtower-issue-46" / "sub"}
        with patch.object(scan.isolation, "live_mount_sources", return_value=mounted):
            removed = self.prune([bead("q-1", issue=46), bead("q-2", issue=47)])
        self.assertEqual(removed, ["acme-watchtower-issue-47"])
        self.assertEqual(self.remaining(), ["acme-watchtower-issue-46"])

    def test_unanswered_docker_listing_removes_nothing(self):
        self.make("acme-watchtower-issue-46")
        with patch.object(scan.isolation, "live_mount_sources", side_effect=RuntimeError("docker down")):
            with self.assertRaises(RuntimeError):
                self.prune([bead("q-1", issue=46)])
        self.assertEqual(self.remaining(), ["acme-watchtower-issue-46"])

    def test_candidate_retained_for_human_inspection_is_kept(self):
        self.make("acme-watchtower-issue-46", "acme-watchtower-issue-47", "acme-watchtower-bead-wt-9")
        rows = [bead("q-1", issue=46, labels=[scan.STUCK_LABEL]),
                bead("q-2", issue=47, phase=scan.PHASE_STUCK, publication_state="repair-stuck"),
                bead("q-3", source_bead="wt-9", source_database="watchtower", bead_give_up="failed twice")]
        self.assertEqual(self.prune(rows), [])
        self.assertEqual(len(self.remaining()), 3)

    def test_unknown_names_and_vapula_job_dirs_are_kept(self):
        self.make("d-0123456789ab-1-thread", "acme-watchtower-d-0123456789ab-1", "notes",
                  "acme-watchtower-issue-46-extra", "acme-watchtower-pr-99-cifix-1",
                  "acme-watchtower-issue-50")
        (self.root / "acme-watchtower-issue-46").symlink_to(self.root / "notes")
        rows = [bead("q-1", issue=46, completion_pr=12)]
        self.assertEqual(self.prune(rows), [])
        self.assertEqual(len(self.remaining()), 7)

    def test_one_failed_removal_does_not_stop_the_rest(self):
        self.make("acme-watchtower-issue-46", "acme-watchtower-issue-47")
        real = scan.shutil.rmtree

        def rmtree(path, *args, **kwargs):
            if Path(path).name == "acme-watchtower-issue-46":
                raise PermissionError("busy")
            return real(path, *args, **kwargs)

        with patch.object(scan.shutil, "rmtree", side_effect=rmtree):
            removed = self.prune([bead("q-1", issue=46), bead("q-2", issue=47)])
        self.assertEqual(removed, ["acme-watchtower-issue-47"])
        self.assertEqual(self.remaining(), ["acme-watchtower-issue-46"])

    def test_one_pass_removes_at_most_the_cap(self):
        names = [f"acme-watchtower-issue-{n}" for n in range(scan.WORKSPACE_PRUNE_PER_PASS + 3)]
        self.make(*names)
        rows = [bead(f"q-{n}", issue=n) for n in range(len(names))]
        self.assertEqual(len(self.prune(rows)), scan.WORKSPACE_PRUNE_PER_PASS)
        self.assertEqual(len(self.remaining()), 3)


class LiveMountSourcesTests(unittest.TestCase):
    def test_lists_mounts_of_created_and_running_containers(self):
        replies = iter([(0, "abc\ndef\n"), (0, "/p/one\n\n/p/two\n")])
        seen = []

        def run(args, **kwargs):
            seen.append(args)
            code, out = next(replies)
            return SimpleNamespace(returncode=code, stdout=out, stderr="")

        with patch.object(scan.isolation.subprocess, "run", side_effect=run):
            self.assertEqual(scan.isolation.live_mount_sources(), {Path("/p/one"), Path("/p/two")})
        self.assertIn("status=created", seen[0])
        self.assertIn("status=running", seen[0])
        self.assertEqual(seen[1][-2:], ["abc", "def"])

    def test_a_docker_failure_raises_rather_than_reporting_no_mounts(self):
        with patch.object(scan.isolation.subprocess, "run",
                          return_value=SimpleNamespace(returncode=1, stdout="", stderr="down")):
            with self.assertRaises(RuntimeError):
                scan.isolation.live_mount_sources()


if __name__ == "__main__":
    unittest.main()
