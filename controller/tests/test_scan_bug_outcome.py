"""Bug reports reproduce first; a bug that does not reproduce closes without a PR (vap-ec0r.11).

Kept apart from test_agent_fleet_scan.py, whose fixtures it borrows, so the
scanner's large test module stays easy to rebase.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
import unittest.mock
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))

import test_agent_fleet_scan as base  # noqa: E402

scan = base.scan
bug_outcome = scan.bug_outcome
setUpModule = base.setUpModule

PROOF = "Ran `python -m app --sum 2 2` on the starting commit: printed 4, as the report expects.\n"
OUTCOME = {"outcome": "already_fixed", "reason": "Fixed by the parser rewrite; 2+2 prints 4 on main.",
           "evidence": [".fleet-evidence/evidence.md"]}


class FinalizeTests(unittest.TestCase):
    """A worker's outcome file on a normal run, through finalize_terminal_candidate."""

    written = staticmethod(base.ProjectRunFlagTests.written)
    git = staticmethod(base.ProjectRunFlagTests.git)
    checkouts = base.ProjectRunFlagTests.checkouts
    running = staticmethod(base.ProjectRunFlagTests.running)
    finalizing = base.ProjectRunFlagTests.finalizing

    def setUp(self):
        base.AgentPinTests.setUp(self)

    def worker_files(self, root, *, outcome=OUTCOME, proof=PROOF, code=None, tracked=None):
        files = {bug_outcome.OUTCOME_FILE: json.dumps(outcome)} if outcome is not None else {}
        trusted, work, sha = self.checkouts(root, tracked or {}, {**files, **(code or {})})
        if proof is not None:
            Path(work, ".fleet-evidence").mkdir()
            Path(work, ".fleet-evidence", "evidence.md").write_text(proof)
        return trusted, work, sha

    @staticmethod
    def issue_run(bead):
        bead["metadata"] = {k: v for k, v in bead["metadata"].items()
                            if k not in ("source_bead", "source_database")}
        bead["metadata"]["issue"] = 4
        return bead

    @contextmanager
    def finishing(self, trusted, gitea=None):
        with self.finalizing(trusted) as m, patch.object(scan.beads, "close") as close:
            if gitea:
                m.gitea.side_effect = gitea
            m.close = close
            yield m

    def test_a_bug_bead_that_does_not_reproduce_closes_without_an_attempt(self):
        with tempfile.TemporaryDirectory() as root:
            trusted, work, sha = self.worker_files(root)
            with self.finishing(trusted) as m:
                self.assertTrue(scan.finalize_terminal_candidate(self.running(work, sha, bug_report="yes"),
                                                                 "token"))
            self.assertFalse(Path(work, bug_outcome.OUTCOME_FILE).exists())
            self.assertFalse(Path(trusted, bug_outcome.OUTCOME_FILE).exists())
        m.close.assert_called_once_with("fleet-9")
        for effect in (m.requeue, m.repair, m.verify, m.commit, m.push, m.gitea, m.set_labels):
            effect.assert_not_called()
        written = self.written(m.set_metadata)
        self.assertEqual(written["bug_outcome"], "already_fixed")
        self.assertEqual(written["bug_outcome_run"], "conv-7")
        self.assertIn("python -m app --sum 2 2", written["bug_outcome_evidence"])
        self.assertEqual(written["bug_outcome_closed"], "1")
        self.assertFalse([key for key in written if key.startswith("attempts_")])
        self.assertNotIn("bead_give_up", written)

    def test_the_record_is_saved_before_the_file_is_removed(self):
        with tempfile.TemporaryDirectory() as root:
            trusted, work, sha = self.worker_files(root)
            seen = {}

            def set_metadata(_, **fields):
                if "bug_outcome" in fields and fields["bug_outcome"]:
                    seen["present"] = Path(trusted, bug_outcome.OUTCOME_FILE).exists()

            with self.finishing(trusted) as m:
                m.set_metadata.side_effect = set_metadata
                scan.finalize_terminal_candidate(self.running(work, sha, bug_report="yes"), "token")
        self.assertTrue(seen["present"])

    def test_an_issue_is_commented_labelled_and_closed(self):
        calls = []

        def gitea(path, token, method="GET", payload=None):
            calls.append((method, path, payload))
            if path.startswith("/repos/o/r/labels?"):
                return [{"id": 31, "name": bug_outcome.LABEL}]
            return {}

        with tempfile.TemporaryDirectory() as root:
            trusted, work, sha = self.worker_files(root)
            bead = self.issue_run(self.running(work, sha, bug_report="yes"))
            with self.finishing(trusted, gitea) as m:
                self.assertTrue(scan.finalize_terminal_candidate(bead, "token"))
        posted = [c for c in calls if c[0] != "GET"]
        self.assertEqual([(method, path) for method, path, _ in posted], [
            ("POST", "/repos/o/r/issues/4/comments"),
            ("POST", "/repos/o/r/issues/4/labels"),
            ("PATCH", "/repos/o/r/issues/4")])
        self.assertIn("already fixed", posted[0][2]["body"])
        self.assertIn("python -m app --sum 2 2", posted[0][2]["body"])
        self.assertEqual(posted[1][2], {"labels": [31]})
        self.assertEqual(posted[2][2], {"state": "closed"})
        m.close.assert_called_once_with("fleet-9")
        m.requeue.assert_not_called()

    def test_a_replay_does_not_comment_twice(self):
        calls = []

        def gitea(path, token, method="GET", payload=None):
            calls.append((method, path))
            return [{"id": 31, "name": bug_outcome.LABEL}] if "labels?" in path else {}

        record = {"outcome": "not_reproducible", "reason": "No crash on main with the given input.",
                  "evidence": PROOF.strip(), "files": ["evidence.md"]}
        with tempfile.TemporaryDirectory() as root:
            trusted, work, sha = self.worker_files(root, outcome=None, proof=None)
            bead = self.issue_run(self.running(work, sha, bug_report="yes", bug_outcome_reported="1",
                                               **bug_outcome.to_metadata(record, "conv-7")))
            with self.finishing(trusted, gitea) as m:
                self.assertTrue(scan.finalize_terminal_candidate(bead, "token"))
        self.assertNotIn(("POST", "/repos/o/r/issues/4/comments"), calls)
        self.assertIn(("PATCH", "/repos/o/r/issues/4"), calls)
        m.close.assert_called_once_with("fleet-9")

    def test_an_earlier_runs_record_is_not_acted_on(self):
        record = {"outcome": "not_reproducible", "reason": "No crash on main with the given input.",
                  "evidence": PROOF.strip(), "files": ["evidence.md"]}
        with tempfile.TemporaryDirectory() as root:
            trusted, work, sha = self.worker_files(root, outcome=None, proof=None)
            bead = self.running(work, sha, bug_report="yes", **bug_outcome.to_metadata(record, "conv-1"))
            with self.finishing(trusted) as m:
                scan.finalize_terminal_candidate(bead, "token")
        m.close.assert_not_called()
        m.requeue.assert_called_once()

    def assert_dropped_and_counted(self, m):
        m.close.assert_not_called()
        m.requeue.assert_called_once()
        self.assertFalse(self.written(m.set_metadata).get("bug_outcome"))

    def test_work_not_labelled_bug_cannot_close_itself(self):
        with tempfile.TemporaryDirectory() as root:
            trusted, work, sha = self.worker_files(root)
            with self.finishing(trusted) as m:
                scan.finalize_terminal_candidate(self.running(work, sha), "token")
            self.assertFalse(Path(work, bug_outcome.OUTCOME_FILE).exists())
        self.assert_dropped_and_counted(m)

    def test_an_outcome_without_the_reproduction_is_a_failed_attempt(self):
        for proof in (None, "ok\n"):
            with self.subTest(proof=proof), tempfile.TemporaryDirectory() as root:
                trusted, work, sha = self.worker_files(root, proof=proof)
                with self.finishing(trusted) as m:
                    scan.finalize_terminal_candidate(self.running(work, sha, bug_report="yes"), "token")
                self.assertFalse(Path(work, bug_outcome.OUTCOME_FILE).exists())
                self.assert_dropped_and_counted(m)

    def test_a_malformed_outcome_is_a_failed_attempt(self):
        with tempfile.TemporaryDirectory() as root:
            trusted, work, sha = self.worker_files(root, outcome={**OUTCOME, "outcome": "fixed"})
            with self.finishing(trusted) as m:
                scan.finalize_terminal_candidate(self.running(work, sha, bug_report="yes"), "token")
        self.assert_dropped_and_counted(m)

    def test_an_outcome_beside_code_changes_is_dropped_and_the_change_verified(self):
        with tempfile.TemporaryDirectory() as root:
            trusted, work, sha = self.worker_files(root, code={"app.py": "x = 1\n"})
            with self.finishing(trusted) as m:
                scan.finalize_terminal_candidate(self.running(work, sha, bug_report="yes"), "token")
            self.assertEqual(self.git(trusted, "diff", "--cached", "--name-only").split(), ["app.py"])
        m.close.assert_not_called()
        m.verify.assert_called_once()

    def test_a_tracked_outcome_file_is_project_content(self):
        with tempfile.TemporaryDirectory() as root:
            trusted, work, sha = self.worker_files(root, outcome=None,
                                                   tracked={bug_outcome.OUTCOME_FILE: json.dumps(OUTCOME)})
            with self.finishing(trusted) as m:
                scan.finalize_terminal_candidate(self.running(work, sha, bug_report="yes"), "token")
            self.assertTrue(Path(work, bug_outcome.OUTCOME_FILE).exists())
        self.assert_dropped_and_counted(m)

    def test_a_ci_repair_never_closes_on_an_outcome(self):
        with tempfile.TemporaryDirectory() as root:
            trusted, work, sha = self.worker_files(root)
            bead = self.running(work, sha, bug_report="yes", attempt_kind="ci",
                                **base.worker_metadata("ci_conversation_id", "conv-7"))
            with self.finishing(trusted) as m:
                scan.finalize_terminal_candidate(bead, "token")
            self.assertFalse(Path(work, bug_outcome.OUTCOME_FILE).exists())
        m.close.assert_not_called()


