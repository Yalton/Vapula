"""Tests for GitHub forge support (vapula.github and vapula.forge, vap-vbnc)."""

from __future__ import annotations

import base64
import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from vapula import forge, gitea, github


class _FakeResponse:
    def __init__(self, body: bytes | str, url: str = "https://api.github.com/user"):
        self._data = body.encode() if isinstance(body, str) else body
        self._url = url
        self.closed = False

    def read(self):
        return self._data

    def geturl(self):
        return self._url

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class ForgeFactoryTests(unittest.TestCase):
    def test_detect_forge_defaults_to_gitea_and_detects_github(self):
        self.assertEqual(forge.detect_forge({"GITEA_URL": "https://git.example.com"}), "gitea")
        self.assertEqual(forge.detect_forge({"GITEA_URL": "https://github.com"}), "github")
        self.assertEqual(forge.detect_forge({"GITEA_URL": "https://api.github.com"}), "github")
        self.assertEqual(forge.detect_forge({"GITHUB_TOKEN": "ghp_123"}), "github")
        self.assertEqual(forge.detect_forge({"VAPULA_FORGE": "github", "GITEA_URL": "https://ghe.internal"}), "github")
        self.assertEqual(forge.detect_forge({"VAPULA_FORGE": "gitea", "GITHUB_TOKEN": "ghp_123"}), "gitea")

    def test_from_env_github_via_token(self):
        client, url, token = forge.from_env({"GITHUB_TOKEN": "ghp_secret"})
        self.assertIsInstance(client, github.GitHubClient)
        self.assertEqual(url, "https://github.com")
        self.assertEqual(client.api_base, "https://api.github.com")
        self.assertEqual(token, "ghp_secret")

    def test_from_env_github_enterprise_derives_api_v3(self):
        client, url, token = forge.from_env({
            "VAPULA_FORGE": "github",
            "GITHUB_URL": "https://ghe.example.com/",
            "GITHUB_TOKEN": "ghp_ent",
        })
        self.assertIsInstance(client, github.GitHubClient)
        self.assertEqual(url, "https://ghe.example.com")
        self.assertEqual(client.api_base, "https://ghe.example.com/api/v3")
        self.assertEqual(token, "ghp_ent")

    def test_from_env_gitea_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            tok = Path(tmp) / "gitea-token"
            tok.write_text("gt_abc\n")
            client, url, token = forge.from_env({
                "GITEA_URL": "https://git.example.com",
                "FLEET_GITEA_TOKEN_FILE": str(tok),
            })
        self.assertIsInstance(client, gitea.Client)
        self.assertEqual(url, "https://git.example.com")
        self.assertEqual(token, "gt_abc")


