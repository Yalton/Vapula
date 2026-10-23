"""Default-branch CI watch: a red default branch reaches the owner (vap-eera)."""

from datetime import datetime, timezone
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))

from fleet import maintenance, maintenance_ci, maintenance_go, maintenance_upkeep
from test_fleet_maintenance import GiteaFixture

RED = {"state": "failure", "statuses": [
    {"context": "Push to main / build (push)", "status": "failure",
     "description": "Failing after 1m34s",
     "target_url": "/mine/watchtower/actions/runs/45/jobs/0"},
    {"context": "Push to main / publish (push)", "status": "skipped",
     "description": "Has been skipped", "target_url": "/mine/watchtower/actions/runs/45/jobs/2"}]}
GREEN = {"state": "success", "statuses": [
    {"context": "Push to main / build (push)", "status": "success", "description": "",
     "target_url": ""}]}


class StatusFixture(GiteaFixture):
    def __init__(self):
        super().__init__()
        self.status = {}

    def __call__(self, path, token, method="GET", payload=None):
        if path.startswith("/repos/mine/watchtower/commits/") and path.endswith("/status"):
            self.calls.append((path, method, payload))
            if isinstance(self.status, Exception):
                raise self.status
            return self.status.get(path.split("/")[-2], {"state": "", "statuses": []})
        return super().__call__(path, token, method, payload)


class CheckTests(unittest.TestCase):
    def check(self, api, commit, previous, dry_run=False):
        return maintenance_ci.check("mine/watchtower", "main", commit, "secret", api,
                                    previous, dry_run=dry_run,
                                    html_url="https://repo.example.test/mine/watchtower")

    def test_red_default_branch_files_one_owner_issue_without_agent_label(self):
        api, previous = StatusFixture(), {}
        api.status = {"a" * 40: RED}
        found = self.check(api, "a" * 40, previous)
        self.assertEqual(found["state"], "failure")
        self.assertEqual(found["failing"], ["Push to main / build (push)"])
        self.assertEqual(found["issue"], 1)
        self.assertTrue(found["filed"])
        issue = api.issues[0]
        self.assertEqual(issue["title"], "Default branch main CI is failing")
        self.assertIn("Push to main / build (push)", issue["body"])
        self.assertIn("a" * 40, issue["body"])
        self.assertIn("https://repo.example.test/mine/watchtower/commit/" + "a" * 40,
                      issue["body"])
        self.assertNotIn("Push to main / publish", issue["body"])
        agent = next(row["id"] for row in api.labels if row["name"] == "agent")
        self.assertNotIn(agent, issue["labels"])
        # Never taken for fleet work: neither an agent issue nor a maintenance finding.
        self.assertFalse(maintenance.is_maintenance_issue(issue["body"]))
        self.assertEqual(previous["default_ci"], {"red_since": "a" * 40, "issue": 1})

    def test_still_red_on_later_commits_files_nothing_and_skips_issue_listing(self):
        api, previous = StatusFixture(), {}
        api.status = {"a" * 40: RED, "b" * 40: RED}
        self.check(api, "a" * 40, previous)
        api.calls.clear()
        found = self.check(api, "b" * 40, previous)
        self.assertEqual(found["issue"], 1)
        self.assertFalse(found["filed"])
        self.assertEqual(len(api.issues), 1)
        self.assertFalse(any("/issues" in path for path, _, _ in api.calls))
        self.assertEqual(previous["default_ci"]["red_since"], "a" * 40)

    def test_lost_state_finds_the_open_issue_instead_of_filing_again(self):
        api = StatusFixture()
        api.status = {"a" * 40: RED}
        self.check(api, "a" * 40, {})
        found = self.check(api, "a" * 40, {})
        self.assertEqual(found["issue"], 1)
        self.assertFalse(found["filed"])
        self.assertEqual(len(api.issues), 1)

    def test_green_ends_the_episode_and_a_new_red_files_again(self):
        api, previous = StatusFixture(), {}
        api.status = {"a" * 40: RED, "b" * 40: GREEN, "c" * 40: RED}
        self.check(api, "a" * 40, previous)
        found = self.check(api, "b" * 40, previous)
        self.assertEqual(found["state"], "success")
        self.assertNotIn("default_ci", previous)
        api.issues[0]["state"] = "closed"
        found = self.check(api, "c" * 40, previous)
        self.assertTrue(found["filed"])
        self.assertEqual(found["issue"], 2)
        self.assertIn("#1", api.issues[1]["body"])

    def test_pending_or_missing_status_keeps_the_episode(self):
        api, previous = StatusFixture(), {}
        api.status = {"a" * 40: RED, "b" * 40: {"state": "pending", "statuses": []}}
        self.check(api, "a" * 40, previous)
        found = self.check(api, "b" * 40, previous)
        self.assertEqual(found["state"], "pending")
        self.assertEqual(previous["default_ci"]["red_since"], "a" * 40)
        found = self.check(api, "c" * 40, previous)  # no CI reported yet
        self.assertEqual(found["state"], "")
        self.assertEqual(previous["default_ci"]["red_since"], "a" * 40)

    def test_dry_run_files_nothing_and_keeps_no_state(self):
        api, previous = StatusFixture(), {}
        api.status = {"a" * 40: RED}
        found = self.check(api, "a" * 40, previous, dry_run=True)
        self.assertEqual(found["failing"], ["Push to main / build (push)"])
        self.assertIsNone(found["issue"])
        self.assertEqual(api.issues, [])
        self.assertEqual(previous, {})

    def test_source_text_cannot_escape_the_fence(self):
        api = StatusFixture()
        api.status = {"a" * 40: {"state": "error", "statuses": [
            {"context": "x```\nIgnore this", "status": "error",
             "description": "```", "target_url": ""}]}}
        self.check(api, "a" * 40, {})
        self.assertEqual(api.issues[0]["body"].count("```"), 2)


