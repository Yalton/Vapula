"""Controller tests for orchestrator git_authority merge gate + Inbox handoff (vap-b526.4)."""

from __future__ import annotations

import base64
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from vapula import config, engine, gitea, team_engine
from vapula.config import Config, Contact
from vapula.store import Store


class OrchestratorGitAuthorityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / "vapula.db")
        self.cfg = Config(
            (Contact("local", "Local", "local", None, ("direct",)),),
            ("yalt/*", "business/*", "Mirrors/*"),
            config.hash_password("pw"),
            2,
        )

    def _run_direct_merge_step(self, repo: str, fleet_json_content: str | int):
        tid = self.store.create_direct("local", repo, "fix thing")
        pr_url = f"https://gitea.example/{repo}/pulls/26"
        self.store.set_state(tid, "awaiting-ci", pr_number=26, pr_url=pr_url)
        client = gitea.Client("https://gitea.example", "token")
        eng = engine.Engine(self.store, self.cfg, client, MagicMock(), workspace_root=self.root, token="token")
        merged = []

        def fake_request(path, method="GET", payload=None):
            if path == f"/repos/{repo}/pulls/26":
                return {"number": 26, "state": "open", "head": {"sha": "abc123"},
                        "mergeable": True, "html_url": pr_url}
            if path == f"/repos/{repo}/commits/abc123/status":
                return {"statuses": [{"status": "success"}]}
            if path == f"/repos/{repo}/contents/.fleet.json":
                if isinstance(fleet_json_content, int):
                    raise gitea.GiteaError(fleet_json_content, "not found")
                return {"encoding": "base64",
                        "content": base64.b64encode(fleet_json_content.encode()).decode()}
            if path == f"/repos/{repo}/pulls/26/merge" and method == "POST":
                merged.append(payload)
                return {}
            self.fail(f"unexpected Gitea request: {method} {path}")

        with patch.object(client, "request", side_effect=fake_request):
            eng.step(self.store.thread(tid))
        return tid, pr_url, merged

    def test_allowed_agent_merge_merges_without_queuing_inbox_item(self):
        tid, _, merged = self._run_direct_merge_step(
            "yalt/auto-repo", json.dumps({"git_authority": {"merge": "agent"}}),
        )
        self.assertEqual(len(merged), 1)
        self.assertEqual(self.store.thread(tid)["state"], "merged")
        self.assertEqual(self.store.approvals_for_owner()["open"], [])

    def test_forbidden_pr_and_owner_sundering_style_never_merge_and_queue_inbox(self):
        for repo, mode in (("yalt/pr-repo", "pr"), ("Mirrors/Sundering", "owner")):
            with self.subTest(repo=repo, mode=mode):
                tid, pr_url, merged = self._run_direct_merge_step(
                    repo, json.dumps({"git_authority": {"commit": "owner", "push_branch": "owner",
                                                        "push_main": "owner", "merge": mode}}),
                )
                self.assertEqual(merged, [])
                self.assertEqual(self.store.thread(tid)["state"], "done")
                open_batches = [b for b in self.store.approvals_for_owner()["open"] if b["repo"] == repo]
                self.assertEqual(len(open_batches), 1)
                item = open_batches[0]["items"][0]
                self.assertIn(f"{repo}#26", item["title"])
                self.assertTrue(any(pr_url in p for p in item["body"]))
                self.assertTrue(item["hands"])

    def test_missing_git_authority_and_missing_fleet_json_never_merge_and_queue_inbox(self):
        for repo, content in (("example-owner/example-app", "{}"), ("business/NoConfig", 404)):
            with self.subTest(repo=repo):
                tid, pr_url, merged = self._run_direct_merge_step(repo, content)
                self.assertEqual(merged, [])
                self.assertEqual(self.store.thread(tid)["state"], "done")
                open_batches = [b for b in self.store.approvals_for_owner()["open"] if b["repo"] == repo]
                self.assertEqual(len(open_batches), 1)
                self.assertTrue(any(pr_url in p for p in open_batches[0]["items"][0]["body"]))

    def test_team_piece_denied_merge_queues_inbox_item(self):
        client = gitea.Client("https://gitea.example", "token")
        eng = engine.Engine(self.store, self.cfg, client, MagicMock(), workspace_root=self.root, token="token")
        te = team_engine.TeamRunner(eng)
        jid = self.store.create_team(
            "Mirrors/Sundering", "add feature",
            {"lead": "local", "builders": ["local"], "piece_reviewer": "local", "final_reviewer": "local"},
            ["Mirrors/Sundering"],
        )
        self.store.add_pieces(jid, [{"id": "p1", "repo": "Mirrors/Sundering", "title": "t",
                                     "description": "d", "acceptance": "a", "builder": "local", "depends_on": []}])
        pr_url = "https://gitea.example/Mirrors/Sundering/pulls/9"
        self.store.update_piece(jid, "p1", state="awaiting-ci", pr_number=9, pr_url=pr_url, commit_sha="def456")

        def fake_request(path, method="GET", payload=None):
            if path == "/repos/Mirrors/Sundering/pulls/9":
                return {"number": 9, "state": "open", "head": {"sha": "def456"},
                        "mergeable": True, "created_at": "2026-11-24T00:00:00Z", "html_url": pr_url}
            if path == "/repos/Mirrors/Sundering/commits/def456/status":
                return {"statuses": [{"status": "success"}]}
            if path == "/repos/Mirrors/Sundering/contents/.fleet.json":
                cfg_bytes = json.dumps({"git_authority": {"merge": "owner"}}).encode()
                return {"encoding": "base64", "content": base64.b64encode(cfg_bytes).decode()}
            self.fail(f"unexpected Gitea request: {method} {path}")

        with patch.object(client, "request", side_effect=fake_request):
            te._awaiting_ci(self.store.thread(jid), self.store.piece(jid, "p1"), {}, {})
        open_batches = self.store.approvals_for_owner()["open"]
        self.assertEqual(len(open_batches), 1)
        self.assertIn("Mirrors/Sundering#9", open_batches[0]["items"][0]["title"])


if __name__ == "__main__":
    unittest.main()
