"""Tests for the one-way projection of Gitea issues into Beads."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))

from fleet import sync
from real_bd import native_bd

REAL_BD = native_bd()


def issue(number, title="t", body="b", state="open"):
    return {"number": number, "title": title, "body": body, "state": state}


class SyncRepoTests(unittest.TestCase):
    def setUp(self):
        self.created = []
        self.closed = []
        self.deps = []
        self.removed = []

        self.patches = [
            patch("fleet.sync.beads.dep_remove", side_effect=lambda a, b: self.removed.append((a, b))),
            patch("fleet.sync.beads.create", side_effect=self._create),
            patch("fleet.sync.beads.close", side_effect=self.closed.append),
            patch("fleet.sync.beads.dep_add", side_effect=lambda a, b: self.deps.append((a, b))),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def _create(self, title, *, body, external_ref, metadata, labels=None):
        self.created.append(external_ref)
        return f"bead-for-{external_ref}"

    def test_new_issue_becomes_a_bead_keyed_by_external_ref(self):
        sync.sync_repo("o/r", [issue(1)], existing={})

        self.assertEqual(self.created, ["gitea-o/r#1"])

    def test_existing_issue_is_not_created_twice(self):
        existing = {"gitea-o/r#1": {"id": "bead-1", "status": "open"}}

        sync.sync_repo("o/r", [issue(1)], existing=existing)

        self.assertEqual(self.created, [])

    def test_closed_bead_is_never_recreated_from_a_still_open_gitea_issue(self):
        # A bead closes when its PR merges into integration, which does not close
        # the Gitea issue. Recreating it here would resurrect finished work.
        existing = {"gitea-o/r#1": {"id": "bead-1", "status": "closed"}}

        sync.sync_repo("o/r", [issue(1)], existing=existing)

        self.assertEqual(self.created, [])


class IssueSnapshotTests(unittest.TestCase):
    """A bead keeps the issue text a trusted label approved; launch runs that,
    never a later edit (vap-s9iz)."""

    def test_a_new_bead_records_the_text_it_trusted_and_its_digest(self):
        trusted = {**issue(1, title="Add X", body="Do X."), "trusted_label_event": 42}
        with patch("fleet.sync.beads.create", return_value="bead-1") as create:
            sync.sync_repo("o/r", [trusted], existing={})
        args, kwargs = create.call_args
        self.assertEqual((args[0], kwargs["body"]), ("Add X", "Do X."))
        self.assertEqual(kwargs["metadata"], {
            "repo": "o/r", "issue": 1,
            sync.SNAPSHOT_KEY: sync.snapshot_digest("Add X", "Do X."),
            sync.SNAPSHOT_EVENT_KEY: 42})

    def test_the_digest_covers_title_and_body_separately(self):
        self.assertEqual(sync.snapshot_digest("a", None), sync.snapshot_digest("a", ""))
        self.assertNotEqual(sync.snapshot_digest("ab", "c"), sync.snapshot_digest("a", "bc"))
        self.assertNotEqual(sync.snapshot_digest("a", "b"), sync.snapshot_digest("a", "b "))
        self.assertNotEqual(sync.snapshot_digest("a", "b"), sync.snapshot_digest("a", "b\r\n"))
        # Gitea and bd update both trim titles; only the title is normalised.
        self.assertEqual(sync.snapshot_digest(" a ", "b"), sync.snapshot_digest("a", "b"))

    def test_a_resnapshot_replaces_the_text_then_releases_the_hold(self):
        calls = []
        with patch("fleet.sync.beads.set_text",
                   side_effect=lambda *a, **k: calls.append(("set_text", a, k))), \
                patch("fleet.sync.beads.remove_label",
                      side_effect=lambda *a: calls.append(("remove_label", a, {}))):
            sync.resnapshot("bead-1", issue(1, title="Add Y", body="Do Y."), 77)
        self.assertEqual(calls, [
            ("set_text", ("bead-1", "Add Y", "Do Y."),
             {sync.SNAPSHOT_KEY: sync.snapshot_digest("Add Y", "Do Y."),
              sync.SNAPSHOT_EVENT_KEY: 77, sync.HOLD_REASON_KEY: "", sync.HOLD_FLOOR_KEY: ""}),
            # Last, so a failure part way leaves the bead held, not launchable.
            ("remove_label", ("bead-1", sync.EDITED_LABEL), {}),
        ])


def use_temp_bd(test):
    """Point fleet.beads at a fresh bd workspace for the length of *test*."""
    temp = tempfile.TemporaryDirectory()
    test.addCleanup(temp.cleanup)
    db = Path(temp.name)
    subprocess.run(["git", "init", "-q", str(db)], check=True)
    subprocess.run([REAL_BD, "init", "--prefix", "t", "--non-interactive",
                    "--init-if-missing", "--stealth"], cwd=db, check=True,
                   capture_output=True, text=True)
    for name, value in (("BD_BIN", REAL_BD), ("DB_DIR", db)):
        patcher = patch.object(sync.beads, name, value)
        patcher.start()
        test.addCleanup(patcher.stop)


@unittest.skipUnless(REAL_BD and shutil.which("git"), "real bd and git required")
class RealLinkBlockersTests(unittest.TestCase):
    """The skip in _link_one reads bd list's own row shape, so check it on bd."""

    def setUp(self):
        use_temp_bd(self)
        self.ids = sync.sync_repo("o/r", [issue(1), issue(2), issue(3)], existing={})
        self.found = {sync.external_ref("o/r", 2): [("o/r", 1, "open"), ("o/r", 3, "open")]}

    def link(self):
        """Run link_blockers on a fresh listing; return the dep adds it made."""
        existing = sync.beads.index_by_external_ref()
        with patch.object(sync.beads, "dep_add", wraps=sync.beads.dep_add) as dep_add:
            sync.link_blockers(["o/r"], self.ids, self.found, existing)
        return [c.args for c in dep_add.call_args_list]

    def blockers_of(self, ref):
        row = sync.beads.index_by_external_ref()[ref]
        return sorted(d["depends_on_id"] for d in row.get("dependencies") or []
                      if d["type"] == "blocks")

    def test_links_are_added_once_and_then_left_alone(self):
        ref = sync.external_ref("o/r", 2)
        first, third = self.ids[sync.external_ref("o/r", 1)], self.ids[sync.external_ref("o/r", 3)]

        self.assertEqual(sorted(self.link()), sorted([(self.ids[ref], first),
                                                      (self.ids[ref], third)]))
        self.assertEqual(self.link(), [])
        self.assertEqual(self.blockers_of(ref), sorted([first, third]))

    def test_a_link_removed_outside_the_sync_is_added_back(self):
        ref = sync.external_ref("o/r", 2)
        first = self.ids[sync.external_ref("o/r", 1)]
        self.link()
        sync.beads.dep_remove(self.ids[ref], first)

        self.assertEqual(self.link(), [(self.ids[ref], first)])
        self.assertIn(first, self.blockers_of(ref))