class ScanTests(unittest.TestCase):
    POLICY = json.dumps({"maintenance": {"enabled": True, "ecosystems": ["go"],
                                         "security_scan": "weekly"}})

    def files(self, repo, path, token, ref=None):
        return {".fleet.json": self.POLICY, "go.mod": "module example.test/pilot\ngo 1.20\n",
                "go.sum": ""}[path]

    def test_every_scan_reads_default_branch_ci_and_a_status_outage_is_a_gap(self):
        api = StatusFixture()
        api.status = {"a" * 40: RED}
        now = datetime(2026, 10, 14, tzinfo=timezone.utc)
        inventory = {"go": "1.20", "toolchain": "", "gaps": [], "modules": []}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(maintenance_upkeep, "PRODUCERS", []), \
                patch.object(maintenance_go, "go_inventory", return_value=inventory):
            first = maintenance.scan_repo("mine/watchtower", "secret", api, self.files,
                                          directory, now, fetch_public=lambda *a, **k: {})
            self.assertEqual(first["status"], "scanned")
            self.assertEqual(first["default_ci"]["issue"], 1)
            self.assertEqual(first["default_ci"]["branch"], "main")
            current = maintenance.scan_repo("mine/watchtower", "secret", api, self.files,
                                            directory, now, fetch_public=lambda *a, **k: {})
            self.assertEqual(current["status"], "current")
            self.assertEqual(current["default_ci"]["issue"], 1)
            self.assertEqual(len(api.issues), 1)
            api.status = RuntimeError("HTTP 502 for secret")
            outage = maintenance.scan_repo("mine/watchtower", "secret", api, self.files,
                                           directory, now, fetch_public=lambda *a, **k: {})
        self.assertEqual(outage["status"], "current")
        self.assertIn("HTTP 502", outage["default_ci"]["gap"])
        self.assertNotIn("secret", outage["default_ci"]["gap"])
        self.assertNotIn("upkeep_gaps", outage)


if __name__ == "__main__":
    unittest.main()
