"""Tests for the Beads client. Every bd invocation in the fleet goes through it."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))

from fleet import beads
from real_bd import native_bd

REAL_BD = native_bd()


class RunJsonTests(unittest.TestCase):
    def test_ready_can_request_the_entire_queue(self):
        with patch.object(beads, "run_json", return_value=[]) as run:
            self.assertEqual(beads.ready(limit=0), [])
        self.assertEqual(run.call_args.args[0], ["ready", "--limit", "0"])

    def test_empty_output_is_an_empty_list_not_a_crash(self):
        with patch.object(beads, "run", return_value=""):
            self.assertEqual(beads.run_json(["list"]), [])

    def test_actor_is_passed_before_the_subcommand(self):
        seen = {}

        def fake_run(args, capture_output, text, check, timeout=None):
            seen["args"] = args
            seen["timeout"] = timeout
            return type("R", (), {"stdout": "[]"})()

        with patch.object(beads.subprocess, "run", side_effect=fake_run):
            beads.run(["ready", "--claim"], actor="claude-fleet")

        self.assertIn("--actor", seen["args"])
        self.assertLess(seen["args"].index("--actor"), seen["args"].index("ready"))
        self.assertEqual(seen["args"][seen["args"].index("--actor") + 1], "claude-fleet")
        # No bd call may hang a scan; every invocation is bounded.
        self.assertEqual(seen["timeout"], beads.TIMEOUT_SECONDS)


    def test_a_failure_carries_bds_reason_and_stays_a_called_process_error(self):
        # vap-pvm2: fail-open reports print str(exc); without stderr they
        # cannot tell a missing database from Dolt being down.
        def fake_run(args, **kwargs):
            raise subprocess.CalledProcessError(
                1, args, output="", stderr="\nError: no beads database found\nhint: bd init\n")

        with patch.object(beads.subprocess, "run", side_effect=fake_run):
            with self.assertRaises(subprocess.CalledProcessError) as caught:
                beads.run(["ready"])

        self.assertIn("returned non-zero exit status 1", str(caught.exception))
        self.assertTrue(str(caught.exception).endswith(": Error: no beads database found"))
        self.assertEqual(caught.exception.returncode, 1)

class ListAllTests(unittest.TestCase):
    def test_list_all_passes_the_all_flag_so_closed_beads_are_included(self):
        captured = {}

        def fake_run_json(args, actor=None):
            captured["args"] = args
            return []

        with patch.object(beads, "run_json", side_effect=fake_run_json):
            beads.list_all()

        self.assertIn("--all", captured["args"])

    def test_index_by_external_ref_skips_beads_without_one(self):
        rows = [
            {"id": "a", "external_ref": "gitea-o/r#1"},
            {"id": "b", "external_ref": ""},
            {"id": "c"},
        ]
        with patch.object(beads, "list_all", return_value=rows):
            index = beads.index_by_external_ref()

        self.assertEqual(list(index), ["gitea-o/r#1"])
        self.assertEqual(index["gitea-o/r#1"]["id"], "a")


class WriteTests(unittest.TestCase):
    def setUp(self):
        self.calls = []

        def record(args, actor=None):
            self.calls.append(args)
            return [{"id": "fleet-abc"}]

        self.patcher = patch.object(beads, "run_json", side_effect=record)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()

    def test_create_sends_external_ref_and_metadata_as_json(self):
        bead_id = beads.create(
            "Add the task model",
            body="Depends on nothing",
            external_ref="gitea-o/r#2",
            metadata={"repo": "o/r", "base": "master"},
        )

        args = self.calls[0]
        self.assertEqual(bead_id, "fleet-abc")
        self.assertEqual(args[args.index("--external-ref") + 1], "gitea-o/r#2")
        self.assertEqual(
            json.loads(args[args.index("--metadata") + 1]),
            {"repo": "o/r", "base": "master"},
        )

    def test_set_metadata_sends_one_key_value_pair_per_field(self):
        beads.set_metadata("fleet-abc", conversation_id="conv-1", attempts_local=2)

        args = self.calls[0]
        pairs = [args[i + 1] for i, a in enumerate(args) if a == "--set-metadata"]
        self.assertCountEqual(pairs, ["conversation_id=conv-1", "attempts_local=2"])

    def test_dep_add_orders_blocked_before_blocker(self):
        beads.dep_add("fleet-dependent", "fleet-prerequisite")

        self.assertEqual(
            self.calls[0][:4], ["dep", "add", "fleet-dependent", "fleet-prerequisite"]
        )

    def test_dep_remove_orders_blocked_before_blocker(self):
        beads.dep_remove("fleet-dependent", "fleet-prerequisite")

        self.assertEqual(
            self.calls[0][:4], ["dep", "remove", "fleet-dependent", "fleet-prerequisite"]
        )

    def test_ready_claim_returns_none_when_nothing_is_ready(self):
        self.patcher.stop()
        with patch.object(beads, "run_json", return_value=[]):
            self.assertIsNone(beads.ready_claim(actor="local-fleet"))
        self.patcher.start()

    def test_ready_claim_returns_the_single_claimed_bead(self):
        self.patcher.stop()
        with patch.object(beads, "run_json", return_value=[{"id": "fleet-xyz"}]):
            claimed = beads.ready_claim(actor="local-fleet", labels=["tier:local"])
        self.patcher.start()

        self.assertEqual(claimed["id"], "fleet-xyz")

    def test_reopen_closed_uses_bd_reopen(self):
        beads.reopen_closed("fleet-abc")
        self.assertEqual(self.calls[0], ["reopen", "fleet-abc"])
        self.assertEqual(self.calls[1], ["unclaim", "fleet-abc", "--force"])

    def test_add_and_remove_label_touch_only_that_label(self):
        beads.add_label("fleet-abc", "blocked:external")
        beads.remove_label("fleet-abc", "blocked:external")
        self.assertEqual(self.calls[0], ["update", "fleet-abc", "--add-label", "blocked:external"])
        self.assertEqual(self.calls[1], ["update", "fleet-abc", "--remove-label", "blocked:external"])

    def test_set_description_replaces_the_body(self):
        beads.set_description("fleet-abc", "new body")
        self.assertEqual(self.calls[0], ["update", "fleet-abc", "-d", "new body"])


class LabelTests(unittest.TestCase):
    def test_set_labels_replaces_rather_than_adds(self):
        calls = []
        with patch.object(beads, "run_json", side_effect=lambda a, actor=None: calls.append(a) or []):
            beads.set_labels("fleet-1", ["tier:claude"])

        self.assertIn("--set-labels", calls[0])
        self.assertEqual(calls[0][calls[0].index("--set-labels") + 1], "tier:claude")


class ReopenTests(unittest.TestCase):
    def test_reopen_force_unclaims_so_a_held_claim_cannot_refuse_it(self):
        """bd >= 1.3 refuses `assign <id> ""` on another actor's in_progress
        claim. The fleet reopens on the dead worker's behalf, so it releases
        with `unclaim --force`, which also clears started_at and the lease."""
        calls = []
        with patch.object(beads, "run_json", side_effect=lambda a, actor=None: calls.append(a) or []):
            beads.reopen("fleet-1")

        self.assertEqual(calls, [["unclaim", "fleet-1", "--force"]])

    def test_reopen_falls_back_to_unassigning_when_unclaim_fails(self):
        """bd 1.2.2 has no `unclaim`, and 1.3 refuses it for an unassigned bead.
        `bd ready --claim` skips any bead that already has an assignee, even
        an open one, so the fallback must still clear it and reopen."""
        calls = []

        def fake(args, actor=None):
            calls.append(args)
            if args[0] == "unclaim":
                raise subprocess.CalledProcessError(1, args)
            return []

        with patch.object(beads, "run_json", side_effect=fake):
            beads.reopen("fleet-1")

        self.assertEqual(calls[1:], [
            ["assign", "fleet-1", ""],
            ["update", "fleet-1", "--status", "open"],
        ])

    def test_fallback_tolerates_update_refusing_an_already_open_bead(self):
        def fake(args, actor=None):
            if args[0] in ("unclaim", "update"):
                raise subprocess.CalledProcessError(1, args)
            return []

        with patch.object(beads, "run_json", side_effect=fake):
            beads.reopen("fleet-1")


class FakeBd:
    """Stands in for subprocess.run under beads.run: serves `list` from *rows*
    and records every bd subcommand, so a test can count the reads."""

    def __init__(self, rows):
        self.rows = rows
        self.calls = []
        self.fail = set()

    def __call__(self, command, **kwargs):
        args = command[command.index("-C") + 2:]
        if args and args[0] == "--actor":
            args = args[2:]
        self.calls.append(args)
        if args[0] in self.fail:
            raise subprocess.CalledProcessError(1, command, "", "Error: boom")
        out = json.dumps(self.rows) if args[0] == "list" else "[]"
        return type("R", (), {"stdout": out})()

    def count(self, name):
        return sum(1 for args in self.calls if args[0] == name)


class ScanSnapshotTests(unittest.TestCase):
    """vap-nbzp: every bd call opens the whole embedded Dolt store, so a scan
    pass lists the fleet once and lists again only after it has written."""

    def setUp(self):
        self.bd = FakeBd([
            {"id": "fleet-1", "external_ref": "gitea-o/r#1", "status": "open",
             "labels": ["tier:local", "x"],
             "metadata": {"repo": "o/r", "phase": "queued", "attempts_local": 2,
                          "flag": True, "rate": 1.5, "empty": "", "digits": "007",
                          "typed": "1"}},
            {"id": "fleet-2", "external_ref": "gitea-o/r#2", "status": "open",
             "labels": ["tier:local"], "metadata": {"phase": "queued"}},
        ])
        patcher = patch.object(beads.subprocess, "run", side_effect=self.bd)
        patcher.start()
        self.addCleanup(patcher.stop)

    def updates(self):
        return [args for args in self.bd.calls if args[0] == "update"]

    def test_outside_a_snapshot_every_read_runs_bd(self):
        beads.list_all()
        beads.index_by_external_ref()
        self.assertEqual(self.bd.count("list"), 2)

    def test_a_pass_lists_once_however_many_phases_read(self):
        with beads.scan_snapshot():
            first = beads.list_all()
            index = beads.index_by_external_ref()
            again = beads.list_all()
        self.assertEqual(self.bd.count("list"), 1)
        self.assertEqual(first, again)
        self.assertEqual(index["gitea-o/r#1"]["id"], "fleet-1")

    def test_each_read_gets_its_own_rows(self):
        # A phase that edits a row in hand must not change what the next phase reads.
        with beads.scan_snapshot():
            beads.list_all()[0]["labels"].append("mutated")
            self.assertEqual(beads.list_all()[0]["labels"], ["tier:local", "x"])

    def test_any_write_makes_the_next_read_list_again(self):
        writes = {"set_metadata": lambda: beads.set_metadata("fleet-1", phase="running"),
                  "set_labels": lambda: beads.set_labels("fleet-1", ["tier:frontier"]),
                  "set_text": lambda: beads.set_text("fleet-1", "t", "b"),
                  "close": lambda: beads.close("fleet-1"),
                  "reopen": lambda: beads.reopen("fleet-1"),
                  "reopen_closed": lambda: beads.reopen_closed("fleet-1"),
                  "add_label": lambda: beads.add_label("fleet-1", "y"),
                  "remove_label": lambda: beads.remove_label("fleet-1", "x"),
                  "set_description": lambda: beads.set_description("fleet-1", "d"),
                  "dep_add": lambda: beads.dep_add("fleet-1", "fleet-2"),
                  "dep_remove": lambda: beads.dep_remove("fleet-1", "fleet-2"),
                  "ready_claim": lambda: beads.ready_claim(actor="local-fleet")}
        for name, write in writes.items():
            self.bd.calls.clear()
            with beads.scan_snapshot():
                beads.list_all()
                write()
                beads.list_all()
                beads.list_all()
            self.assertEqual(self.bd.count("list"), 2, name)

    def test_create_makes_the_next_read_list_again(self):
        with beads.scan_snapshot():
            beads.list_all()
            with self.assertRaises(TypeError):  # the fake's empty reply carries no id
                beads.create("t", body="b", external_ref="gitea-o/r#3", metadata={})
            beads.list_all()
        self.assertEqual(self.bd.count("list"), 2)

    def test_a_failed_write_still_makes_the_next_read_list_again(self):
        # It may have landed before bd reported the failure.
        self.bd.fail.add("update")
        with beads.scan_snapshot():
            beads.list_all()
            with self.assertRaises(subprocess.CalledProcessError):
                beads.set_metadata("fleet-1", phase="running")
            beads.list_all()
        self.assertEqual(self.bd.count("list"), 2)

    def test_a_failed_list_is_not_remembered(self):
        self.bd.fail.add("list")
        with beads.scan_snapshot():
            with self.assertRaises(subprocess.CalledProcessError):
                beads.list_all()
            self.bd.fail.clear()
            beads.list_all()
            beads.list_all()
        self.assertEqual(self.bd.count("list"), 2)

    def test_read_only_queries_keep_the_snapshot(self):
        with beads.scan_snapshot():
            beads.list_all()
            beads.ready(exclude_labels=["x"])
            beads.list_all()
        self.assertEqual(self.bd.count("list"), 1)

    def test_the_snapshot_ends_with_the_pass(self):
        with beads.scan_snapshot():
            beads.list_all()
        beads.list_all()
        self.assertEqual(self.bd.count("list"), 2)

    def test_set_metadata_to_the_stored_values_writes_nothing(self):
        with beads.scan_snapshot():
            beads.list_all()
            beads.set_metadata("fleet-1", phase="queued", attempts_local=2, rate=1.5,
                               empty="", digits="007", repo="o/r")
            beads.list_all()
        self.assertEqual(self.updates(), [])
        self.assertEqual(self.bd.count("list"), 1)

    def test_set_metadata_writes_whenever_bd_could_store_something_else(self):
        cases = [{"phase": "running"},               # a new value
                 {"phase": "queued", "absent": ""},  # a key bd does not have yet
                 {"typed": 1},                       # bd would store the number 1, not "1"
                 {"flag": True},                     # "True" is a string to bd, not true
                 {"attempts_local": "2.0"},
                 {"digits": 7}]
        for fields in cases:
            self.bd.calls.clear()
            with beads.scan_snapshot():
                beads.list_all()
                beads.set_metadata("fleet-1", **fields)
            self.assertEqual(len(self.updates()), 1, fields)

    def test_no_write_is_skipped_without_a_current_row(self):
        with beads.scan_snapshot():  # nothing listed yet
            beads.set_metadata("fleet-1", phase="queued")
        beads.set_metadata("fleet-1", phase="queued")  # no snapshot at all
        self.assertEqual(len(self.updates()), 2)

    def test_after_writing_a_bead_its_row_is_not_trusted_until_listed_again(self):
        with beads.scan_snapshot():
            beads.list_all()
            beads.set_metadata("fleet-1", phase="running")
            beads.set_metadata("fleet-1", phase="queued")  # stored value now unknown
            beads.set_metadata("fleet-2", phase="queued")  # untouched row: still known
        self.assertEqual(len(self.updates()), 2)

    def test_any_write_but_a_plain_update_distrusts_every_row(self):
        writes = {"ready_claim": lambda: beads.ready_claim(actor="local-fleet"),
                  "close": lambda: beads.close("fleet-1"),
                  "reopen": lambda: beads.reopen("fleet-1"),
                  "dep_add": lambda: beads.dep_add("fleet-1", "fleet-3"),
                  "dep_remove": lambda: beads.dep_remove("fleet-1", "fleet-3")}
        for name, write in writes.items():
            self.bd.calls.clear()
            with beads.scan_snapshot():
                beads.list_all()
                write()
                beads.set_metadata("fleet-2", phase="queued")
            self.assertEqual(len([a for a in self.updates() if a[1] == "fleet-2"]), 1, name)

    def test_create_distrusts_every_row(self):
        with beads.scan_snapshot():
            beads.list_all()
            with self.assertRaises(TypeError):  # the fake's empty reply carries no id
                beads.create("t", body="b", external_ref="gitea-o/r#3", metadata={})
            beads.set_metadata("fleet-2", phase="queued")
        self.assertEqual(len(self.updates()), 1)

    def test_a_claim_spelled_with_equals_is_a_write(self):
        with beads.scan_snapshot():
            beads.list_all()
            beads.run(["ready", "--claim=true", "--json"])
            beads.list_all()
        self.assertEqual(self.bd.count("list"), 2)

    def test_a_nested_snapshot_shares_the_outer_one(self):
        with beads.scan_snapshot():
            beads.list_all()
            with beads.scan_snapshot():
                beads.list_all()
                beads.set_metadata("fleet-2", phase="queued")  # skipped: row known
            beads.list_all()  # leaving the inner block kept the outer snapshot
        beads.list_all()
        self.assertEqual(self.bd.count("list"), 2)
        self.assertEqual(self.updates(), [])

    def test_set_labels_to_the_stored_set_writes_nothing(self):
        with beads.scan_snapshot():
            beads.list_all()
            beads.set_labels("fleet-1", ["x", "tier:local"])
        self.assertEqual(self.updates(), [])

    def test_set_labels_writes_a_different_set(self):
        for labels in (["tier:local"], ["tier:local", "x", "y"], ["tier:local", "x", "x"], []):
            self.bd.calls.clear()
            with beads.scan_snapshot():
                beads.list_all()
                beads.set_labels("fleet-1", labels)
            self.assertEqual(len(self.updates()), 1, labels)


def _bd_path():
    """The bd on PATH, so the integration test runs against whatever version
    this machine has rather than a hard-coded install location."""
    return REAL_BD


@unittest.skipUnless(_bd_path() and shutil.which("git"), "real bd and git required")
class RealBdReopenTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        db = Path(self.temp.name)
        subprocess.run(["git", "init", "-q", str(db)], check=True)
        subprocess.run([_bd_path(), "init", "--prefix", "t", "--non-interactive",
                        "--init-if-missing", "--stealth"], cwd=db, check=True,
                       capture_output=True, text=True)
        for name, value in (("BD_BIN", _bd_path()), ("DB_DIR", db)):
            patcher = patch.object(beads, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _show(self, bead_id):
        return beads._first(beads.run_json(["show", bead_id]))

    def test_reopen_returns_a_claimed_bead_to_its_pre_claim_state(self):
        bead_id = beads.create("Work", body="b", external_ref="gitea-o/r#1", metadata={})
        self.assertEqual(beads.ready_claim(actor="dead-worker")["id"], bead_id)

        beads.reopen(bead_id)

        row = self._show(bead_id)
        self.assertEqual(row["status"], "open")
        self.assertFalse(row.get("assignee"))
        has_unclaim = subprocess.run([_bd_path(), "unclaim", "--help"],
                                     capture_output=True).returncode == 0
        if has_unclaim:
            # Older bd has no CLI way to clear started_at; newer bd must.
            self.assertFalse(row.get("started_at"))
        # Another worker can take it again.
        self.assertEqual(beads.ready_claim(actor="next-worker")["id"], bead_id)

    def test_close_finishes_a_bead_another_actor_claimed(self):
        """The worker claims its mirror; the scanner closes it after merge.
        bd >= 1.3 refuses a plain close when the assignee is not the actor."""
        bead_id = beads.create("Work", body="b", external_ref="bead-o/r#t-2", metadata={})
        self.assertEqual(beads.ready_claim(actor="local-fleet")["id"], bead_id)

        beads.close(bead_id)

        self.assertEqual(self._show(bead_id)["status"], "closed")

    def test_reopen_closed_makes_a_closed_claimed_bead_claimable_again(self):
        """A requeued mirror was closed while still assigned to the fleet.
        `bd reopen` alone keeps that assignee, and `bd ready --claim` skips
        any bead with one, so the mirror would never be dispatched again."""
        bead_id = beads.create("Work", body="b", external_ref="bead-o/r#t-1", metadata={})
        self.assertEqual(beads.ready_claim(actor="fleet")["id"], bead_id)
        beads.run_json(["close", bead_id, "--force"])

        beads.reopen_closed(bead_id)

        row = self._show(bead_id)
        self.assertEqual(row["status"], "open")
        self.assertFalse(row.get("assignee"))
        self.assertEqual(beads.ready_claim(actor="fleet")["id"], bead_id)


@unittest.skipUnless(_bd_path() and shutil.which("git"), "real bd and git required")
class RealBdNoOpWriteTests(unittest.TestCase):
    """What set_metadata and set_labels skip as unchanged must be exactly what
    bd already stores: a skipped write that bd would have stored differently
    is a lost state change."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        db = Path(self.temp.name)
        subprocess.run(["git", "init", "-q", str(db)], check=True)
        subprocess.run([_bd_path(), "init", "--prefix", "t", "--non-interactive",
                        "--init-if-missing", "--stealth"], cwd=db, check=True,
                       capture_output=True, text=True)
        for name, value in (("BD_BIN", _bd_path()), ("DB_DIR", db)):
            patcher = patch.object(beads, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_skipped_write_is_one_bd_would_not_have_changed_anything_with(self):
        fields = {"phase": "queued", "count": 2, "rate": 1.5, "flag": True, "on": "true",
                  "empty": "", "digits": "007", "json": '{"x": 1}', "sha": "0123abc",
                  "neg": -3, "text": "two words", "none": None, "list": "[1]",
                  "float_text": "2.0", "big": 12345678901234567890, "pad": " a ",
                  "newline": "line\n", "quoted": '"q"', "null": "null"}
        bead_id = beads.create("Work", body="b", external_ref="gitea-o/r#1", metadata={},
                               labels=["tier:local", "b"])
        beads.set_metadata(bead_id, **fields)
        real_run = beads.subprocess.run
        sent = []

        def spy(command, **kwargs):
            sent.append(command[command.index("-C") + 2])
            return real_run(command, **kwargs)

        skipped = []
        with beads.scan_snapshot(), patch.object(beads.subprocess, "run", side_effect=spy):
            for key, value in fields.items():
                before = beads.list_all()[0]["metadata"]
                sent.clear()
                beads.set_metadata(bead_id, **{key: value})
                if "update" not in sent:
                    skipped.append(key)
                    self.assertEqual(beads.list_all()[0]["metadata"], before, key)
            # Rewriting what bd already holds changes nothing: each skip was safe.
            stored = beads.list_all()[0]["metadata"]
            sent.clear()
            beads.set_labels(bead_id, ["b", "tier:local"])
            self.assertNotIn("update", sent)
        for key in skipped:
            beads.set_metadata(bead_id, **{key: fields[key]})
        self.assertEqual(beads.list_all()[0]["metadata"], stored)
        self.assertEqual(sorted(beads.list_all()[0]["labels"]), ["b", "tier:local"])
        for key in ("phase", "count", "rate", "on", "empty", "digits", "sha", "neg", "text"):
            self.assertIn(key, skipped)

    def test_bd_never_moved_updated_at_for_a_write_that_changes_nothing(self):
        """Skipping identical writes leaves every updated_at reader as it was
        (the CI-wait and conflict deadlines' bead_age_seconds, the watchdog's
        ready-but-unclaimed alarm) only because bd itself does not move
        updated_at for them. If a bd upgrade starts to, those deadlines used
        to be reset by every scan and the skip would change when they fire."""
        bead_id = beads.create("Work", body="b", external_ref="gitea-o/r#1", metadata={},
                               labels=["tier:local", "b"])
        beads.set_metadata(bead_id, phase="queued", attempts_local=1)
        stamp = beads.list_all()[0]["updated_at"]
        time.sleep(1.2)  # updated_at has one-second resolution
        beads.set_metadata(bead_id, phase="queued", attempts_local=1)
        beads.set_labels(bead_id, ["b", "tier:local"])
        self.assertEqual(beads.list_all()[0]["updated_at"], stamp)
        beads.set_metadata(bead_id, phase="running")
        self.assertGreater(beads.list_all()[0]["updated_at"], stamp)


if __name__ == "__main__":
    unittest.main()
