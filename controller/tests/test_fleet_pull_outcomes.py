"""The scanner's half of the track record (vap-ec0r.6): closed fleet pull requests reported to Vapula."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import urlsplit

from fleet import pull_outcomes, vapula_client
from vapula import config, server
from vapula.config import Config, Contact
from vapula.gitea import WORKER_EVIDENCE_START
from vapula.store import Store
from test_vapula_jobapi import TOKEN, client

BOT = "vapula-bot"


def pull(number, *, merged=True, head="f1", user=BOT, labels=("risk:low",), body="", **extra):
    return {"number": number, "state": "closed", "merged": merged, "user": {"login": user},
            "head": {"ref": f"fix/issue-{number}", "sha": head}, "labels": [{"name": n} for n in labels],
            "created_at": "2026-10-01T10:00:00Z", "merged_at": "2026-10-01T10:20:00Z" if merged else None,
            "closed_at": "2026-10-01T10:20:00Z", "additions": 30, "deletions": 5, "body": body, **extra}


class FakeGitea:
    def __init__(self, commits=None, reviews=None, timeline=None):
        self.commits, self.reviews, self.timeline = commits or {}, reviews or {}, timeline or {}
        self.paths = []

    def __call__(self, path, token, method="GET", payload=None):
        self.paths.append(path)
        parts = urlsplit(path)
        number = int(parts.path.split("/")[5])
        if "/commits" in parts.path:
            page = int(dict(item.split("=") for item in parts.query.split("&")).get("page", 1))
            return self.commits.get(number, [])[(page - 1) * 50:page * 50]
        if "/reviews" in parts.path:
            return self.reviews.get(number, [])
        if "/timeline" in parts.path:
            return self.timeline.get(number, []) if "page=1" in parts.query else []
        raise AssertionError(f"unexpected Gitea request {path}")


class VapulaThroughApp:
    """vapula_client.call against a real App and store, as the scanner's token sees it."""

    def __init__(self, store, may_report=True):
        cfg = Config((Contact("local", "Local", "local", None, ("tickets", "direct")),), (),
                     config.hash_password("pw"), 2,
                     api_clients=(client("scanner", TOKEN, may_report_outcomes=may_report),))
        self.app = server.App(cfg, store, MagicMock(), wake=threading.Event(), ui_dir=None,
                              can_write=lambda repo: True)

    def call(self, method, path, body=None, timeout=None):
        status, _, payload = self.app.handle(
            method, path, {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
            json.dumps(body).encode() if body is not None else b"")
        answer = json.loads(payload or b"null")
        if 400 <= status < 500:
            raise vapula_client.Refused(status, answer.get("error"))
        return status, answer


class PullOutcomeTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "m.db")
        self.vapula = VapulaThroughApp(self.store)

    def collect(self, pulls, gitea, work=None, **options):
        return pull_outcomes.collect("o/r", pulls, BOT, "token", gitea=gitea,
                                     work_for=lambda p: (work or {}).get(p["number"]), call=self.vapula.call,
                                     **options)

    def test_scanner_work_is_recorded_once_with_its_facts(self):
        work = {1: {"source": "fleet-bead", "work_ref": "vap-1", "tier": "local", "model": "qwen",
                    "agent": "local", "fleet_sha": "f1"}}
        gitea = FakeGitea()
        body = f"x\n{WORKER_EVIDENCE_START}\nproof"
        self.assertEqual(self.collect([pull(1, body=body)], gitea, work), 1)
        row = self.store.fleet_pull("o/r", 1)
        self.assertEqual((row["outcome"], row["risk"], row["lines_changed"], row["evidence"], row["merge_seconds"],
                          row["model"]), ("merged_unchanged", "low", 35, 1, 1200, "qwen"))
        # The head is the fleet's own commit: no commit listing, and a settled pull is never asked about again.
        self.assertFalse(any("/commits" in path for path in gitea.paths))
        gitea.paths.clear()
        self.assertEqual(self.collect([pull(1)], gitea, work), 0)
        self.assertEqual(gitea.paths, [])

    def test_vapula_pulls_are_settled_from_what_vapula_pushed(self):
        self.store.note_fleet_pull("o/r", 2, source="vapula-direct", risk="high", fleet_sha="v1")
        commits = {2: [{"sha": "v1", "parents": [{"sha": "base"}]},
                       {"sha": "o1", "parents": [{"sha": "v1"}]}]}
        self.assertEqual(self.collect([pull(2, head="o1", labels=())], FakeGitea(commits=commits)), 1)
        row = self.store.fleet_pull("o/r", 2)
        self.assertEqual((row["outcome"], row["risk"]), ("merged_owner_commits", "high"))

    def test_a_base_refresh_merge_is_not_an_owner_change(self):
        work = {3: {"source": "fleet-issue", "work_ref": "#3", "fleet_sha": "f1"}}
        commits = {3: [{"sha": "m1", "parents": [{"sha": "f1"}, {"sha": "main"}]},
                       {"sha": "f1", "parents": [{"sha": "base"}]}]}
        self.collect([pull(3, head="m1")], FakeGitea(commits=commits), work)
        self.assertEqual(self.store.fleet_pull("o/r", 3)["outcome"], "merged_unchanged")

    def test_a_head_without_the_fleet_commit_counts_as_owner_commits(self):
        work = {4: {"source": "fleet-issue", "fleet_sha": "f1"}}
        commits = {4: [{"sha": "r1", "parents": [{"sha": "base"}]}]}  # rebased away
        self.collect([pull(4, head="r1")], FakeGitea(commits=commits), work)
        self.assertEqual(self.store.fleet_pull("o/r", 4)["outcome"], "merged_owner_commits")

    def test_review_requests_and_who_closed_it(self):
        work = {n: {"source": "fleet-issue", "fleet_sha": "f1"} for n in (5, 6, 7)}
        reviews = {5: [{"state": "REQUEST_CHANGES", "user": {"login": "owner"}}],
                   6: [{"state": "REQUEST_CHANGES", "user": {"login": BOT}}]}
        timeline = {6: [{"type": "comment", "user": {"login": "owner"}}, {"type": "close", "user": {"login": BOT}}],
                    7: [{"type": "close", "user": {"login": "owner"}}]}
        self.collect([pull(5), pull(6, merged=False), pull(7, merged=False)],
                     FakeGitea(reviews=reviews, timeline=timeline), work)
        outcomes = [self.store.fleet_pull("o/r", n)["outcome"] for n in (5, 6, 7)]
        self.assertEqual(outcomes, ["changes_requested", "withdrawn", "closed_unmerged"])

    def test_pulls_nobody_can_attribute_are_skipped_without_asking_gitea(self):
        gitea = FakeGitea()
        pulls = [pull(8), pull(9, user="someone"), pull(10)]
        work = {9: {"source": "fleet-issue", "fleet_sha": "f1"}, 10: {"source": "fleet-issue", "fleet_sha": ""}}
        self.assertEqual(self.collect(pulls, gitea, work), 0)
        self.assertEqual(gitea.paths, [])

    def test_a_gitea_failure_skips_only_that_pull(self):
        work = {11: {"source": "fleet-issue", "fleet_sha": "f1"}, 12: {"source": "fleet-issue", "fleet_sha": "f1"}}

        def gitea(path, token, method="GET", payload=None):
            if "/pulls/11/" in path:
                raise RuntimeError("Gitea 502")
            return []
        self.assertEqual(self.collect([pull(11), pull(12)], gitea, work), 1)
        self.assertIsNone(self.store.fleet_pull("o/r", 11))

    def test_an_owner_commit_under_a_later_fleet_push_still_counts(self):
        # vap-ec0r.6 review: fleet C1, owner X, a CI fix C2 on X; the head is the fleet's own.
        commits = {13: [{"sha": "c2", "parents": [{"sha": "x1"}]}, {"sha": "x1", "parents": [{"sha": "c1"}]},
                        {"sha": "c1", "parents": [{"sha": "base"}]}]}
        work = {13: {"source": "fleet-issue", "fleet_sha": "c2", "fleet_shas": ["c1", "c2"]}}
        self.collect([pull(13, head="c2")], FakeGitea(commits=commits), work)
        self.assertEqual(self.store.fleet_pull("o/r", 13)["outcome"], "merged_owner_commits")
        # Only the fleet's own commits and a base refresh: unchanged.
        commits[14] = [{"sha": "m1", "parents": [{"sha": "c2"}, {"sha": "main"}]},
                       *[item for item in commits[13] if item["sha"] != "x1"]]
        work[14] = {"source": "fleet-issue", "fleet_sha": "m1", "fleet_shas": ["c1", "c2", "m1"]}
        self.collect([pull(14, head="m1")], FakeGitea(commits=commits), work)
        self.assertEqual(self.store.fleet_pull("o/r", 14)["outcome"], "merged_unchanged")

    def test_a_head_the_scanner_adopted_counts_without_asking_gitea(self):
        gitea = FakeGitea()
        work = {15: {"source": "fleet-issue", "fleet_sha": "c2", "fleet_shas": ["c1", "c2"], "owner_commits": True}}
        self.collect([pull(15, head="c2")], gitea, work)
        self.assertEqual(self.store.fleet_pull("o/r", 15)["outcome"], "merged_owner_commits")
        self.assertFalse(any("/commits" in path for path in gitea.paths))

    def test_vapula_pushes_are_all_its_own(self):
        self.store.note_fleet_pull("o/r", 16, source="vapula-team", fleet_sha="v1")
        self.store.note_fleet_pull("o/r", 16, source="vapula-team", fleet_sha="v2")
        commits = {16: [{"sha": "v2", "parents": [{"sha": "v1"}]}, {"sha": "v1", "parents": [{"sha": "base"}]}]}
        self.collect([pull(16, head="v2")], FakeGitea(commits=commits))
        self.assertEqual(self.store.fleet_pull("o/r", 16)["outcome"], "merged_unchanged")

    def test_commits_vapula_opened_the_pull_with_are_all_its_own(self):
        # A multi-bead thread commits once per bead and pushes the last: v1 and v2 are Vapula's too.
        self.store.note_fleet_pull("o/r", 30, source="vapula-direct", fleet_sha="v3")
        commits = {30: [{"sha": "v3", "parents": [{"sha": "v2"}]}, {"sha": "v2", "parents": [{"sha": "v1"}]},
                        {"sha": "v1", "parents": [{"sha": "base"}]}]}
        self.collect([pull(30, head="v3")], FakeGitea(commits=commits))
        self.assertEqual(self.store.fleet_pull("o/r", 30)["outcome"], "merged_unchanged")
        # An owner commit after that push, even under a later Vapula push, is still the owner's.
        self.store.note_fleet_pull("o/r", 31, source="vapula-direct", fleet_sha="v3")
        self.store.note_fleet_pull("o/r", 31, source="vapula-direct", fleet_sha="v4")
        commits[31] = [{"sha": "v4", "parents": [{"sha": "x1"}]}, {"sha": "x1", "parents": [{"sha": "v3"}]},
                       *commits[30]]
        self.collect([pull(31, head="v4")], FakeGitea(commits=commits))
        self.assertEqual(self.store.fleet_pull("o/r", 31)["outcome"], "merged_owner_commits")

    def team_review(self, number, commits, *, head, reviewed=("r1",), user=BOT):
        for sha in reviewed:
            self.store.note_fleet_pull("o/r", number, source="vapula-team-review", work_ref="t1", fleet_sha=sha)
        gitea = FakeGitea(commits={number: commits})
        self.collect([pull(number, head=head, user=user)], gitea)
        return self.store.fleet_pull("o/r", number)["outcome"], gitea

    @staticmethod
    def commit(sha, *parents, author=BOT):
        return {"sha": sha, "parents": [{"sha": p} for p in parents], "author": {"login": author}}

    # "main" is on the default branch, so Gitea does not list it: integration's chain ends there.
    def test_a_team_review_pull_counts_fleet_merges_into_integration_as_the_fleets(self):
        # vap-71eu: r1 is what the final review checked; m1 merged another job's piece p9 into integration.
        reviewed = [self.commit("r1", "main", "a1"), self.commit("a1", "main", author="worker")]
        later = [self.commit("m1", "r1", "p9"), self.commit("p9", "main", author="worker")]
        self.assertEqual(self.team_review(40, later + reviewed, head="m1")[0], "merged_unchanged")
        # A merge by Vapula's own account (the pull request's author) is the fleet's too.
        later = [self.commit("m2", "r1", "p9", author="vapula"), self.commit("p9", "main", author="worker")]
        self.assertEqual(self.team_review(41, later + reviewed, head="m2", user="vapula")[0], "merged_unchanged")
        self.assertEqual(self.team_review(42, reviewed, head="r1")[0], "merged_unchanged")

    def test_owner_commits_on_integration_after_the_review_count(self):
        reviewed = [self.commit("r1", "main", "a1"), self.commit("a1", "main", author="worker")]
        pushed = [self.commit("m1", "x1", "p9"), self.commit("p9", "main", author="worker"),
                  self.commit("x1", "r1", author="owner")]
        self.assertEqual(self.team_review(43, pushed + reviewed, head="m1")[0], "merged_owner_commits")
        merged_by_owner = [self.commit("m1", "r1", "o9", author="owner"), self.commit("o9", "main", author="owner")]
        self.assertEqual(self.team_review(44, merged_by_owner + reviewed, head="m1")[0], "merged_owner_commits")
        rewritten = [self.commit("z1", "main", author="owner")]  # the reviewed commit is gone
        self.assertEqual(self.team_review(45, rewritten, head="z1")[0], "merged_owner_commits")

    def test_owner_commits_on_integration_before_the_review_count(self):
        # The final review saw x1, but nothing in the fleet made it: the owner pushed it to integration.
        commits = [self.commit("r1", "x1", "a1"), self.commit("a1", "main", author="worker"),
                   self.commit("x1", "main", author="owner")]
        self.assertEqual(self.team_review(46, commits, head="r1")[0], "merged_owner_commits")
        commits = [self.commit("r2", "r1", "p9"), self.commit("p9", "main", author="worker"),
                   self.commit("r1", "x1", "a1"), self.commit("a1", "main", author="worker"),
                   self.commit("x1", "main", author="owner")]
        self.assertEqual(self.team_review(47, commits, head="r2", reviewed=("r1", "r2"))[0], "merged_owner_commits")

    def test_a_shared_team_review_pull_covers_every_job_it_reviewed(self):
        commits = [self.commit("m3", "r2", "p8"), self.commit("p8", "main", author="worker"),
                   self.commit("r2", "r1", "p9"), self.commit("p9", "main", author="worker"),
                   self.commit("r1", "main", "a1"), self.commit("a1", "main", author="worker")]
        self.assertEqual(self.team_review(48, commits, head="m3", reviewed=("r1", "r2"))[0], "merged_unchanged")

    def test_a_team_review_pull_longer_than_the_listing_counts_as_owner_commits(self):
        chain = [self.commit(f"m{n}", f"m{n + 1}", f"p{n}") for n in range(pull_outcomes.COMMIT_PAGES * 25)]
        pieces = [self.commit(f"p{n}", "main", author="worker") for n in range(pull_outcomes.COMMIT_PAGES * 25)]
        self.assertEqual(self.team_review(49, chain + pieces, head="m0", reviewed=("m0",))[0],
                         "merged_owner_commits")

    def test_an_older_scanner_cannot_settle_a_team_review_pull(self):
        # Its ordinary rule would misjudge the row for good: it stays open until a current scanner reports.
        self.store.note_fleet_pull("o/r", 50, source="vapula-team-review", work_ref="t1", fleet_sha="r1")
        old = {"repo": "o/r", "number": 50, "merged": True, "owner_commits": True, "changes_requested": False,
               "closed_by_fleet": False, "opened_at": "", "closed_at": "", "lines_changed": -1,
               "evidence": False, "risk": "low"}
        results = self.vapula.call("POST", "/api/v1/track-record/pulls", {"reports": [old]})[1]["results"]
        self.assertTrue(results[0].startswith("rejected: "), results)
        self.assertEqual(self.store.fleet_pull("o/r", 50)["outcome"], "")
        current = {**old, "rules": pull_outcomes.RULES}
        results = self.vapula.call("POST", "/api/v1/track-record/pulls", {"reports": [current]})[1]["results"]
        self.assertEqual(results, ["recorded"])
        self.assertEqual(self.store.fleet_pull("o/r", 50)["outcome"], "merged_owner_commits")

    def test_every_page_of_commits_is_read(self):
        commits = {17: [*[{"sha": f"c{n}", "parents": [{"sha": "p"}]} for n in range(55)],
                        {"sha": "o1", "parents": [{"sha": "p"}]}]}
        work = {17: {"source": "fleet-issue", "fleet_sha": "c0", "fleet_shas": [f"c{n}" for n in range(55)]}}
        gitea = FakeGitea(commits=commits)
        self.collect([pull(17, head="c0")], gitea, work)
        self.assertEqual(self.store.fleet_pull("o/r", 17)["outcome"], "merged_owner_commits")
        self.assertEqual(sum("/commits" in path for path in gitea.paths), 2)

    def test_the_scanner_cleans_its_fields_and_hears_rejections(self):
        work = {18: {"source": "fleet-bead", "work_ref": " vap-1\n", "model": "q\x00" + "w" * 300,
                     "agent": "local", "fleet_sha": "f1"},
                19: {"source": "fleet-somewhere", "work_ref": "vap-2", "fleet_sha": "f1"}}
        rejected = []
        self.assertEqual(self.collect([pull(18), pull(19)], FakeGitea(), work, rejected=rejected), 2)
        row = self.store.fleet_pull("o/r", 18)
        self.assertEqual((row["work_ref"], len(row["model"]), row["model"][:2]), ("vap-1", 200, "qw"))
        self.assertIsNone(self.store.fleet_pull("o/r", 19))
        self.assertEqual(len(rejected), 1)
        self.assertIn("o/r!19", rejected[0])

    def test_a_scan_looks_up_at_most_its_budget(self):
        work = {n: {"source": "fleet-issue", "fleet_sha": "f1"} for n in range(20, 26)}
        budget = {"left": 4}
        self.assertEqual(self.collect([pull(n) for n in range(20, 26)], FakeGitea(), work, budget=budget), 4)
        self.assertEqual(budget["left"], 0)
        self.assertEqual(self.collect([pull(n) for n in range(20, 26)], FakeGitea(), work, budget={"left": 4}), 2)

    def test_repos_vapula_waits_on(self):
        self.store.note_fleet_pull("A/b", 1, source="vapula-direct", fleet_sha="s")
        self.assertEqual(pull_outcomes.waiting_repos(call=self.vapula.call), ["a/b"])

    def test_a_client_without_the_grant_is_refused(self):
        refused = VapulaThroughApp(self.store, may_report=False)
        with self.assertRaises(vapula_client.Refused):
            pull_outcomes.collect("o/r", [pull(1)], BOT, "token", gitea=FakeGitea(),
                                  work_for=lambda p: None, call=refused.call)


if __name__ == "__main__":
    unittest.main()