@unittest.skipUnless(REAL_BD and shutil.which("git"), "real bd and git required")
class SnapshotRoundTripTests(unittest.TestCase):
    """The digest is taken over Gitea's text and checked against what bd gives
    back, so bd must store title and description byte for byte."""

    TEXTS = [
        ("CRLF body", "line one\r\nline two  \r\n\r\n"),
        ("  padded title  ", "trailing spaces   \n\n\n"),
        ("ünïcode ✓ 標題", "émoji 🚀 and\ttabs\r\n"),
        ("empty body", ""),
        ("none body", None),
        ("-leading dash", "-d looks like a flag\n"),
    ]

    def setUp(self):
        use_temp_bd(self)

    def test_projected_text_reads_back_with_the_digest_it_was_given(self):
        issues = [{"number": n, "title": title, "body": body}
                  for n, (title, body) in enumerate(self.TEXTS, 1)]
        sync.sync_repo("o/r", issues, existing={})
        index = sync.beads.index_by_external_ref()
        for n, (title, body) in enumerate(self.TEXTS, 1):
            bead = index[sync.external_ref("o/r", n)]
            with self.subTest(title=title):
                self.assertEqual(bead.get("title"), title)
                self.assertEqual(bead.get("description") or "", body or "")
                self.assertEqual(bead["metadata"][sync.SNAPSHOT_KEY],
                                 sync.snapshot_digest(bead.get("title"), bead.get("description")))

    def test_a_resnapshot_reads_back_with_its_digest(self):
        bead_id = sync.sync_repo("o/r", [issue(1, title="Old", body="old")], existing={})[
            sync.external_ref("o/r", 1)]
        sync.beads.add_label(bead_id, sync.EDITED_LABEL)
        for title, body in self.TEXTS:
            with self.subTest(title=title):
                sync.resnapshot(bead_id, {"title": title, "body": body}, 9)
                sync.beads.add_label(bead_id, sync.EDITED_LABEL)
                bead = sync.beads.index_by_external_ref()[sync.external_ref("o/r", 1)]
                # bd update trims the title, which the digest also ignores.
                self.assertEqual((bead.get("title"), bead.get("description") or ""),
                                 (title.strip(), body or ""))
                self.assertEqual(bead["metadata"][sync.SNAPSHOT_KEY],
                                 sync.snapshot_digest(bead.get("title"), bead.get("description")))