class ReconcileReplayTests(unittest.TestCase):
    """A scan cut off between the not-reproduced phase write and the mirror close."""

    def test_reconcile_finishes_the_close_without_counting_an_attempt(self):
        for source in (True, False):
            row = base.mirror(phase=scan.PHASE_NOT_REPRODUCED, bug_report="yes", bug_outcome_closed="1",
                              attempt_kind="normal", candidate_workspace="/w", candidate_branch="bead/vap-1",
                              **base.worker_metadata(conversation="conv-7"))
            if not source:
                row = FinalizeTests.issue_run(row)
            with self.subTest(source=source), \
                    patch.object(scan.beads, "list_all", return_value=[row]), \
                    patch.object(scan.isolation, "terminal_status", return_value="FINISHED"), \
                    patch.object(scan, "gitea") as gitea, \
                    patch.object(scan, "stop_and_revoke"), \
                    patch.object(scan, "finalize_terminal_candidate") as finalize, \
                    patch.object(scan.beads, "set_metadata") as set_metadata, \
                    patch.object(scan.beads, "reopen") as reopen, \
                    patch.object(scan.beads, "close") as close, \
                    patch("builtins.print"):
                scan.reconcile("token")
            close.assert_called_once_with("fleet-9")
            reopen.assert_not_called()
            finalize.assert_not_called()
            gitea.assert_not_called()
            self.assertFalse([c for c in set_metadata.call_args_list
                              if any(k.startswith("attempts_") for k in c.kwargs)])


