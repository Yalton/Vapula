"""vapula.bootstrap: first-run config and credentials, created once, never overwritten."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
import unittest.mock
import urllib.error
from pathlib import Path

from vapula import bootstrap, config


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def gitea(login="fleet-bot", *, status=None, seen=None):
    def opener(request, timeout):
        url = request if isinstance(request, str) else request.full_url
        if seen is not None:
            seen.append((url, None if isinstance(request, str) else request.get_header("Authorization")))
        if status:
            raise urllib.error.HTTPError(url, status, "no", {}, None)
        return FakeResponse(json.dumps({"login": login, "permissions": {"push": True}}).encode())
    return opener


ALL_SCOPES = {"read:user", "write:issue", "write:repository", "write:organization"}


class FakeGitea:
    """A Gitea API that checks token scopes the way routers/api/v1 does."""

    def __init__(self):
        self.users = {"root": {"login": "root", "is_admin": True, "source_id": 0}}
        self.passwords = {}
        self.tokens = {"admin-token": ("root", {"write:admin", "write:repository", "read:user"}),
                       "bot-token-123": ("fleet-bot", set(ALL_SCOPES))}
        self.users["fleet-bot"] = {"login": "fleet-bot", "is_admin": False, "source_id": 0}
        self.repos = {"acme/app": {"fleet-bot": "write"}, "acme-bot/fleet-ops": {"fleet-bot": "write"}}
        self.calls = []
        self.created = []

    @staticmethod
    def category(path):
        if path.startswith("/admin"):
            return "admin"
        if path.startswith("/orgs"):
            return "organization"
        if path.startswith(("/user", "/users")) and "/tokens" not in path:
            return "user"
        parts = path.split("/")
        if path.startswith("/repos/issues") or (len(parts) > 4 and parts[4] in ("issues", "labels")):
            return "issue"
        return "repository"

    def handle(self, method, path, auth, payload):
        user = None
        if auth and auth.startswith("token "):
            if auth[6:] not in self.tokens:
                return 401, {"message": "invalid token"}
            user, scopes = self.tokens[auth[6:]]
            category = self.category(path)
            if category and not ({f"write:{category}"} | ({f"read:{category}"} if method == "GET" else set())) & scopes:
                level = "read" if method == "GET" else "write"
                return 403, {"message": "token does not have at least one of required scope(s), "
                                        f"required=[{level}:{category}], token scope={','.join(sorted(scopes))}"}
        elif auth and auth.startswith("Basic "):
            name, password = base64.b64decode(auth[6:]).decode().split(":", 1)
            if self.passwords.get(name) != password:
                return 401, {"message": "bad password"}
            user = name
        me = self.users.get(user)
        parts = path.split("/")
        if path == "/user":
            return (200, dict(me)) if me else (401, {"message": "no"})
        if path.startswith("/users/") and len(parts) == 3:
            found = self.users.get(parts[2])
            return (200, dict(found)) if found else (404, {"message": "not found"})
        if path.startswith("/users/") and parts[3] == "tokens" and method == "POST":
            if not auth.startswith("Basic ") or user != parts[2]:
                return 401, {"message": "auth required"}
            token = f"minted-{len(self.created)}-0123456789abcdef"
            self.tokens[token] = (user, set(payload["scopes"]))
            self.created.append(payload)
            return 201, {"name": payload["name"], "sha1": token, "scopes": payload["scopes"]}
        if path.startswith("/admin/users"):
            if not (me or {}).get("is_admin"):
                return 403, {"message": "admin only"}
            if method == "POST":
                self.users[payload["username"]] = {"login": payload["username"], "is_admin": False, "source_id": 0}
                self.passwords[payload["username"]] = payload["password"]
                self.created.append(payload)
                return 201, {"login": payload["username"]}
            if method == "PATCH":
                self.passwords[parts[3]] = payload["password"]
                self.created.append(payload)
                return 200, {"login": parts[3]}
        if path.startswith("/orgs/"):
            return 404, {"message": "org not found"}
        if path.startswith("/repos/") and len(parts) >= 4:
            repo = f"{parts[2]}/{parts[3]}"
            if repo not in self.repos:
                return 404, {"message": "repo not found"}
            collaborators = self.repos[repo]
            if len(parts) == 4 and method == "GET":
                if not (me or {}).get("is_admin") and user not in collaborators:
                    return 404, {"message": "repo not found"}
                push = (me or {}).get("is_admin") or collaborators.get(user) in ("write", "admin")
                return 200, {"full_name": repo, "permissions": {"push": bool(push)}}
            if len(parts) >= 6 and parts[4] == "collaborators":
                if len(parts) == 7 and method == "GET":
                    return 200, {"permission": collaborators.get(parts[5], "none")}
                if method == "PUT":
                    collaborators[parts[5]] = payload["permission"]
                    self.created.append({"collaborator": parts[5], "repo": repo})
                    return 204, None
            if parts[4:] in (["issues", "0"], ["pulls", "0"]):
                return 404, {"message": "not found"}
        return 500, {"message": f"unexpected {method} {path}"}

    def __call__(self, request, timeout):
        if isinstance(request, str):
            self.calls.append(("GET", request, None))
            return FakeResponse(b"ok")
        method = request.get_method()
        path = request.full_url.split("/api/v1", 1)[1].split("?", 1)[0]
        payload = json.loads(request.data) if request.data else None
        auth = request.get_header("Authorization")
        self.calls.append((method, path, auth))
        status, body = self.handle(method, path, auth, payload)
        raw = json.dumps(body).encode() if body is not None else b""
        if status >= 400:
            raise urllib.error.HTTPError(request.full_url, status, "error", {}, io.BytesIO(raw))
        response = FakeResponse(raw)
        response.status = status
        return response

    def writes(self):
        """Calls that could change something: everything but GETs and the index-0/org probes."""
        return [(m, p) for m, p, _ in self.calls if m != "GET"
                and not p.endswith(("/issues/0", "/pulls/0")) and p != bootstrap.ORG_PROBE]


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        (self.home / ".config/agent-fleet").mkdir(parents=True)
        (self.home / ".config/agent-fleet/install.env").write_text(
            "GITEA_URL=https://gitea.example.net\nVAPULA_PORT=8800\nFLEET_OPS_REPO=acme-bot/fleet-ops\n")
        self.secrets = self.root / "secrets"
        self.secrets.mkdir()
        (self.secrets / "bot").write_text("bot-token-123\n")
        (self.secrets / "password").write_text("correct horse\n")
        env = {k: v for k, v in os.environ.items() if k not in ("VAPULA_CONFIG", "GITEA_URL", "FLEET_OPS_REPO")}
        patcher = unittest.mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def bootstrap(self, *extra, opener=None, run=None):
        args = ["--bot-token-file", str(self.secrets / "bot"), "--password-file", str(self.secrets / "password"),
                *extra]
        return bootstrap.main(args, home=self.home, opener=opener or gitea(),
                              run=run or (lambda *a, **k: subprocess.CompletedProcess(a, 0)))

    def test_a_new_host_gets_a_valid_config_and_private_token_files(self):
        fake = FakeGitea()
        self.assertEqual(self.bootstrap("--repo", "acme/app", opener=fake), 0)
        self.assertEqual(fake.calls[0], ("GET", "/user", "token bot-token-123"))
        self.assertIn(("GET", "/repos/acme/app", "token bot-token-123"), fake.calls)
        self.assertIn(("GET", "/repos/acme-bot/fleet-ops", "token bot-token-123"), fake.calls)
        self.assertEqual(fake.writes(), [])  # the checks change nothing
        path = self.home / ".config/vapula/config.json"
        cfg = config.load(path)
        self.assertEqual([c.id for c in cfg.contacts], ["local"])
        self.assertEqual(cfg.repos, ("acme/app",))
        self.assertTrue(config.check_password(cfg.password_scrypt, "correct horse"))
        for secret in (path, self.home / ".config/agent-fleet/gitea-token", self.home / ".config/vapula/gitea-token"):
            with self.subTest(secret):
                self.assertEqual(secret.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.home / ".config/vapula/gitea-token").read_text(), "bot-token-123\n")
        self.assertNotIn("correct horse", path.read_text())
        for directory in (".local/state/vapula", "agent-fleet/avatars", "openhands/projects"):
            self.assertTrue((self.home / directory).is_dir(), directory)
        self.assertEqual((self.home / ".config/vapula").stat().st_mode & 0o777, 0o700)

    def test_existing_files_are_kept_byte_for_byte(self):
        (self.home / ".config/vapula").mkdir(parents=True)
        existing = {self.home / ".config/vapula/config.json":
                    json.dumps({"contacts": [{"id": "x", "name": "X", "tier": "local", "modes": ["direct"]}],
                                "password_scrypt": config.hash_password("old password")}),
                    self.home / ".config/agent-fleet/gitea-token": "old-bot\n",
                    self.home / ".config/vapula/gitea-token": "old-vapula\n"}
        for path, text in existing.items():
            path.write_text(text)
        seen = []
        self.assertEqual(bootstrap.main([], home=self.home, opener=gitea(seen=seen)), 0)
        for path, text in existing.items():
            self.assertEqual(path.read_text(), text)
        self.assertEqual(seen, [])  # nothing new to check

    def test_a_separate_vapula_token(self):
        (self.secrets / "vapula").write_text("vapula-token\n")
        self.bootstrap("--vapula-token-file", str(self.secrets / "vapula"))
        self.assertEqual((self.home / ".config/vapula/gitea-token").read_text(), "vapula-token\n")
        self.assertEqual((self.home / ".config/agent-fleet/gitea-token").read_text(), "bot-token-123\n")

    def checked(self, fake, *extra):
        """bootstrap's SystemExit and stderr when its checks fail; asserts nothing was written."""
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as caught:
            self.bootstrap("--repo", "acme/app", *extra, opener=fake)
        self.assertIn("nothing was written or started", str(caught.exception))
        self.assertFalse((self.home / ".config/agent-fleet/gitea-token").exists())
        self.assertFalse((self.home / ".config/vapula/config.json").exists())
        self.assertEqual(fake.writes(), [])
        return err.getvalue()

    def test_each_missing_scope_is_named_with_the_token_page(self):
        for scope in sorted(ALL_SCOPES):
            with self.subTest(scope):
                fake = FakeGitea()
                fake.tokens["bot-token-123"] = ("fleet-bot", ALL_SCOPES - {scope})
                if scope == "read:user":
                    with self.assertRaisesRegex(SystemExit, "lacks the read:user scope"):
                        self.bootstrap("--repo", "acme/app", opener=fake)
                    continue
                err = self.checked(fake)
                self.assertIn(f"the bot token lacks the {scope} scope", err)
                self.assertIn("https://gitea.example.net/user/settings/applications", err)
                self.assertNotIn("bot-token-123", err)
                self.assertEqual(err.count("lacks"), 1, err)

    def test_a_read_only_repository_scope_is_caught_by_the_write_probe(self):
        fake = FakeGitea()
        fake.tokens["bot-token-123"] = ("fleet-bot", {"read:user", "write:issue", "read:repository",
                                                      "write:organization"})
        self.assertIn("lacks the write:repository scope", self.checked(fake))

    def test_a_separate_vapula_token_does_not_need_the_organization_scope(self):
        fake = FakeGitea()
        fake.tokens["bot-token-123"] = ("fleet-bot", ALL_SCOPES - {"write:organization"})
        (self.secrets / "vapula").write_text("vapula-token\n")
        self.assertEqual(self.bootstrap("--repo", "acme/app", "--vapula-token-file", str(self.secrets / "vapula"),
                                        opener=fake), 0)
        self.assertNotIn(bootstrap.ORG_PROBE, [path for _, path, _ in fake.calls])

    def test_a_missing_ops_repository_is_named(self):
        fake = FakeGitea()
        del fake.repos["acme-bot/fleet-ops"]
        err = self.checked(fake)
        self.assertIn("the watchdog's FLEET_OPS_REPO acme-bot/fleet-ops does not exist", err)

    def test_an_unset_ops_repository_is_named(self):
        (self.home / ".config/agent-fleet/install.env").write_text("GITEA_URL=https://gitea.example.net\n")
        self.assertIn("FLEET_OPS_REPO is not set", self.checked(FakeGitea()))

    def test_no_push_permission_names_the_collaboration_page(self):
        fake = FakeGitea()
        fake.repos["acme/app"]["fleet-bot"] = "read"
        err = self.checked(fake)
        self.assertIn("fleet-bot cannot push to repository acme/app", err)
        self.assertIn("https://gitea.example.net/acme/app/settings/collaboration", err)
        self.assertNotIn("fleet-ops", err)

    def test_a_missing_scratch_repository_is_named(self):
        fake = FakeGitea()
        del fake.repos["acme/app"]
        self.assertIn("repository acme/app does not exist", self.checked(fake))

    def test_a_refused_token_writes_nothing(self):
        with self.assertRaises(SystemExit) as caught:
            self.bootstrap(opener=gitea(status=401))
        self.assertIn("refused the bot token (HTTP 401)", str(caught.exception))
        self.assertFalse((self.home / ".config/agent-fleet/gitea-token").exists())
        self.assertFalse((self.home / ".config/vapula/config.json").exists())

    def test_without_a_gitea_url_it_says_to_deploy_first(self):
        (self.home / ".config/agent-fleet/install.env").unlink()
        with self.assertRaisesRegex(SystemExit, "deploy first"):
            self.bootstrap()
        self.assertEqual(self.bootstrap("--offline"), 0)

    def test_a_short_password_is_refused(self):
        (self.secrets / "password").write_text("short\n")
        with self.assertRaisesRegex(SystemExit, "at least 8"):
            self.bootstrap()
        self.assertFalse((self.home / ".config/vapula/config.json").exists())

    def test_secrets_are_never_taken_from_a_pipe(self):
        with unittest.mock.patch("sys.stdin", io.StringIO("bot-token\n")):
            with self.assertRaisesRegex(SystemExit, "pass it in a file or run interactively"):
                bootstrap.main([], home=self.home, opener=gitea())

    def test_start_enables_vapula_and_waits_until_it_answers(self):
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0)
        seen = []
        self.assertEqual(self.bootstrap("--start", opener=gitea(seen=seen), run=run), 0)
        self.assertEqual(calls, [["systemctl", "--user", "enable", "--now", "vapula.service"],
                                 ["systemctl", "--user", "enable", "--now",
                                  "agent-fleet-scan.timer", "agent-fleet-watchdog.timer"]])
        self.assertIn(("http://127.0.0.1:8800/", None), seen)

    def test_a_service_that_will_not_start_names_the_journal(self):
        with self.assertRaisesRegex(SystemExit, "journalctl --user -u vapula.service"):
            self.bootstrap("--start", run=lambda argv, **k: subprocess.CompletedProcess(argv, 1))

    def test_bad_repo_names_are_refused(self):
        with self.assertRaises(SystemExit):
            self.bootstrap("--repo", "no-slash")