class LinkBlockersTests(unittest.TestCase):
    """Dependencies are linked after every repository has synced, so a blocker in
    one repository can hold back an issue in another."""

    def setUp(self):
        self.deps = []
        self.removed = []
        self.added = []
        self.unlabelled = []
        self.metadata = []
        self.patches = [
            patch("fleet.sync.beads.set_metadata",
                  side_effect=lambda i, **f: self.metadata.append((i, f))),
            patch("fleet.sync.beads.dep_add", side_effect=lambda a, b: self.deps.append((a, b))),
            patch("fleet.sync.beads.dep_remove", side_effect=lambda a, b: self.removed.append((a, b))),
            patch("fleet.sync.beads.add_label", side_effect=lambda i, l: self.added.append((i, l))),
            patch("fleet.sync.beads.remove_label",
                  side_effect=lambda i, l: self.unlabelled.append((i, l))),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_a_same_repo_dependency_is_mirrored_as_a_beads_link(self):
        ids = {"gitea-o/r#1": "b1", "gitea-o/r#2": "b2"}

        sync.link_blockers(["o/r"], ids, {"gitea-o/r#2": [("o/r", 1, "open")]}, existing={})

        self.assertEqual(self.deps, [("b2", "b1")])

    def test_a_blocker_in_another_repository_is_linked_to_that_repositorys_bead(self):
        ids = {"gitea-o/a#1": "a1", "gitea-o/b#1": "b1", "gitea-o/b#5": "b5"}

        sync.link_blockers(["o/a", "o/b"], ids, {"gitea-o/b#1": [("o/a", 1, "open")]},
                           existing={})

        # Not o/b#1 or o/b#5: the blocker's own repository decides which bead.
        self.assertEqual(self.deps, [("b1", "a1")])
        # Recorded, so a later scan may remove it once Gitea drops it.
        self.assertEqual(self.metadata, [("b1", {sync.CROSS_REPO_KEY: "a1"})])

    def test_a_same_repo_link_is_not_recorded(self):
        ids = {"gitea-o/r#1": "b1", "gitea-o/r#2": "b2"}

        sync.link_blockers(["o/r"], ids, {"gitea-o/r#2": [("o/r", 1, "open")]}, existing={})

        self.assertEqual(self.metadata, [])

    def test_a_blocker_named_in_other_casing_links_the_enrolled_repositorys_bead(self):
        ids = {"gitea-o/a#1": "a1", "gitea-o/b#1": "b1"}

        sync.link_blockers(["o/a", "o/b"], ids, {"gitea-o/b#1": [("O/A", 1, "open")]},
                           existing={})

        self.assertEqual((self.deps, self.added), ([("b1", "a1")], []))

    def test_an_open_blocker_the_fleet_does_not_track_marks_the_bead_waiting(self):
        ids = {"gitea-o/b#1": "b1"}

        sync.link_blockers(["o/b"], ids, {"gitea-o/b#1": [("o/human", 3, "open")]}, existing={})

        self.assertEqual(self.deps, [])
        self.assertEqual(self.added, [("b1", sync.WAITING_LABEL)])

    def test_a_closed_untracked_blocker_does_not_hold_the_bead(self):
        ids = {"gitea-o/b#1": "b1"}

        sync.link_blockers(["o/b"], ids, {"gitea-o/b#1": [("o/human", 3, "closed")]},
                           existing={})

        self.assertEqual((self.deps, self.added), ([], []))

    def test_the_waiting_label_is_cleared_once_the_untracked_blocker_closes(self):
        ids = {"gitea-o/b#1": "b1"}
        existing = {"gitea-o/b#1": {"id": "b1", "labels": ["tier:local", sync.WAITING_LABEL]}}

        sync.link_blockers(["o/b"], ids, {"gitea-o/b#1": [("o/human", 3, "closed")]},
                           existing=existing)

        self.assertEqual(self.unlabelled, [("b1", sync.WAITING_LABEL)])

    def test_an_already_waiting_bead_is_not_relabelled(self):
        ids = {"gitea-o/b#1": "b1"}
        existing = {"gitea-o/b#1": {"id": "b1", "labels": [sync.WAITING_LABEL]}}

        sync.link_blockers(["o/b"], ids, {"gitea-o/b#1": [("o/human", 3, "open")]},
                           existing=existing)

        self.assertEqual((self.added, self.unlabelled), ([], []))

    def _linked(self, *targets):
        deps = [{"issue_id": "bead-2", "depends_on_id": t, "type": "blocks"} for t in targets]
        return {"gitea-o/r#1": {"id": "bead-1", "status": "open"},
                "gitea-o/r#2": {"id": "bead-2", "status": "open", "dependencies": deps},
                "gitea-o/r#3": {"id": "bead-3", "status": "open"},
                "gitea-o/a#1": {"id": "bead-a", "status": "open"},
                "gitea-other/r#1": {"id": "bead-x", "status": "open"},
                "bead-o/r#t-1": {"id": "bead-local", "status": "open"}}

    def _ids(self, existing):
        return {ref: bead["id"] for ref, bead in existing.items() if ref.startswith("gitea-o/")}

    def test_an_existing_link_is_not_added_again(self):
        # Every dep add is a Dolt write, and any write makes the scanner list
        # the fleet again (vap-nbzp), so a link already there is left alone.
        existing = self._linked("bead-1")

        sync.link_blockers(["o/r", "o/a"], self._ids(existing),
                           {"gitea-o/r#2": [("o/r", 1, "open"), ("o/r", 3, "open")]},
                           existing=existing)

        self.assertEqual((self.deps, self.removed), ([("bead-2", "bead-3")], []))

    def test_a_link_of_another_type_does_not_count_as_the_blocking_link(self):
        existing = self._linked()
        existing["gitea-o/r#2"]["dependencies"] = [
            {"issue_id": "bead-2", "depends_on_id": "bead-1", "type": "related"}]

        sync.link_blockers(["o/r", "o/a"], self._ids(existing),
                           {"gitea-o/r#2": [("o/r", 1, "open")]}, existing=existing)

        self.assertEqual(self.deps, [("bead-2", "bead-1")])

    def test_a_row_without_dependencies_still_gets_its_link(self):
        # bd list leaves the key out for a bead with no dependencies.
        existing = self._linked()
        del existing["gitea-o/r#2"]["dependencies"]

        sync.link_blockers(["o/r", "o/a"], self._ids(existing),
                           {"gitea-o/r#2": [("o/r", 1, "open")]}, existing=existing)

        self.assertEqual(self.deps, [("bead-2", "bead-1")])

    def test_a_row_for_another_bead_does_not_suppress_the_link(self):
        # Only the known row's own links say what bead_id already has.
        existing = self._linked("bead-1")
        ids = self._ids(existing)
        ids["gitea-o/r#2"] = "bead-2-new"

        sync.link_blockers(["o/r", "o/a"], ids,
                           {"gitea-o/r#2": [("o/r", 1, "open")]}, existing=existing)

        self.assertIn(("bead-2-new", "bead-1"), self.deps)

    def test_a_dependency_deleted_in_gitea_is_removed_from_beads(self):
        existing = self._linked("bead-1", "bead-3")

        sync.link_blockers(["o/r", "o/a"], self._ids(existing),
                           {"gitea-o/r#2": [("o/r", 3, "open")]}, existing=existing)

        self.assertEqual(self.removed, [("bead-2", "bead-1")])

    def test_a_cross_repo_dependency_deleted_in_gitea_is_removed_from_beads(self):
        existing = self._linked("bead-a")
        existing["gitea-o/r#2"]["metadata"] = {sync.CROSS_REPO_KEY: "bead-a"}

        sync.link_blockers(["o/r", "o/a"], self._ids(existing), {}, existing=existing)

        self.assertEqual(self.removed, [("bead-2", "bead-a")])
        self.assertEqual(self.metadata, [("bead-2", {sync.CROSS_REPO_KEY: ""})])

    def test_a_hand_made_cross_repo_link_is_kept(self):
        # bd dep add by hand: an enrolled repo's bead, but not recorded by sync.
        existing = self._linked("bead-a")

        sync.link_blockers(["o/r", "o/a"], self._ids(existing), {}, existing=existing)

        self.assertEqual((self.removed, self.metadata), ([], []))

    def test_links_sync_did_not_make_are_left_alone(self):
        existing = self._linked("bead-x", "bead-local", "bead-unknown")

        sync.link_blockers(["o/r", "o/a"], self._ids(existing), {}, existing=existing)

        self.assertEqual(self.removed, [])

    def test_unreadable_blockers_leave_links_and_label_as_they_were(self):
        existing = self._linked("bead-1", "bead-a")
        existing["gitea-o/r#2"].update(labels=[sync.WAITING_LABEL],
                                       metadata={sync.CROSS_REPO_KEY: "bead-a"})

        sync.link_blockers(["o/r", "o/a"], self._ids(existing), {"gitea-o/r#2": None},
                           existing=existing)

        self.assertEqual((self.deps, self.removed, self.added, self.unlabelled, self.metadata),
                         ([], [], [], [], []))

    def test_a_new_bead_with_unreadable_blockers_is_held(self):
        sync.link_blockers(["o/r"], {"gitea-o/r#2": "b2"}, {"gitea-o/r#2": None}, existing={})

        self.assertEqual((self.deps, self.added), ([], [("b2", sync.WAITING_LABEL)]))

    def test_one_failing_bead_does_not_skip_the_rest(self):
        ids = {"gitea-o/r#1": "b1", "gitea-o/r#2": "b2"}
        found = {"gitea-o/r#1": [("o/human", 3, "open")], "gitea-o/r#2": [("o/human", 4, "open")]}

        def add_label(bead_id, label):
            if bead_id == "b1":
                raise RuntimeError("bd: locked")
            self.added.append((bead_id, label))

        with patch("fleet.sync.beads.add_label", side_effect=add_label), \
                patch("builtins.print") as printed:
            sync.link_blockers(["o/r"], ids, found, existing={})

        self.assertEqual(self.added, [("b2", sync.WAITING_LABEL)])
        self.assertIn("bd: locked", printed.call_args.args[0])


class DescopeTests(unittest.TestCase):
    def setUp(self):
        self.closed = []
        self.patches = [
            patch("fleet.sync.beads.create", return_value="bead-new"),
            patch("fleet.sync.beads.close", side_effect=self.closed.append),
            patch("fleet.sync.beads.dep_add"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_a_bead_whose_issue_left_scope_is_closed(self):
        existing = {"gitea-o/r#9": {"id": "bead-9", "status": "open"}}

        sync.sync_repo("o/r", [], existing=existing)

        self.assertEqual(self.closed, ["bead-9"])

    def test_an_already_closed_bead_is_not_closed_again(self):
        existing = {"gitea-o/r#9": {"id": "bead-9", "status": "closed"}}

        sync.sync_repo("o/r", [], existing=existing)

        self.assertEqual(self.closed, [])

    def test_another_repositorys_beads_are_untouched(self):
        existing = {"gitea-other/repo#1": {"id": "bead-x", "status": "open"}}

        sync.sync_repo("o/r", [], existing=existing)

        self.assertEqual(self.closed, [])


class TierLabelTests(unittest.TestCase):
    def setUp(self):
        self.created = []
        self.labelled = []
        self.patches = [
            patch("fleet.sync.beads.create", side_effect=self._create),
            patch("fleet.sync.beads.close"),
            patch("fleet.sync.beads.dep_add"),
            patch("fleet.sync.beads.set_labels",
                  side_effect=lambda i, l: self.labelled.append((i, l))),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_the_retired_small_tier_and_local_coder_both_map_to_local(self):
        with patch("builtins.print") as said:
            sync.sync_repo("o/r", [self._issue(1, ["agent", "tier:local-small"]),
                                   self._issue(2, ["agent", "tier:local-coder"])], existing={})

        self.assertEqual(self.created, [("gitea-o/r#1", ["tier:local"]), ("gitea-o/r#2", ["tier:local"])])
        said.assert_called_once_with("  o/r#1: tier:local-small is retired; tier:local instead")

    def test_a_bead_still_labelled_local_small_is_relabelled_local_even_after_attempts(self):
        """Nothing runs the retired tier, so the bead must not keep it (as with tier:claude)."""
        for issue_labels in (["agent", "tier:local-small"], ["agent"]):
            with self.subTest(issue_labels=issue_labels), patch("builtins.print") as said:
                self.labelled.clear()
                existing = {"gitea-o/r#1": {"id": "bead-1", "status": "in_progress",
                                            "labels": ["agent-stuck", "tier:local-small"],
                                            "metadata": {"attempts_local_small": 1}}}

                sync.sync_repo("o/r", [self._issue(1, issue_labels)], existing=existing)

                self.assertEqual(self.labelled, [("bead-1", ["agent-stuck", "tier:local"])])
                said.assert_called_once_with("  o/r#1: tier:local-small is retired; tier:local instead")

    def test_a_local_small_issue_whose_bead_is_already_local_is_left_alone(self):
        existing = {"gitea-o/r#1": {"id": "bead-1", "status": "open", "labels": ["tier:local"],
                                    "metadata": {}}}

        sync.sync_repo("o/r", [self._issue(1, ["agent", "tier:local-small"])], existing=existing)

        self.assertEqual(self.labelled, [])

    def _create(self, title, *, body, external_ref, metadata, labels=None):
        self.created.append((external_ref, labels))
        return "bead-new"

    def _issue(self, number, labels):
        return {"number": number, "title": "t", "body": "b", "state": "open",
                "labels": [{"name": n} for n in labels]}

    def test_a_new_bead_carries_the_issues_tier_label(self):
        sync.sync_repo("o/r", [self._issue(1, ["agent", "tier:frontier"])],
                       existing={})

        self.assertEqual(self.created, [("gitea-o/r#1", ["tier:frontier"])])

    def test_an_issue_without_a_tier_label_creates_an_unlabelled_bead(self):
        sync.sync_repo("o/r", [self._issue(1, ["agent"])], existing={})

        self.assertEqual(self.created, [("gitea-o/r#1", ["tier:local"])])

    def test_a_tier_label_added_later_reaches_an_existing_unlabelled_bead(self):
        existing = {"gitea-o/r#1": {"id": "bead-1", "status": "open", "labels": []}}

        sync.sync_repo("o/r", [self._issue(1, ["agent", "tier:claude"])],
                       existing=existing)

        self.assertEqual(self.labelled, [("bead-1", ["tier:frontier"])])

    def test_a_bead_escalation_has_already_moved_is_never_dragged_back(self):
        """Escalation owns the tier once it has set one. Re-reading Gitea every
        scan would undo every escalation on the next pass."""
        existing = {"gitea-o/r#1": {"id": "bead-1", "status": "open",
                                    "labels": ["tier:frontier"],
                                    "metadata": {"attempts_local": 2}}}

        sync.sync_repo("o/r", [self._issue(1, ["agent", "tier:local"])],
                       existing=existing)

        self.assertEqual(self.labelled, [])

    def test_a_tier_label_added_after_sync_is_adopted_while_the_bead_has_no_attempts(self):
        existing = {"gitea-o/r#1": {"id": "bead-1", "status": "open", "labels": ["tier:local"],
                                    "metadata": {"repo": "o/r", "issue": 1}}}

        sync.sync_repo("o/r", [self._issue(1, ["agent", "tier:frontier"])],
                       existing=existing)

        self.assertEqual(self.labelled, [("bead-1", ["tier:frontier"])])

    def test_a_late_tier_label_is_ignored_once_the_bead_has_any_attempt(self):
        existing = {"gitea-o/r#1": {"id": "bead-1", "status": "open", "labels": ["tier:local"],
                                    "metadata": {"attempts_local": 1}}}

        sync.sync_repo("o/r", [self._issue(1, ["agent", "tier:frontier"])],
                       existing=existing)

        self.assertEqual(self.labelled, [])

    def test_an_attempt_at_another_tier_also_protects_the_bead(self):
        existing = {"gitea-o/r#1": {"id": "bead-1", "status": "open", "labels": ["tier:frontier"],
                                    "metadata": {"attempts_local_small": 2}}}

        sync.sync_repo("o/r", [self._issue(1, ["agent", "tier:local"])],
                       existing=existing)

        self.assertEqual(self.labelled, [])

    def test_an_unchanged_declared_tier_is_not_rewritten(self):
        existing = {"gitea-o/r#1": {"id": "bead-1", "status": "open", "labels": ["tier:frontier"],
                                    "metadata": {}}}

        sync.sync_repo("o/r", [self._issue(1, ["agent", "tier:frontier"])],
                       existing=existing)

        self.assertEqual(self.labelled, [])

    def test_a_late_tier_label_keeps_the_beads_other_labels(self):
        existing = {"gitea-o/r#1": {"id": "bead-1", "status": "open",
                                    "labels": ["agent-stuck", "tier:local"], "metadata": {}}}

        sync.sync_repo("o/r", [self._issue(1, ["agent", "tier:frontier"])],
                       existing=existing)

        self.assertEqual(self.labelled, [("bead-1", ["agent-stuck", "tier:frontier"])])

    def test_a_bead_in_flight_is_not_relabelled_even_without_attempts(self):
        for extra in ({"status": "in_progress"}, {"status": "open", "assignee": "fleet"}):
            with self.subTest(extra=extra):
                self.labelled.clear()
                existing = {"gitea-o/r#1": {"id": "bead-1", "status": "open", "labels": ["tier:local"],
                                            "metadata": {}, **extra}}

                sync.sync_repo("o/r", [self._issue(1, ["agent", "tier:frontier"])],
                               existing=existing)

                self.assertEqual(self.labelled, [])


if __name__ == "__main__":
    unittest.main()
