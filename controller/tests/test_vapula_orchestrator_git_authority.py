"""Controller tests for orchestrator git_authority merge gate + Inbox handoff (vap-b526.4)."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import vapula_client
from vapula import approvals, config, engine, gitea, server, team_engine
from vapula.config import ApiClient, Config, Contact
from vapula.store import Store

CONTROLLER_DIR = Path(__file__).resolve().parent.parent


def _load_scanner():
    spec = importlib.util.spec_from_file_location("agent_fleet_scan_test", CONTROLLER_DIR / "agent-fleet-scan.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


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
            api_clients=(
                ApiClient("scanner", hashlib.sha256(b"scan-tok").hexdigest(), ("local",), ("*",),
                          may_report_outcomes=True),
                ApiClient("other", hashlib.sha256(b"other-tok").hexdigest(), ("local",), ("*",),
                          may_report_outcomes=False),
            ),
        )

    def _run_direct_merge_step(self, repo: str, fleet_json_content: str | int, *, head: str = "abc123"):
        tid = self.store.create_direct("local", repo, "fix thing")
        pr_url = f"https://gitea.example/{repo}/pulls/26"
        self.store.set_state(tid, "awaiting-ci", pr_number=26, pr_url=pr_url)
        client = gitea.Client("https://gitea.example", "token")
        eng = engine.Engine(self.store, self.cfg, client, MagicMock(), workspace_root=self.root, token="token")
        merged = []

        def fake_request(path, method="GET", payload=None):
            if path == f"/repos/{repo}/pulls/26":
                return {"number": 26, "state": "open", "head": {"sha": head},
                        "mergeable": True, "html_url": pr_url}
            if path == f"/repos/{repo}/commits/{head}/status":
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
                # Informational item: no fake action options that have no handler.
                self.assertEqual(item["options"], [])

    def test_missing_git_authority_and_missing_fleet_json_never_merge_and_queue_inbox(self):
        for repo, content in (("example-owner/example-app", "{}"), ("business/NoConfig", 404)):
            with self.subTest(repo=repo):
                tid, pr_url, merged = self._run_direct_merge_step(repo, content)
                self.assertEqual(merged, [])
                self.assertEqual(self.store.thread(tid)["state"], "done")
                open_batches = [b for b in self.store.approvals_for_owner()["open"] if b["repo"] == repo]
                self.assertEqual(len(open_batches), 1)
                self.assertTrue(any(pr_url in p for p in open_batches[0]["items"][0]["body"]))

    def test_idempotency_and_requeue_after_new_head_sha(self):
        url = "https://gitea.example/yalt/pr-repo/pulls/26"
        first = self.store.queue_owner_merge_pr("yalt/pr-repo", 26, url, "merge is pr", head="sha1", at=1000.0)
        again = self.store.queue_owner_merge_pr("yalt/pr-repo", 26, url, "merge is pr", head="sha1", at=1005.0)
        self.assertEqual(again["id"], first["id"])
        self.assertEqual(len(self.store.approvals_for_owner()["open"]), 1)

        # Owner dismisses the first handoff (e.g. asked for changes); a new commit head queues a fresh item.
        self.assertEqual(
            self.store.approval_answer(first["items"][0]["id"], dismissed=True, at=1010.0), "ok",
        )
        self.assertEqual(self.store.approvals_for_owner()["open"], [])

        second = self.store.queue_owner_merge_pr("yalt/pr-repo", 26, url, "merge is pr", head="sha2", at=1020.0)
        self.assertNotEqual(second["id"], first["id"])
        open_batches = self.store.approvals_for_owner()["open"]
        self.assertEqual(len(open_batches), 1)
        self.assertEqual(open_batches[0]["id"], second["id"])

    def test_owner_merge_items_do_not_expire(self):
        url = "https://gitea.example/Mirrors/Sundering/pulls/9"
        merge_batch = self.store.queue_owner_merge_pr(
            "Mirrors/Sundering", 9, url, "merge is owner", head="abc", at=1000.0,
        )
        # Normal batch from the same principal still expires normally.
        _, normal_batch = self.store.approval_create(
            {"id": "orchestrator", "instance_id": "orchestrator", "principal_id": "orchestrator",
             "repo": "Mirrors/Sundering"},
            [{"title": "Normal question", "body": ["Pick one"], "options": []}],
            client_ref="normal-ref-1", label="test", at=1000.0,
        )
        expired = self.store.approval_expire(1000.0 + approvals.EXPIRE_AFTER * 2)
        self.assertIn(normal_batch["id"], expired)
        self.assertNotIn(merge_batch["id"], expired)
        # Prune also preserves the unanswered owner-merge item.
        pruned = self.store.approval_prune(1000.0 + approvals.EXPIRE_AFTER * 4)
        self.assertNotIn(merge_batch["id"], pruned)
        open_ids = [b["id"] for b in self.store.approvals_for_owner()["open"]]
        self.assertEqual(open_ids, [merge_batch["id"]])

    def test_cap_failure_keeps_direct_thread_retryable_instead_of_done(self):
        for i in range(approvals.MAX_OPEN_BATCHES):
            self.store.queue_owner_merge_pr(
                "yalt/pr-repo", 100 + i, f"https://gitea.example/yalt/pr-repo/pulls/{100 + i}",
                "merge is pr", head=f"sha-{i}", at=1000.0 + i,
            )
        tid, _, merged = self._run_direct_merge_step(
            "yalt/pr-repo", json.dumps({"git_authority": {"merge": "pr"}}), head="sha-overflow",
        )
        self.assertEqual(merged, [])
        thread = self.store.thread(tid)
        # Thread must remain retryable (awaiting-ci + held), NOT marked done with a lost PR.
        self.assertEqual(thread["state"], "awaiting-ci")
        self.assertTrue(thread["held"])
        self.assertIn("owner Inbox handoff deferred", thread["reason"])

    def _run_team_piece_denied(self, repo: str, fleet_json_content: str | int, *, pr_number: int = 9):
        client = gitea.Client("https://gitea.example", "token")
        eng = engine.Engine(self.store, self.cfg, client, MagicMock(), workspace_root=self.root, token="token")
        te = team_engine.TeamRunner(eng)
        jid = self.store.create_team(
            repo, "add feature",
            {"lead": "local", "builders": ["local"], "piece_reviewer": "local", "final_reviewer": "local"},
            [repo],
        )
        self.store.add_pieces(jid, [{"id": "p1", "repo": repo, "title": "t",
                                     "description": "d", "acceptance": "a", "builder": "local", "depends_on": []}])
        pr_url = f"https://gitea.example/{repo}/pulls/{pr_number}"
        self.store.update_piece(jid, "p1", state="awaiting-ci", pr_number=pr_number, pr_url=pr_url, commit_sha="def456")

        def fake_request(path, method="GET", payload=None):
            if path == f"/repos/{repo}/pulls/{pr_number}":
                return {"number": pr_number, "state": "open", "head": {"sha": "def456"},
                        "mergeable": True, "created_at": "2026-11-24T00:00:00Z", "html_url": pr_url}
            if path == f"/repos/{repo}/commits/def456/status":
                return {"statuses": [{"status": "success"}]}
            if path == f"/repos/{repo}/contents/.fleet.json":
                if isinstance(fleet_json_content, int):
                    raise gitea.GiteaError(fleet_json_content, "not found")
                return {"encoding": "base64", "content": base64.b64encode(fleet_json_content.encode()).decode()}
            self.fail(f"unexpected Gitea request: {method} {path}")

        with patch.object(client, "request", side_effect=fake_request):
            te._awaiting_ci(self.store.thread(jid), self.store.piece(jid, "p1"), {}, {})
        return jid, pr_url

    def test_team_piece_denied_merge_for_owner_pr_and_missing_setting(self):
        cases = (
            ("Mirrors/Sundering", json.dumps({"git_authority": {"merge": "owner"}}), 9),
            ("yalt/pr-repo", json.dumps({"git_authority": {"merge": "pr"}}), 10),
            ("business/NoAuthority", "{}", 11),
            ("business/MissingFile", 404, 12),
        )
        for repo, content, num in cases:
            with self.subTest(repo=repo):
                jid, pr_url = self._run_team_piece_denied(repo, content, pr_number=num)
                self.assertEqual(self.store.thread(jid)["state"], "done")
                open_batches = [b for b in self.store.approvals_for_owner()["open"] if b["repo"] == repo]
                self.assertEqual(len(open_batches), 1)
                self.assertIn(f"{repo}#{num}", open_batches[0]["items"][0]["title"])
                self.assertTrue(any(pr_url in p for p in open_batches[0]["items"][0]["body"]))

    def test_team_review_pr_unverified_and_red_branches_queue_inbox(self):
        client = gitea.Client("https://gitea.example", "token")
        eng = engine.Engine(self.store, self.cfg, client, MagicMock(), workspace_root=self.root, token="token")
        te = team_engine.TeamRunner(eng)

        # Unverified mechanism branch
        jid1 = self.store.create_team(
            "yalt/auto-repo", "review job",
            {"lead": "local", "builders": ["local"], "piece_reviewer": "local", "final_reviewer": "local"},
            ["yalt/auto-repo"],
        )
        self.store.set_state(jid1, "reviewing", reviewed_shas_json=json.dumps({"yalt/auto-repo": "aaa111"}),
                             bases_json=json.dumps({"yalt/auto-repo": "base1"}))
        pull1 = {"number": 51, "head": {"sha": "aaa111"}, "mergeable": True,
                 "html_url": "https://gitea.example/yalt/auto-repo/pulls/51"}
        with patch.object(client, "on_default", return_value=True), \
                patch.object(client, "check_state", return_value="green"), \
                patch.object(client, "add_label"), \
                patch.object(te, "_unverified_for_repo", return_value=["unverified mechanism: cron"]):
            self.assertTrue(te._merge_review(self.store.thread(jid1), "yalt/auto-repo", pull1))

        # Red CI branch
        jid2 = self.store.create_team(
            "yalt/auto-repo", "review job 2",
            {"lead": "local", "builders": ["local"], "piece_reviewer": "local", "final_reviewer": "local"},
            ["yalt/auto-repo"],
        )
        self.store.set_state(jid2, "reviewing", reviewed_shas_json=json.dumps({"yalt/auto-repo": "bbb222"}),
                             bases_json=json.dumps({"yalt/auto-repo": "base2"}))
        pull2 = {"number": 52, "head": {"sha": "bbb222"}, "mergeable": True,
                 "html_url": "https://gitea.example/yalt/auto-repo/pulls/52"}
        with patch.object(client, "on_default", return_value=True), \
                patch.object(client, "check_state", return_value="red"):
            self.assertTrue(te._merge_review(self.store.thread(jid2), "yalt/auto-repo", pull2))

        titles = [b["items"][0]["title"] for b in self.store.approvals_for_owner()["open"]]
        self.assertTrue(any("yalt/auto-repo#51" in t for t in titles))
        self.assertTrue(any("yalt/auto-repo#52" in t for t in titles))

    def test_owner_merge_api_and_scanner_leave_pull_to_owner(self):
        app = server.App(self.cfg, self.store, MagicMock(), wake=MagicMock(), ui_dir=self.root)
        # Forbidden without may_report_outcomes
        code, _, _ = app._job_api(
            "POST", "/api/v1/owner-merge", {},
            {"authorization": "Bearer other-tok", "content-type": "application/json"},
            json.dumps({"repo": "yalt/pr-repo", "number": 7,
                        "url": "https://gitea.example/yalt/pr-repo/pulls/7",
                        "reason": "merge is pr", "head": "h7"}).encode(),
        )
        self.assertEqual(code, 403)

        # Allowed with scanner token
        code, _, body = app._job_api(
            "POST", "/api/v1/owner-merge", {},
            {"authorization": "Bearer scan-tok", "content-type": "application/json"},
            json.dumps({"repo": "yalt/pr-repo", "number": 7,
                        "url": "https://gitea.example/yalt/pr-repo/pulls/7",
                        "reason": "merge is pr", "head": "h7"}).encode(),
        )
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(body)["id"].startswith("ab-"))
        self.assertEqual(len(self.store.approvals_for_owner()["open"]), 1)

        # Scanner leave_pull_to_owner calls vapula_client.queue_owner_merge_pr
        scanner = _load_scanner()
        pull = {"number": 8, "html_url": "https://gitea.example/Mirrors/Sundering/pulls/8",
                "head": {"sha": "s8"}}
        with patch.object(vapula_client, "queue_owner_merge_pr") as qmock, \
                patch.object(scanner, "gitea"):
            scanner.leave_pull_to_owner("Mirrors/Sundering", pull, None, "tok", "merge is owner")
        qmock.assert_called_once_with(
            "Mirrors/Sundering", 8, "https://gitea.example/Mirrors/Sundering/pulls/8",
            "merge is owner", head="s8",
        )


if __name__ == "__main__":
    unittest.main()