class BotTests(unittest.TestCase):
    """python3 -m vapula.bootstrap bot: the bot account, its token and its access."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        (self.home / ".config/agent-fleet").mkdir(parents=True)
        (self.home / ".config/agent-fleet/install.env").write_text(
            "GITEA_URL=https://gitea.example.net\nFLEET_OPS_REPO=acme-bot/fleet-ops\n")
        self.admin_file = self.root / "admin-token"
        self.admin_file.write_text("admin-token\n")
        self.admin_file.chmod(0o600)
        self.token_file = self.home / ".config/agent-fleet/gitea-token"
        self.fake = FakeGitea()
        del self.fake.users["fleet-bot"]
        del self.fake.tokens["bot-token-123"]
        for collaborators in self.fake.repos.values():
            collaborators.clear()
        env = {k: v for k, v in os.environ.items() if k not in ("GITEA_URL", "FLEET_OPS_REPO")}
        patcher = unittest.mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def bot(self, *extra, admin=True):
        args = ["bot", "--bot", "fleet-bot", "--repo", "acme/app",
                *(["--admin-token-file", str(self.admin_file)] if admin else []), *extra]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = bootstrap.main(args, home=self.home, opener=self.fake)
        self.output = out.getvalue() + err.getvalue()
        return code

    def secrets_seen(self):
        return [p.get("password") for p in self.fake.created if p.get("password")] + list(self.fake.tokens)

    def assert_no_secret_printed(self):
        for secret in self.secrets_seen():
            self.assertNotIn(secret, self.output)

    def test_from_scratch_creates_the_user_token_and_access(self):
        self.assertEqual(self.bot(), 0, self.output)
        user = self.fake.created[0]
        self.assertEqual(user["username"], "fleet-bot")
        self.assertIs(user["must_change_password"], False)
        self.assertGreaterEqual(len(user["password"]), 32)
        self.assertEqual(self.fake.repos, {"acme/app": {"fleet-bot": "write"},
                                           "acme-bot/fleet-ops": {"fleet-bot": "write"}})
        minted = [p for p in self.fake.created if "scopes" in p]
        self.assertEqual(len(minted), 1)
        self.assertEqual(sorted(minted[0]["scopes"]), sorted(ALL_SCOPES))
        self.assertEqual(sorted(minted[0]["scopes"]), sorted(bootstrap.MINTED_SCOPES))
        token_calls = [auth for method, path, auth in self.fake.calls if path == "/users/fleet-bot/tokens"]
        self.assertTrue(token_calls[0].startswith("Basic "))
        token = self.token_file.read_text().strip()
        self.assertEqual(self.fake.tokens[token][0], "fleet-bot")
        self.assertEqual(self.token_file.stat().st_mode & 0o777, 0o600)
        self.assert_no_secret_printed()
        self.assertIn("created the Gitea user fleet-bot", self.output)
        self.assertIn("fleet-bot is ready", self.output)
        self.assertIn("owner-gitea-token", self.output)  # the pointer to per-scan grants

    def test_a_rerun_changes_nothing_and_says_so(self):
        self.assertEqual(self.bot(), 0, self.output)
        before = self.token_file.read_text()
        self.fake.calls.clear()
        created = len(self.fake.created)
        self.assertEqual(self.bot(), 0, self.output)
        self.assertEqual(self.token_file.read_text(), before)
        self.assertEqual(len(self.fake.created), created)
        self.assertEqual(self.fake.writes(), [])
        self.assertIn("already set up; nothing changed", self.output)

    def test_a_non_admin_token_prints_the_steps_and_changes_nothing(self):
        self.fake.users["root"]["is_admin"] = False
        self.assertEqual(self.bot(), 1)
        self.assertIn("root, who is not a site administrator", self.output)
        for url in ("https://gitea.example.net/-/admin/users/new",
                    "https://gitea.example.net/user/settings/applications",
                    "https://gitea.example.net/acme/app/settings/collaboration",
                    "https://gitea.example.net/acme-bot/fleet-ops/settings/collaboration"):
            self.assertIn(url, self.output)
        for scope in bootstrap.MINTED_SCOPES:
            self.assertIn(scope, self.output)
        self.assertEqual(self.fake.writes(), [])
        self.assertFalse(self.token_file.exists())
        self.assertNotIn("admin-token", self.output)

    def test_without_an_admin_token_it_prints_the_steps(self):
        self.assertEqual(self.bot(admin=False), 1)
        self.assertIn("no --admin-token-file", self.output)
        self.assertEqual(self.fake.calls, [])

    def test_an_admin_token_file_others_can_read_is_refused(self):
        self.admin_file.chmod(0o644)
        with self.assertRaisesRegex(SystemExit, "readable by others"):
            self.bot()
        self.assertEqual(self.fake.calls, [])

    def test_another_token_in_the_file_is_kept_unless_replace(self):
        self.fake.users["other"] = {"login": "other", "is_admin": False, "source_id": 0}
        self.fake.tokens["other-token"] = ("other", set(ALL_SCOPES))
        self.token_file.write_text("other-token\n")
        self.token_file.chmod(0o600)
        with self.assertRaisesRegex(SystemExit, "pass --replace"):
            self.bot()
        self.assertEqual(self.token_file.read_text(), "other-token\n")
        self.assertEqual(self.bot("--replace"), 0, self.output)
        self.assertNotEqual(self.token_file.read_text(), "other-token\n")
        self.assertEqual(self.token_file.stat().st_mode & 0o777, 0o600)
        self.assert_no_secret_printed()

    def test_an_existing_bot_needs_reset_password_for_a_new_token(self):
        self.fake.users["fleet-bot"] = {"login": "fleet-bot", "is_admin": False, "source_id": 0}
        self.assertEqual(self.bot(), 1)
        self.assertIn("--reset-password", self.output)
        self.assertFalse(self.token_file.exists())
        self.assertEqual(self.bot("--reset-password"), 0, self.output)
        self.assertTrue(self.token_file.exists())
        self.assertIn("set a new random password", self.output)
        self.assert_no_secret_printed()

    def test_an_administrator_is_never_made_the_bot(self):
        self.fake.users["fleet-bot"] = {"login": "fleet-bot", "is_admin": True, "source_id": 0}
        with self.assertRaisesRegex(SystemExit, "ordinary account"):
            self.bot("--reset-password")
        self.assertEqual(self.fake.writes(), [])


if __name__ == "__main__":
    unittest.main()