class IgnoredFileTests(unittest.TestCase):
    """An outcome file the repository ignores never reaches the candidate, but is still the worker's."""

    finalizing = base.ProjectRunFlagTests.finalizing
    written = staticmethod(base.ProjectRunFlagTests.written)
    checkouts = base.ProjectRunFlagTests.checkouts
    git = staticmethod(base.ProjectRunFlagTests.git)
    running = staticmethod(base.ProjectRunFlagTests.running)

    def setUp(self):
        base.AgentPinTests.setUp(self)

    def controller_clone(self, root):
        """Checkouts with the controller's clone where finalize puts it: beside the worker's."""
        trusted, work, sha = self.checkouts(root, {".gitignore": ".fleet-*\n"}, {})
        return trusted.rename(Path(root, "work-controller")), work, sha

    def test_a_gitignored_outcome_is_still_read(self):
        with tempfile.TemporaryDirectory() as root:
            trusted, work, sha = self.controller_clone(root)
            for place in (trusted, work):
                Path(place, bug_outcome.OUTCOME_FILE).write_text(json.dumps(OUTCOME))
            Path(work, ".fleet-evidence").mkdir()
            Path(work, ".fleet-evidence", "evidence.md").write_text(PROOF)
            with self.finalizing(trusted) as m, patch.object(scan.beads, "close") as close:
                scan.finalize_terminal_candidate(self.running(work, sha, bug_report="yes"), "token")
            self.assertFalse(Path(work, bug_outcome.OUTCOME_FILE).exists())
            self.assertFalse(Path(trusted, bug_outcome.OUTCOME_FILE).exists())
        close.assert_called_once_with("fleet-9")
        m.requeue.assert_not_called()
        self.assertEqual(self.written(m.set_metadata)["bug_outcome"], "already_fixed")

    def test_a_gitignored_outcome_on_work_not_labelled_bug_is_removed_and_counted(self):
        with tempfile.TemporaryDirectory() as root:
            trusted, work, sha = self.controller_clone(root)
            for place in (trusted, work):
                Path(place, bug_outcome.OUTCOME_FILE).write_text(json.dumps(OUTCOME))
            with self.finalizing(trusted) as m, patch.object(scan.beads, "close") as close:
                scan.finalize_terminal_candidate(self.running(work, sha), "token")
            self.assertFalse(Path(work, bug_outcome.OUTCOME_FILE).exists())
        close.assert_not_called()
        m.requeue.assert_called_once()