class GitHubClientTests(unittest.TestCase):
    def setUp(self):
        self.client = github.GitHubClient("ghp_topsecret")

    def test_urls(self):
        self.assertEqual(self.client.repo_url("octo/demo"), "https://github.com/octo/demo")
        self.assertEqual(self.client.pull_url("octo/demo", 42), "https://github.com/octo/demo/pull/42")
        self.assertEqual(self.client.clone_url("octo/demo"), "https://github.com/octo/demo.git")

    def test_headers_and_token_redaction(self):
        seen = []

        def fake_open(req, timeout=60):
            seen.append(req)
            err = urllib.error.HTTPError(
                req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"bad token ghp_topsecret here")
            )
            raise err

        with patch("urllib.request.urlopen", side_effect=fake_open):
            with self.assertRaises(gitea.GiteaError) as ctx:
                self.client.bot_login()

        self.assertIsInstance(ctx.exception, github.GitHubError)
        self.assertEqual(ctx.exception.status, 401)
        self.assertNotIn("ghp_topsecret", str(ctx.exception))
        self.assertIn("[redacted]", str(ctx.exception))
        self.assertEqual(seen[0].get_header("Authorization"), "Bearer ghp_topsecret")
        self.assertEqual(seen[0].get_header("Accept"), "application/vnd.github+json")
        self.assertEqual(seen[0].get_header("X-github-api-version"), github.GITHUB_API_VERSION)

    def test_check_state_combines_check_runs_and_statuses(self):
        def fake_request(path, method="GET", payload=None):
            if path.startswith("/repos/octo/demo/commits/abc/check-runs"):
                return {"check_runs": [
                    {"name": "pytest", "status": "completed", "conclusion": "success"},
                    {"name": "docs", "status": "completed", "conclusion": "skipped"},
                ]}
            if path == "/repos/octo/demo/commits/abc/status":
                return {"statuses": [{"context": "ci/lint", "state": "success"}]}
            raise AssertionError(f"unexpected {path}")

        with patch.object(self.client, "request", side_effect=fake_request):
            self.assertEqual(self.client.check_state("octo/demo", "abc"), "green")

        # Failing check run turns state red even when legacy status is green.
        def fake_request_red(path, method="GET", payload=None):
            if path.startswith("/repos/octo/demo/commits/abc/check-runs"):
                return {"check_runs": [
                    {"name": "pytest", "status": "completed", "conclusion": "failure"},
                ]}
            if path == "/repos/octo/demo/commits/abc/status":
                return {"statuses": [{"context": "ci/lint", "state": "success"}]}
            raise AssertionError(f"unexpected {path}")

        with patch.object(self.client, "request", side_effect=fake_request_red):
            self.assertEqual(self.client.check_state("octo/demo", "abc"), "red")

        # In-progress check run yields pending.
        def fake_request_pending(path, method="GET", payload=None):
            if path.startswith("/repos/octo/demo/commits/abc/check-runs"):
                return {"check_runs": [{"name": "build", "status": "in_progress", "conclusion": None}]}
            return {"statuses": []}

        with patch.object(self.client, "request", side_effect=fake_request_pending):
            self.assertEqual(self.client.check_state("octo/demo", "abc"), "pending")

    def test_ensure_branch_creates_git_ref_from_default(self):
        calls = []

        def fake_request(path, method="GET", payload=None):
            calls.append((method, path, payload))
            if path == "/repos/octo/demo/branches/agent%2Fwork":
                raise github.GitHubError(404, "not found")
            if path == "/repos/octo/demo":
                return {"default_branch": "main"}
            if path == "/repos/octo/demo/git/ref/heads/main":
                return {"object": {"sha": "deadbeef"}}
            if method == "POST" and path == "/repos/octo/demo/git/refs":
                return {"ref": "refs/heads/agent/work"}
            raise AssertionError(f"unexpected {method} {path}")

        with patch.object(self.client, "request", side_effect=fake_request):
            self.client.ensure_branch("octo/demo", "agent/work")

        self.assertEqual(calls[-1], ("POST", "/repos/octo/demo/git/refs", {
            "ref": "refs/heads/agent/work",
            "sha": "deadbeef",
        }))

    def test_merge_checks_authority_and_sends_put_with_sha(self):
        fleet_json = base64.b64encode(json.dumps({
            "git_authority": {"merge": "agent"},
        }).encode()).decode()
        calls = []

        def fake_request(path, method="GET", payload=None):
            calls.append((method, path, payload))
            if path.startswith("/repos/octo/demo/contents/.fleet.json"):
                return {"encoding": "base64", "content": fleet_json}
            if method == "PUT" and path == "/repos/octo/demo/pulls/7/merge":
                return {"merged": True}
            raise AssertionError(f"unexpected {method} {path}")

        with patch.object(self.client, "request", side_effect=fake_request):
            self.client.merge("octo/demo", 7, head="cafebabe")

        self.assertEqual(calls[-1], ("PUT", "/repos/octo/demo/pulls/7/merge", {
            "merge_method": "merge",
            "sha": "cafebabe",
        }))

    def test_set_risk_label_replaces_old_risk_by_name(self):
        calls = []

        def fake_request(path, method="GET", payload=None):
            calls.append((method, path, payload))
            if method == "GET" and path == "/repos/octo/demo/labels/risk%3Amedium":
                raise github.GitHubError(404, "missing")
            if method == "POST" and path == "/repos/octo/demo/labels":
                return {"name": "risk:medium"}
            if method == "GET" and path == "/repos/octo/demo/issues/9/labels":
                return [{"name": "risk:low"}, {"name": "bug"}]
            if method == "DELETE" and path == "/repos/octo/demo/issues/9/labels/risk%3Alow":
                return None
            if method == "POST" and path == "/repos/octo/demo/issues/9/labels":
                return [{"name": "risk:medium"}]
            raise AssertionError(f"unexpected {method} {path}")

        with patch.object(self.client, "request", side_effect=fake_request):
            self.client.set_risk_label("octo/demo", 9, "medium")

        self.assertIn(("DELETE", "/repos/octo/demo/issues/9/labels/risk%3Alow", None), calls)
        self.assertIn(("POST", "/repos/octo/demo/issues/9/labels", {"labels": ["risk:medium"]}), calls)

    def test_open_commit_archive_follows_codeload_without_auth_and_blocks_evil_host(self):
        seen_reqs = []

        class _FakeOpener:
            def open(self, req, timeout=30):
                seen_reqs.append(req)
                if len(seen_reqs) == 1:
                    raise urllib.error.HTTPError(
                        req.full_url, 302, "Found",
                        {"Location": "https://codeload.github.com/octo/demo/legacy.tar.gz/abc"},
                        io.BytesIO(b""),
                    )
                return _FakeResponse(b"tarball-bytes", req.full_url)

        with patch("urllib.request.build_opener", return_value=_FakeOpener()):
            resp = self.client.open_commit_archive("octo/demo", "abc")
            self.assertEqual(resp.read(), b"tarball-bytes")

        self.assertEqual(len(seen_reqs), 2)
        self.assertEqual(seen_reqs[0].get_header("Authorization"), "Bearer ghp_topsecret")
        self.assertIsNone(seen_reqs[1].get_header("Authorization"))

        class _EvilOpener:
            def open(self, req, timeout=30):
                raise urllib.error.HTTPError(
                    req.full_url, 302, "Found",
                    {"Location": "https://evil.example.com/archive.tar.gz"},
                    io.BytesIO(b""),
                )

        with patch("urllib.request.build_opener", return_value=_EvilOpener()):
            with self.assertRaisesRegex(github.GitHubError, "untrusted host"):
                self.client.open_commit_archive("octo/demo", "abc")

    def test_on_default_and_branch_sha(self):
        def fake_request(path, method="GET", payload=None):
            if path == "/repos/octo/demo":
                return {"default_branch": "main"}
            if path == "/repos/octo/demo/compare/main...sha1":
                return {"ahead_by": 0}
            if path == "/repos/octo/demo/compare/main...sha2":
                return {"ahead_by": 2}
            if path == "/repos/octo/demo/branches/main":
                return {"commit": {"sha": "abc123"}}
            raise AssertionError(f"unexpected {path}")

        with patch.object(self.client, "request", side_effect=fake_request):
            self.assertTrue(self.client.on_default("octo/demo", "sha1"))
            self.assertFalse(self.client.on_default("octo/demo", "sha2"))
            self.assertEqual(self.client.branch_sha("octo/demo", "main"), "abc123")


if __name__ == "__main__":
    unittest.main()
