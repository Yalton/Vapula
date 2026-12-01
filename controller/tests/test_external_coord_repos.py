"""Tests for provider-agnostic external Git repository registration (vap-x0f5)."""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vapula import config, server  # noqa: E402
from vapula.gitea import GiteaError  # noqa: E402
from vapula.store import Store  # noqa: E402


class ExternalCoordRepoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "vapula.db")
        self.any_token = "any-repo-secret"
        self.scoped_token = "scoped-repo-secret"
        principals = (
            config.CoordinationPrincipal(
                id="claude-local",
                token_sha256=hashlib.sha256(self.any_token.encode()).hexdigest(),
                repos=("acme/*",),
                scopes=("register", "discover", "message", "message:any-repo"),
            ),
            config.CoordinationPrincipal(
                id="scoped-agent",
                token_sha256=hashlib.sha256(self.scoped_token.encode()).hexdigest(),
                repos=("acme/*", "github.com/octocat/*"),
                scopes=("register", "discover", "message"),
            ),
        )
        coord = config.CoordinationConfig(enabled=True, principals=principals)
        cfg = config.Config((), (), "x:y", coordination=coord)
        self.resolver_calls = []

        def fake_resolve(repo):
            self.resolver_calls.append(repo)
            if repo == "acme/allowed":
                return "acme/allowed"
            raise GiteaError(404, "not found")

        self.app = server.App(cfg, self.store, engine=None, wake=threading.Event(), ui_dir=None,
                              resolve_coord_repo=fake_resolve)

    def _register(self, token, repo):
        body = json.dumps({
            "schemaVersion": 1,
            "instanceId": f"inst-{repo}",
            "runtime": "claude-code",
            "repository": repo,
            "model": {"provider": "anthropic", "id": "claude-opus-5-5"},
            "capabilities": {},
        }).encode()
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        status, _hdrs, payload = self.app.handle("POST", "/api/v1/coordination/sessions", headers, body)
        return status, json.loads(payload)

    def test_any_repo_principal_registers_external_git_providers_without_forgejo(self):
        status, data = self._register(self.any_token, "Git-SSH.Misato.Dev/tony/exampleapp")
        self.assertEqual(status, 201, data)
        self.assertEqual(self.resolver_calls, [])
        row = self.store.coordination_session_by_id(data["sessionId"])
        self.assertEqual(row["repo"], "git-ssh.misato.dev/tony/exampleapp")

        status2, data2 = self._register(self.any_token, "github.com/octocat/hello-world")
        self.assertEqual(status2, 201, data2)
        self.assertEqual(self.resolver_calls, [])

    def test_scoped_principal_requires_matching_external_repo_glob(self):
        status_ok, data_ok = self._register(self.scoped_token, "github.com/octocat/hello-world")
        self.assertEqual(status_ok, 201, data_ok)
        self.assertEqual(self.resolver_calls, [])

        status_deny, data_deny = self._register(self.scoped_token, "bitbucket.org/other/repo")
        self.assertEqual(status_deny, 403, data_deny)

    def test_forgejo_owner_name_still_uses_resolver_and_auth(self):
        status_ok, _ = self._register(self.any_token, "acme/allowed")
        self.assertEqual(status_ok, 201)
        self.assertEqual(self.resolver_calls, ["acme/allowed"])

        status_404, _ = self._register(self.any_token, "acme/missing")
        self.assertEqual(status_404, 404)


if __name__ == "__main__":
    unittest.main()