class ProjectionTests(unittest.TestCase):
    RECORD = {"outcome": "not_reproducible", "reason": "No crash on main with the given input.",
              "evidence": PROOF.strip(), "files": ["evidence.md"]}

    def row(self, **extra):
        return base.mirror(status="closed", bug_report="yes", bug_outcome_closed="1",
                           **bug_outcome.to_metadata(self.RECORD, "conv-7"), **extra)

    def test_the_source_bead_is_noted_labelled_and_closed(self):
        server, set_metadata, _, _ = base.BeadStatusTests.project(self, [self.row()])
        names = [c[0] for c in server.method_calls if c[0] in ("note", "add_labels", "close", "release")]
        self.assertEqual(names, ["note", "add_labels", "close"])
        self.assertIn("python -m app", server.note.call_args.args[2])
        server.add_labels.assert_called_once_with("vap", "vap-1", [bug_outcome.LABEL])
        self.assertTrue(server.close.call_args.args[2].startswith("Not reproducible: No crash"))
        set_metadata.assert_any_call("fleet-9", bead_closed=1)

    def test_assumptions_of_a_closed_bug_are_noted_without_the_assumed_label(self):
        server, _, _, _ = base.BeadStatusTests.project(self, [self.row(bead_assumptions="Used argparse.")])
        notes = [c.args[2] for c in server.note.call_args_list]
        self.assertIn("Used argparse.", notes[0])
        self.assertNotIn("went ahead", notes[0])
        labels = [label for c in server.add_labels.call_args_list for label in c.args[2]]
        self.assertNotIn(scan.ASSUMED_LABEL, labels)

    def test_a_settled_close_is_not_written_twice(self):
        server, _, _, _ = base.BeadStatusTests.project(self, [self.row(bead_closed=1)])
        server.close.assert_not_called()
        server.note.assert_not_called()

    def test_the_label_does_not_keep_a_reopened_bead_from_the_fleet(self):
        self.assertNotIn(bug_outcome.LABEL, scan.server_beads.EXCLUDED_LABELS)

    def test_its_wip_refs_are_cleaned(self):
        self.assertTrue(scan.bead_work_over(self.row()["metadata"]))
        self.assertFalse(scan.bead_work_over(base.mirror(bug_report="yes")["metadata"]))


