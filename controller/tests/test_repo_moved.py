"""fleet.repo_moved: carrying state over to a transferred repository (vap-bhwi)."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from fleet import repo_moved
from vapula.store import Store

OLD, NEW = "acme/watchtower", "agents/WatchTower"


def sha(repo, n=None):
    digest = hashlib.sha256(repo.encode()).hexdigest()
    return digest[:n] if n else digest


def insert(db, table, **values):
    """One row with *values*; every other required column gets a blank of its type."""
    for _, name, kind, notnull, default, _ in db.execute(f'PRAGMA table_info("{table}")'):
        if notnull and default is None and name not in values:
            values[name] = 0 if "INT" in kind.upper() else "x"
    names = ", ".join(values)
    db.execute(f'INSERT INTO "{table}" ({names}) VALUES ({", ".join("?" for _ in values)})', tuple(values.values()))


class RepoMovedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.state, self.beads_root = root / "state", root / "beads"
        self.settings, self.db, self.view = root / "fleet-settings.json", root / "vapula.db", root / "maintenance.json"
        self.queue, self.queue_writes, self.gitea = [], [], NEW
        self.paths = {"state": self.state, "beads_root": self.beads_root, "settings": self.settings,
                      "maintenance_view": self.view, "vapula_db": self.db, "queue": lambda: self.queue,
                      "queue_write": lambda *write: self.queue_writes.append(write),
                      "gitea_name": lambda repo: self.gitea}
        # What the fleet and Vapula keep under the old name.
        (self.beads_root / "acme-watchtower" / ".beads").mkdir(parents=True)
        (self.state / "maintenance").mkdir(parents=True)
        (self.state / "maintenance" / f"{sha(OLD)}.json").write_text("{}")
        (self.state / "e2e-evidence" / sha(OLD, 16) / "7").mkdir(parents=True)
        (self.state / "review-mining.json").write_text(json.dumps({"repos": {OLD: {"next": 5}, "acme/other": {}}}))
        (self.state / "maintenance" / "open-pull-heads.json").write_text(
            json.dumps({f"{OLD}#3": "abc", "acme/other#3": "def"}))
        self.view.write_text(json.dumps({OLD: {"suppressed": True, "events": []}}))
        self.settings.write_text(json.dumps({"version": 1, "fleet": {
            "repo_trusted_labelers": {"Acme/WatchTower": ["sam"]}, "bot_grant_skip": ["acme/watchtower", "acme/Vapula"]}}))
        Store(self.db)  # the real schema
        with sqlite3.connect(self.db) as db:
            insert(db, "fleet_pulls", repo=OLD, number=3)
            insert(db, "threads", id="t-1", repo=OLD, repos_json=json.dumps([OLD, "acme/other"]),
                   bases_json=json.dumps({OLD: "main"}))
            insert(db, "threads", id="t-2", repo="acme/other")

    def run_it(self, apply):
        lines = []
        count = repo_moved.run(OLD, NEW, apply=apply, paths=self.paths, out=lines.append)
        return count, lines

    def test_a_dry_run_lists_every_change_and_changes_nothing(self):
        self.queue = [{"id": "fleet-9", "status": "closed", "external_ref": f"gitea-{OLD}#4", "metadata": {"repo": OLD}}]
        count, lines = self.run_it(apply=False)
        self.assertEqual(count, 9, lines)
        self.assertTrue(all(line.startswith("would ") for line in lines[:-1]), lines)
        self.assertTrue((self.beads_root / "acme-watchtower").is_dir())
        self.assertEqual(self.queue_writes, [])
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT repo FROM threads WHERE id = 't-1'").fetchone(), (OLD,))

    def test_apply_moves_the_state_to_the_new_name(self):
        self.queue = [{"id": "fleet-9", "status": "closed", "external_ref": f"gitea-{OLD}#4", "metadata": {"repo": OLD}},
                      {"id": "fleet-8", "status": "closed", "external_ref": f"bead-{OLD}#w-1", "metadata": {}}]
        self.run_it(apply=True)
        self.assertTrue((self.beads_root / "agents-WatchTower" / ".beads").is_dir())
        self.assertFalse((self.beads_root / "acme-watchtower").exists())
        self.assertTrue((self.state / "maintenance" / f"{sha(NEW)}.json").is_file())
        self.assertTrue((self.state / "e2e-evidence" / sha(NEW, 16) / "7").is_dir())
        self.assertEqual(json.loads((self.state / "review-mining.json").read_text())["repos"],
                         {NEW: {"next": 5}, "acme/other": {}})
        self.assertEqual(json.loads((self.state / "maintenance" / "open-pull-heads.json").read_text()),
                         {f"{NEW}#3": "abc", "acme/other#3": "def"})
        self.assertEqual(json.loads(self.view.read_text()), {NEW: {"suppressed": True, "events": []}})
        fleet = json.loads(self.settings.read_text())["fleet"]
        self.assertEqual((fleet["repo_trusted_labelers"], fleet["bot_grant_skip"]),
                         ({NEW: ["sam"]}, [NEW, "acme/Vapula"]))
        self.assertEqual(self.queue_writes, [("fleet-9", f"gitea-{NEW}#4", NEW), ("fleet-8", f"bead-{NEW}#w-1", None)])
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT repo FROM fleet_pulls").fetchall(), [(NEW.lower(),)])
            self.assertEqual(db.execute("SELECT id, repo, repos_json, bases_json FROM threads ORDER BY id").fetchall(),
                             [("t-1", NEW, json.dumps([NEW, "acme/other"]), json.dumps({NEW: "main"})),
                              ("t-2", "acme/other", "[]", "{}")])
        # Run again: nothing is left under the old name.
        self.queue = []
        self.assertEqual(self.run_it(apply=True), (0, [f"nothing stored under {OLD}"]))

    def test_a_database_clash_refuses_before_anything_moves(self):
        with sqlite3.connect(self.db) as db:
            insert(db, "fleet_pulls", repo=NEW.lower(), number=3)
        for apply in (False, True):
            with self.subTest(apply=apply), self.assertRaisesRegex(repo_moved.Refused, "clash"):
                self.run_it(apply=apply)
        self.assertTrue((self.beads_root / "acme-watchtower").is_dir())
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT repo FROM threads WHERE id = 't-1'").fetchone(), (OLD,))

    def test_a_file_conflict_lists_in_a_dry_run_and_refuses_both_modes_whole(self):
        (self.beads_root / "agents-WatchTower").mkdir()
        lines = []
        with self.assertRaisesRegex(repo_moved.Refused, "1 conflict.*nothing was changed"):
            repo_moved.run(OLD, NEW, apply=False, paths=self.paths, out=lines.append)
        self.assertTrue(any(line.startswith("conflict: Beads memory workspace") for line in lines), lines)
        self.assertTrue(any(line.startswith("would update Vapula's database") for line in lines), lines)
        self.assertTrue((self.beads_root / "acme-watchtower").is_dir())
        with self.assertRaisesRegex(repo_moved.Refused, "nothing was changed"):
            self.run_it(apply=True)
        self.assertTrue((self.state / "maintenance" / f"{sha(OLD)}.json").is_file())  # nothing else moved
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT repo FROM threads WHERE id = 't-1'").fetchone(), (OLD,))

    def test_a_dry_run_exits_2_on_a_review_mining_clash(self):
        """vap-l2f3: a script gating --apply on a clean dry run must see a state-file clash."""
        (self.state / "review-mining.json").write_text(json.dumps({"repos": {OLD: {"next": 5}, NEW: {"next": 9}}}))
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(repo_moved, "default_paths", return_value=self.paths), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(repo_moved.main([OLD, NEW]), 2)
        self.assertIn(f"conflict: the review-mining schedule in {self.state / 'review-mining.json'}: "
                      f"both {OLD} and {NEW} are there", out.getvalue())
        self.assertIn("would move maintenance state", out.getvalue())
        self.assertIn("refused: 1 conflict(s)", err.getvalue())
        self.assertEqual(json.loads((self.state / "review-mining.json").read_text())["repos"],
                         {OLD: {"next": 5}, NEW: {"next": 9}})

    def test_live_work_under_the_old_name_is_refused(self):
        self.queue = [{"id": "fleet-1", "status": "open", "external_ref": f"gitea-{OLD}#4", "metadata": {}}]
        with self.assertRaisesRegex(repo_moved.Refused, "fleet-1"):
            self.run_it(apply=True)
        self.queue = []
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE threads SET state = 'running' WHERE id = 't-1'")
        with self.assertRaisesRegex(repo_moved.Refused, "t-1"):
            self.run_it(apply=True)
        self.assertTrue((self.beads_root / "acme-watchtower").is_dir())

    def test_a_running_scan_is_refused(self):
        with (self.state / "scanner.lock").open("w") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(repo_moved.Refused, "scan is running"):
                self.run_it(apply=True)

    def test_names_are_spelled_as_gitea_and_the_fleet_spell_them(self):
        self.gitea = "agents/watchtower"  # Gitea spells the new name differently
        with self.assertRaisesRegex(repo_moved.Refused, "Gitea names it agents/watchtower"):
            self.run_it(apply=False)
        self.gitea = NEW
        (self.beads_root / "Acme-WatchTower").mkdir()  # the fleet stored the old name in another case
        with self.assertRaisesRegex(repo_moved.Refused, "Acme-WatchTower"):
            self.run_it(apply=False)

    def test_names_are_checked(self):
        for old, new in (("watchtower", NEW), (OLD, "agents/../x"), (OLD, OLD)):
            with self.subTest(old=old, new=new), self.assertRaises(repo_moved.Refused):
                repo_moved.run(old, new, paths=self.paths, out=lambda _: None)


if __name__ == "__main__":
    unittest.main()