class IntakeAndPromptTests(unittest.TestCase):
    SETTINGS = {"verify_command": "python -m pytest -q", "integration_branch": "integration",
                "beads": {"database": "vap"}, "e2e_command": "make e2e"}

    def test_a_bug_bead_is_marked_at_intake(self):
        for claimed, expected in (({"labels": ["bug"]}, "yes"), ({"issue_type": "bug"}, "yes"),
                                  ({"labels": ["size:l"]}, "")):
            with self.subTest(claimed=claimed), \
                    patch.object(scan.beads, "create", return_value="fleet-9") as create, \
                    patch("builtins.print"):
                scan.queue_repo_bead("o/r", "vap", {"id": "vap-1", "title": "Fix X", **claimed}, "local", {})
            self.assertEqual(create.call_args.kwargs["metadata"]["bug_report"], expected)

    def test_a_requeued_bead_starts_without_the_old_outcome(self):
        old = base.mirror(status="closed", bug_outcome="already_fixed", bug_outcome_closed="1", bead_closed=1)
        with patch.object(scan.beads, "reopen_closed"), patch.object(scan.beads, "set_labels"), \
                patch.object(scan.beads, "set_description"), \
                patch.object(scan.beads, "set_metadata") as set_metadata, patch("builtins.print"):
            scan.queue_repo_bead("o/r", "vap", {"id": "vap-1", "title": "Fix X", "labels": ["bug"]}, "local",
                                 {"bead-o/r#vap-1": old})
        written = set_metadata.call_args.kwargs
        for key in bug_outcome.CLEARED:
            self.assertEqual(written[key], "")
        self.assertEqual(written["bug_report"], "yes")

    def spawn(self, issue, bead=None):
        with patch.object(scan, "project_settings", return_value=self.SETTINGS), \
                patch.object(scan, "repository_memories", return_value=""), \
                patch.object(scan, "prepare_worker_workspace", return_value=(None, "base")), \
                patch.object(scan, "start_isolated", return_value=base.worker()) as start:
            scan.spawn("o/r", issue, "bot", "token", False, base="integration", tier="local", used={},
                       bead=bead)
        return start.call_args.args[1]

    def test_issue_and_bead_workers_are_told_to_try_what_they_built(self):
        from fleet import try_it
        for issue, bead in (({"number": 4, "title": "t", "body": "b"}, None),
                            ({"number": None, "bead": "vap-1", "title": "t", "body": "b"}, base.mirror())):
            prompt = self.spawn(issue, bead)
            self.assertIn(f"{scan.ISOLATED_WORKDIR}/{try_it.NOTE_PATH}", prompt)
            self.assertIn("Find how to start the program", prompt)

    def test_a_bug_issue_is_told_to_reproduce_first(self):
        prompt = self.spawn({"number": 4, "title": "t", "body": "b", "labels": [{"name": "bug"}]})
        self.assertIn(f"{scan.ISOLATED_WORKDIR}/{bug_outcome.OUTCOME_FILE}", prompt)
        self.assertIn("make e2e", prompt)

    def test_the_bug_step_overrides_step_3(self):
        """Step 3 asks for a failing test and a production edit within 20 actions;
        a bug that does not reproduce must change nothing, so the bug step wins."""
        for issue, bead in (({"number": 4, "title": "t", "body": "b", "labels": [{"name": "bug"}]}, None),
                            ({"number": None, "bead": "vap-1", "title": "t", "body": "b"},
                             base.mirror(bug_report="yes"))):
            prompt = self.spawn(issue, bead)
            self.assertIn("\n3. Keep this issue's requested deliverable", prompt)
            self.assertIn(bug_outcome.OVERRIDE, prompt)
            self.assertGreater(prompt.index(bug_outcome.OVERRIDE), prompt.index("\n3. Keep this issue's"))

    def test_a_bug_bead_is_told_to_reproduce_first(self):
        prompt = self.spawn({"number": None, "bead": "vap-1", "title": "t", "body": "b"},
                            base.mirror(bug_report="yes"))
        self.assertIn(bug_outcome.OUTCOME_FILE, prompt)

    def test_other_work_is_not(self):
        self.assertNotIn(bug_outcome.OUTCOME_FILE,
                         self.spawn({"number": 4, "title": "t", "body": "b", "labels": [{"name": "feature"}]}))
        self.assertNotIn(bug_outcome.OUTCOME_FILE,
                         self.spawn({"number": None, "bead": "vap-1", "title": "t", "body": "b"}, base.mirror()))


class DispatchTests(unittest.TestCase):
    """An issue's bug label is read from the live issue at launch and kept on its mirror."""

    REPO = base.IssueSnapshotTests.REPO
    BOT = base.IssueSnapshotTests.BOT
    setUp = base.IssueSnapshotTests.setUp
    fake_gitea = base.IssueSnapshotTests.fake_gitea
    bead = base.IssueSnapshotTests.bead
    dispatch = base.IssueSnapshotTests.dispatch
    metadata_written = base.IssueSnapshotTests.metadata_written

    def test_a_bug_issue_is_marked_at_launch(self):
        self.live["labels"] = [{"name": "bug"}]
        self.assertEqual(self.dispatch(self.bead()), 1)
        self.assertEqual(self.metadata_written()["bug_report"], "yes")

    def test_other_issues_are_not(self):
        self.assertEqual(self.dispatch(self.bead()), 1)
        self.assertEqual(self.metadata_written()["bug_report"], "")


class ReopenedIssueTests(unittest.TestCase):
    """An issue the fleet closed as not reproduced and its owner reopened runs again (vap-zzhl)."""

    REPO = "o/r"
    BOT = "fleet-bot"

    def setUp(self):
        base.AgentPinTests.setUp(self)

    def bead(self, **metadata):
        return {"id": "fleet-1", "status": "closed", "labels": ["tier:local"],
                "metadata": {"repo": self.REPO, "issue": 4, "phase": scan.PHASE_NOT_REPRODUCED,
                             "bug_outcome_closed": "1", "bug_outcome": "already_fixed",
                             "bug_outcome_reported": "1", scan.attempts_key("local"): 2, **metadata}}

    def issue(self, labelled=True):
        labels = [{"id": 1, "name": "agent"}, {"id": 2, "name": "bug"}]
        if labelled:
            labels.append({"id": 31, "name": bug_outcome.LABEL})
        return {"number": 4, "title": "t", "body": "b", "labels": labels,
                "updated_at": "2026-11-01T10:00:00Z"}

    @staticmethod
    def reopened(by, event=41):
        return [{"id": 40, "type": "close", "user": {"login": "fleet-bot"}},
                {"id": event, "type": "reopen", "user": {"login": by}}]

    def gate(self, bead, timeline, issue=None):
        calls = []
        effects = unittest.mock.MagicMock()
        effects.gitea.side_effect = lambda path, token, method="GET", payload=None: calls.append(
            (method, path)) or {}
        timeline_mock = (unittest.mock.MagicMock(side_effect=timeline) if isinstance(timeline, Exception)
                         else unittest.mock.MagicMock(return_value=timeline))
        existing = {f"gitea-{self.REPO}#4": bead}
        with patch.object(scan, "gitea", effects.gitea), \
                patch.object(scan, "issue_timeline", timeline_mock), \
                patch.object(scan, "owner_is_user", return_value=True), \
                patch.object(scan, "FLEET_SETTINGS", None), \
                patch.object(scan.beads, "reopen_closed", effects.reopen_closed), \
                patch.object(scan.beads, "set_metadata", effects.set_metadata), \
                patch("builtins.print") as printed:
            kept = scan.trusted_new_issues(self.REPO, [issue or self.issue()], existing, self.BOT, "token")
        self.assertEqual([item["number"] for item in kept], [4])
        self.printed = " ".join(str(c.args[0]) for c in printed.call_args_list)
        self.timeline = timeline_mock
        return effects, calls

    def test_an_owner_reopen_requeues_the_bead_from_the_start(self):
        bead = self.bead()
        effects, calls = self.gate(bead, self.reopened("o"))
        self.assertEqual(calls, [("DELETE", "/repos/o/r/issues/4/labels/31")])
        names = [name for name, *_ in effects.mock_calls]
        self.assertEqual(names, ["gitea", "set_metadata", "reopen_closed", "set_metadata"])
        first = effects.set_metadata.call_args_list[0].kwargs
        self.assertEqual(first["phase"], "queued")
        self.assertIn("phase_started_at", first)  # set through set_phase
        self.assertEqual(first[scan.attempts_key("local")], 0)
        self.assertEqual(first["bug_outcome"], "")
        self.assertEqual(first["bug_outcome_reported"], "")
        # Kept until the bead is open, so a failure part way is retried next scan.
        self.assertNotIn("bug_outcome_closed", first)
        self.assertEqual(effects.set_metadata.call_args_list[1].kwargs, {"bug_outcome_closed": ""})
        effects.reopen_closed.assert_called_once_with("fleet-1")
        self.assertEqual(bead["status"], "open")
        self.assertIn("reopened", self.printed)

    def test_a_bead_already_reopened_only_loses_the_flag(self):
        """The last write failed after the reopen and the bead may be running:
        it must not be reset again."""
        bead = self.bead(phase="running", **{scan.attempts_key("local"): 1})
        bead["status"] = "in_progress"
        effects, calls = self.gate(bead, self.reopened("o"))
        self.timeline.assert_not_called()
        self.assertEqual(calls, [])
        effects.reopen_closed.assert_not_called()
        self.assertEqual([c.kwargs for c in effects.set_metadata.call_args_list], [{"bug_outcome_closed": ""}])

    def test_a_reset_bead_whose_reopen_failed_is_reopened(self):
        bead = self.bead(phase="queued", **{scan.attempts_key("local"): 0})
        effects, calls = self.gate(bead, self.reopened("o"))
        self.timeline.assert_not_called()
        effects.reopen_closed.assert_called_once_with("fleet-1")
        self.assertEqual([c.kwargs for c in effects.set_metadata.call_args_list], [{"bug_outcome_closed": ""}])

    def test_an_untrusted_reopen_is_judged_once_until_the_issue_changes(self):
        bead = self.bead()
        effects, _ = self.gate(bead, self.reopened("mallory"))
        effects.set_metadata.assert_called_once_with(
            "fleet-1", **{scan.BUG_REOPEN_JUDGED_KEY: "2026-11-01T10:00:00Z"})
        bead["metadata"][scan.BUG_REOPEN_JUDGED_KEY] = "2026-11-01T10:00:00Z"
        effects, _ = self.gate(bead, self.reopened("mallory"))
        self.timeline.assert_not_called()
        effects.set_metadata.assert_not_called()
        self.assertEqual(self.printed, "")
        # The owner reopens it again later: the issue changed, so it is read.
        issue = {**self.issue(), "updated_at": "2026-11-02T09:00:00Z"}
        effects, _ = self.gate(bead, self.reopened("o", event=45), issue)
        effects.reopen_closed.assert_called_once_with("fleet-1")

    def test_a_reopen_by_the_bot_requeues(self):
        effects, _ = self.gate(self.bead(), self.reopened(self.BOT))
        effects.reopen_closed.assert_called_once_with("fleet-1")

    def test_a_reopen_by_anyone_else_leaves_it_closed(self):
        bead = self.bead()
        effects, calls = self.gate(bead, self.reopened("mallory"))
        self.assertEqual(calls, [])
        effects.reopen_closed.assert_not_called()
        self.assertEqual([c.kwargs for c in effects.set_metadata.call_args_list],
                         [{scan.BUG_REOPEN_JUDGED_KEY: "2026-11-01T10:00:00Z"}])
        self.assertEqual(bead["status"], "closed")
        self.assertIn("mallory", self.printed)

    def test_an_unreadable_timeline_leaves_it_closed(self):
        effects, calls = self.gate(self.bead(), OSError("gitea down"))
        self.assertEqual(calls, [])
        effects.reopen_closed.assert_not_called()
        effects.set_metadata.assert_not_called()  # not remembered: retried next scan

    def test_without_the_label_on_the_issue_nothing_is_deleted(self):
        effects, calls = self.gate(self.bead(), self.reopened("o"), self.issue(labelled=False))
        self.assertEqual(calls, [])
        effects.reopen_closed.assert_called_once_with("fleet-1")

    def test_a_bead_closed_for_another_reason_is_left_alone(self):
        bead = self.bead(bug_outcome_closed="", completion_pr="https://git.example/o/r/pulls/9")
        effects, calls = self.gate(bead, self.reopened("o"))
        self.timeline.assert_not_called()
        effects.reopen_closed.assert_not_called()
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
