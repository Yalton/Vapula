"""Owner-only settings routes: read, save with a version check, delete, models and contacts."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import broker_client
from fleet import settings as fleet_settings
from vapula import agents, config, models, server
from vapula.config import ApiClient
from vapula.store import Store
from settings_fixture import sample, write_settings


class SettingsApiCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        root = Path(self.dir.name)
        self.path = root / "fleet-settings.json"
        env = patch.dict(os.environ, {"FLEET_SETTINGS": str(self.path), "FLEET_AVATARS_DIR": str(root / "avatars"),
                                      "FLEET_VIEW_REGISTRY": str(root / "view" / "registry.json")})
        env.start()
        self.addCleanup(env.stop)
        no_broker = patch.object(broker_client, "SOCKET", root / "no-broker.sock")
        no_broker.start()
        self.addCleanup(no_broker.stop)
        write_settings(self.path)
        self.fetches = []
        self.listing = ["qwen3-coder:30b", "nemotron-lightning:128k"]
        self.store = Store(root / "m.db")
        self.wake = threading.Event()
        self.token = "vap_" + "b" * 60  # a real job-API token
        clients = (ApiClient("ancilla", hashlib.sha256(self.token.encode()).hexdigest(), ("codex",), ("o/*",)),)
        cfg = config.Config((), ("o/r",), config.hash_password("pw"), 2, api_clients=clients)
        self.app = server.App(agents.LiveConfig(cfg, self.path), self.store, MagicMock(), wake=self.wake,
                              ui_dir=None, settings_path=self.path,
                              model_list=models.ModelList(fetch=self.fetch))
        _, headers, _ = self.app.handle("POST", "/login", {"Content-Type": "application/json"},
                                        json.dumps({"password": "pw"}).encode())
        self.cookie = headers["Set-Cookie"].split(";")[0]

    def fetch(self, endpoint):
        self.fetches.append(endpoint)
        return list(self.listing)

    def call(self, method, path, body=None, headers=None):
        sent = {"Content-Type": "application/json", "Cookie": self.cookie, **(headers or {})}
        raw = json.dumps(body).encode() if body is not None else b""
        status, _, payload = self.app.handle(method, path, sent, raw)
        return status, json.loads(payload) if payload else None

    def read(self):
        """The (document, version) a client would hold after GET /api/settings."""
        body = self.call("GET", "/api/settings")[1]
        return body["settings"], body["version"]

    def put(self, document, version=None):
        version = document["version"] if version is None else version
        return self.call("PUT", "/api/settings", {"settings": document, "version": version})

    def settings(self):
        return self.read()[0]


class ReadAndSaveTests(SettingsApiCase):
    def test_get_returns_the_settings(self):
        status, body = self.call("GET", "/api/settings")
        self.assertEqual(status, 200)
        self.assertEqual((body["settings"], body["version"]), (sample(), 1))

    def test_engine_options_follow_backend_validation_and_model_defaults(self):
        with patch.dict(os.environ, {"FLEET_OPENCODE_MODEL": "new-local", "FLEET_CLAUDE_MODEL": "new-claude"}):
            options = self.call("GET", "/api/settings")[1]["engine_options"]
        self.assertEqual([entry["value"] for entry in options["engines"]],
                         [f"{runtime}/{provider}" for runtime, provider in fleet_settings.ENGINES])
        self.assertEqual([entry["model_field"] for entry in options["engines"]],
                         list(fleet_settings.ENGINES.values()))
        self.assertEqual(options["default_models"]["local"], "new-local")
        self.assertEqual(options["default_models"]["claude"], "new-claude")
        with patch.dict(fleet_settings.ENGINES, {("opencode", "example"): "model"}):
            values = [entry["value"] for entry in self.call("GET", "/api/settings")[1]["engine_options"]["engines"]]
        self.assertIn("opencode/example", values)

        raw = self.settings()
        raw["agents"][0]["engine"] = {"runtime": "unsupported", "provider": "local", "model": "x"}
        status, body = self.put(raw)
        self.assertEqual((status, body["field"]), (400, "agents.0.engine"))

    def test_get_carries_the_team_limits_the_server_enforces(self):
        # The UI reads these instead of keeping its own copies.
        limits = self.call("GET", "/api/settings")[1]["limits"]
        self.assertEqual(limits, {"team": {"repos": server.TEAM_REPOS, "builders": fleet_settings.TEAM_BUILDERS,
                                           "max_parallel": fleet_settings.TEAM_PARALLEL,
                                           "instruction_length": server.TEAM_INSTRUCTION_LIMIT}})
        self.assertEqual(limits["team"], {"repos": 5, "builders": 8, "max_parallel": 8, "instruction_length": 20000})

    def test_a_save_bumps_the_version_wakes_the_engine_and_shows_in_contacts(self):
        raw = self.settings()
        raw["agents"][0]["name"] = "  Smith "
        status, body = self.put(raw)
        self.assertEqual((status, body["version"], body["settings"]["agents"][0]["name"]), (200, 2, "Smith"))
        self.assertEqual(body["settings"]["version"], 2)
        self.assertEqual(json.loads(self.path.read_text())["version"], 2)
        self.assertTrue(self.wake.is_set())
        contacts = self.call("GET", "/api/contacts")[1]
        self.assertEqual(contacts[0]["name"], "Smith")

    def test_file_edited_trusted_labelers_survive_a_settings_page_save(self):
        """The page has no editor for them; it sends the fleet object back whole."""
        raw = sample()
        raw["fleet"]["trusted_labelers"] = ["purple-bot"]
        raw["fleet"]["repo_trusted_labelers"] = {"yalt/Vapula": ["ancilla"]}
        write_settings(self.path, raw)
        document, _ = self.read()
        self.assertEqual(document["fleet"]["repo_trusted_labelers"], {"yalt/Vapula": ["ancilla"]})
        document["fleet"]["max_direct_workers"] = 3
        status, body = self.put(document)
        self.assertEqual(status, 200)
        saved = json.loads(self.path.read_text())["fleet"]
        self.assertEqual((saved["max_direct_workers"], saved["trusted_labelers"], saved["repo_trusted_labelers"]),
                         (3, ["purple-bot"], {"yalt/Vapula": ["ancilla"]}))

    def test_a_model_the_broker_would_refuse_saves_with_a_warning(self):
        raw = self.settings()
        self.assertEqual(self.put(raw)[1]["warnings"], [])  # the shipped models, aliases included, are fine
        raw = self.settings()
        raw["agents"][2]["engine"]["model"] = "o4-mini"
        raw["agents"][3]["engine"]["models"] = {"claude": "claude-opus-9", "codex": "o3"}
        raw["agents"][0]["engine"]["model"] = "anything-local"  # the broker never sees local models
        status, body = self.put(raw)
        self.assertEqual(status, 200)
        self.assertEqual(body["settings"]["agents"][2]["engine"]["model"], "o4-mini")  # saved regardless
        self.assertEqual([w["field"] for w in body["warnings"]],
                         ["agents.2.engine.model", "agents.3.engine.models.codex"])
        self.assertIn("o4-mini", body["warnings"][0]["message"])
        self.assertIn("gpt-*", body["warnings"][0]["message"])
        raw = self.settings()
        raw["agents"][2]["engine"]["model"] = "gpt-6-sol"  # a newer generation passes (vap-a677)
        raw["agents"][3]["engine"]["models"] = {"claude": "opus", "codex": "gpt-6.1-sol"}
        self.assertEqual(self.put(raw)[1]["warnings"], [])

    def test_archived_agents_are_not_warned_about(self):
        raw = self.settings()
        raw["agents"][2]["engine"]["model"] = "gpt-6"
        raw["agents"][2]["archived"] = True
        self.assertEqual(self.put(raw)[1]["warnings"], [])

    def test_a_stale_version_gets_409_with_the_current_version(self):
        raw = self.settings()
        self.put(raw)
        status, body = self.put(raw)
        self.assertEqual(status, 409)
        self.assertEqual(body, {"error": server.CONFLICT, "version": 2})

    def test_a_bad_field_gets_400_naming_it_and_changes_nothing(self):
        raw = self.settings()
        raw["agents"][0]["engine"]["model"] = "qwen3\n"
        before = self.path.read_text()
        status, body = self.put(raw)
        self.assertEqual((status, body["field"]), (400, "agents.0.engine.model"))
        self.assertEqual(self.path.read_text(), before)
        self.assertFalse(self.wake.is_set())
        status, body = self.call("PUT", "/api/settings", {"settings": raw})
        self.assertEqual((status, body["field"]), (400, "version"))
        status, body = self.call("PUT", "/api/settings", {"settings": raw, "version": "1"})
        self.assertEqual((status, body["field"]), (400, "version"))
        status, body = self.call("PUT", "/api/settings", {"version": 1})
        self.assertEqual((status, body["field"]), (400, "settings"))

    def test_the_top_level_version_wins_over_the_documents_own(self):
        raw = self.settings()
        raw["version"] = 99
        status, body = self.put(raw, 1)
        self.assertEqual((status, body["version"]), (200, 2))
        self.assertEqual(self.put(raw, 1)[0], 409)

    def test_a_new_agent_gets_an_id_from_its_handle_and_no_avatar(self):
        raw = self.settings()
        raw["agents"].append({"name": "Anvil", "handle": "anvil", "avatar": "local-3f9a1c0b2d4e.webp",
                              "engine": {"runtime": "opencode", "provider": "local", "model": "qwen3-coder:30b"},
                              "modes": ["direct"], "archived": False})
        status, body = self.put(raw)
        saved = body["settings"]
        self.assertEqual(status, 200)
        self.assertEqual((saved["agents"][4]["id"], saved["agents"][4]["avatar"]), ("anvil", ""))
        raw = body["settings"]
        raw["agents"].append({"id": "", "name": "Anvil 2", "handle": "anvil_two", "avatar": "",
                              "engine": {"runtime": "opencode", "provider": "local", "model": "m"},
                              "modes": ["direct"], "archived": False})
        self.assertEqual(self.put(raw)[1]["settings"]["agents"][5]["id"], "anvil-two")
        raw = self.settings()
        raw["agents"].append({"name": "Bad", "handle": "Bad Handle", "avatar": "",
                              "engine": {"runtime": "opencode", "provider": "local", "model": "m"},
                              "modes": ["direct"], "archived": False})
        self.assertEqual(self.put(raw)[1]["field"], "agents.6.handle")

    def test_a_put_cannot_drop_an_agent_or_change_an_id_or_avatar(self):
        raw = self.settings()
        del raw["agents"][1]
        status, body = self.put(raw)
        self.assertEqual((status, body["field"]), (400, "agents"))
        raw = self.settings()
        raw["agents"][1]["id"] = "clio"
        status, body = self.put(raw)
        self.assertEqual((status, body["field"]), (400, "agents.1.id"))
        raw = self.settings()
        raw["agents"][1]["avatar"] = "local-3f9a1c0b2d4e.webp"  # Forge's picture
        status, body = self.put(raw)
        self.assertEqual((status, body["settings"]["agents"][1]["avatar"]), (200, ""))

    def test_settings_routes_are_owner_only(self):
        for method, path in (("GET", "/api/settings"), ("PUT", "/api/settings"),
                             ("DELETE", "/api/agents/codex"), ("GET", "/api/models")):
            with self.subTest(method=method, path=path):
                status, _, _ = self.app.handle(method, path, {"Content-Type": "application/json",
                                                              "Authorization": "Bearer vap_x"}, b"{}")
                self.assertEqual(status, 401)
        status, _ = self.call("PUT", "/api/settings", {"settings": self.settings(), "version": 1},
                              {"Content-Type": "text/plain"})
        self.assertEqual(status, 415)
        status, _ = self.call("DELETE", "/api/agents/codex", None, {"Origin": "https://evil.example",
                                                                     "Host": "messenger.lan"})
        self.assertEqual(status, 403)
        self.assertEqual(self.read()[1], 1)

    def test_a_job_api_token_cannot_read_or_change_settings(self):
        token = self.token
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
        for method, path in (("GET", "/api/settings"), ("PUT", "/api/settings"), ("GET", "/api/models"),
                             ("DELETE", "/api/agents/claude")):
            self.assertEqual(self.app.handle(method, path, headers, b"{}")[0], 401)
        self.assertEqual(self.read()[1], 1)


class UpgradeThroughTheApiTests(SettingsApiCase):
    def test_a_tab_opened_before_the_upgrade_gets_a_conflict(self):
        old = sample()
        old["fleet"]["local_small_endpoint"] = "http://mlbox:8787/v1"  # as before the retirement
        self.path.write_text(json.dumps(old))
        fleet_settings._cache.pop(self.path, None)
        with patch("sys.stderr"):  # load() announces the upgrade
            status, body = self.put(old, 1)
        self.assertEqual((status, body), (409, {"error": server.CONFLICT, "version": 2}))
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved["version"], 2)
        self.assertNotIn("local_small_endpoint", saved["fleet"])

    def test_a_stale_page_saving_the_small_endpoint_is_told_which_field(self):
        current = json.loads(self.path.read_text())
        stale = dict(current, fleet=dict(current["fleet"], local_small_endpoint="http://mlbox:8787/v1"))
        status, body = self.put(stale, current["version"])
        self.assertEqual(status, 400)
        self.assertEqual(body["field"], "fleet")


class DeleteTests(SettingsApiCase):
    def test_an_agent_with_no_threads_is_deleted(self):
        status, body = self.call("DELETE", "/api/agents/claude")
        self.assertEqual((status, body), (204, None))
        self.assertIsNone(fleet_settings.current(self.path).agent("claude"))
        self.assertEqual(self.call("DELETE", "/api/agents/claude")[0], 404)

    def test_deleting_an_agent_rewrites_the_default_team(self):
        raw = self.settings()
        raw["team"]["builders"] = ["local", "claude"]
        raw["team"]["piece_reviewer"] = "claude"
        self.assertEqual(self.put(raw)[0], 200)
        self.assertEqual(self.call("DELETE", "/api/agents/claude")[0], 204)
        team = self.settings()["team"]
        self.assertNotIn("claude", team["builders"])
        self.assertNotEqual(team["piece_reviewer"], "claude")

    def test_an_agent_with_threads_must_be_archived_instead(self):
        self.store.create_direct("claude", "o/r", "x")
        status, body = self.call("DELETE", "/api/agents/claude")
        self.assertEqual(status, 409)
        self.assertIn("archive it instead", body["error"])

    def test_an_agent_with_only_ticket_threads_is_kept(self):
        # local takes tickets, so its ticket-tier thread counts as its history
        self.store.upsert_ticket("t-fleet-worker-1", contact_tier="local", repo="o/r", title="Fix", issue=7,
                                 container="c", started_at="2026-10-05T00:00:00Z", stopped_at="")
        status, body = self.call("DELETE", "/api/agents/local")
        self.assertEqual(status, 409)
        self.assertIn("archive it instead", body["error"])
        self.assertIsNotNone(fleet_settings.current(self.path).agent("local"))

    def test_an_agent_an_api_client_uses_is_kept(self):
        status, body = self.call("DELETE", "/api/agents/codex")
        self.assertEqual(status, 409)
        self.assertIn("ancilla", body["error"])

    def test_the_last_direct_agent_cannot_be_deleted(self):
        raw = self.settings()
        for agent in raw["agents"][1:]:
            agent["archived"] = True
        self.put(raw)
        status, body = self.call("DELETE", "/api/agents/local")
        self.assertEqual(status, 400)

    def test_deleting_the_only_agent_is_refused_not_a_crash(self):
        raw = sample()
        raw["agents"] = [a for a in raw["agents"] if a["id"] == "local"]
        raw["team"] = {"lead": "local", "builders": ["local"], "piece_reviewer": "local",
                       "final_reviewer": "local", "max_parallel": 1}
        write_settings(self.path, raw)
        status, body = self.call("DELETE", "/api/agents/local")
        self.assertEqual((status, body["field"]), (400, "agents"))
        self.assertIsNotNone(fleet_settings.current(self.path).agent("local"))


class ModelsAndContactsTests(SettingsApiCase):
    def entries(self):
        return [{"id": m, "name": m} for m in self.listing]

    def test_models_come_from_the_local_endpoint(self):
        status, body = self.call("GET", "/api/models")
        self.assertEqual((status, body), (200, {"models": self.entries(), "error": ""}))
        self.assertEqual(self.fetches, ["http://172.17.0.1:8787/v1"])

    def test_the_local_endpoint_listing_is_cached(self):
        self.assertEqual(self.call("GET", "/api/models?provider=local")[0], 200)
        self.call("GET", "/api/models")
        self.assertEqual(self.fetches, ["http://172.17.0.1:8787/v1"])

    def test_any_other_provider_is_refused(self):
        for query in ("provider=frontier", "provider=local-big", "provider=LOCAL", "provider=local-small",
                      "provider=local&provider=codex"):
            with self.subTest(query=query):
                self.assertEqual(self.call("GET", f"/api/models?{query}"),
                                 (400, {"error": "provider must be local, claude or codex", "field": "provider"}))
        self.assertEqual(self.fetches, [])

    def test_claude_models_come_from_the_broker_with_aliases_first_and_are_cached(self):
        calls = []

        def fetch(provider):
            calls.append(provider)
            return [{"id": "claude-opus-5-5", "name": "Claude Opus 5.5"},
                    {"id": "claude-sonnet-5-5", "name": "Claude Sonnet 5.5"},
                    {"id": "claude-haiku-4-5-20251001", "name": "Claude Haiku 4.5"}]
        self.app.frontier_models = models.FrontierModels(fetch=fetch)
        status, body = self.call("GET", "/api/models?provider=claude")
        self.assertEqual(status, 200)
        self.assertEqual(body["error"], "")
        self.assertEqual(body["models"][:3], [
            {"id": "opus", "name": "Latest Opus (now Claude Opus 5.5)"},
            {"id": "sonnet", "name": "Latest Sonnet (now Claude Sonnet 5.5)"},
            {"id": "haiku", "name": "Latest Haiku (now Claude Haiku 4.5)"}])
        self.assertEqual([m["id"] for m in body["models"][3:]],
                         ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-4-5-20251001"])
        self.call("GET", "/api/models?provider=claude")
        self.assertEqual(calls, ["claude"])

    def test_a_broker_failure_is_an_error_reply_cached_briefly(self):
        now, calls = [0.0], []

        def fetch(provider):
            calls.append(provider)
            raise RuntimeError("broker unavailable")
        self.app.frontier_models = models.FrontierModels(fetch=fetch, clock=lambda: now[0])
        self.assertEqual(self.call("GET", "/api/models?provider=claude"),
                         (200, {"models": [], "error": "could not list models: broker unavailable"}))
        self.call("GET", "/api/models?provider=claude")
        self.assertEqual(len(calls), 1)
        now[0] = 31.0
        self.call("GET", "/api/models?provider=claude")
        self.assertEqual(len(calls), 2)

    def test_codex_models_come_from_the_broker_without_aliases_and_are_cached(self):
        calls = []

        def fetch(provider):
            calls.append(provider)
            return [{"id": "gpt-6-sol", "name": "GPT-6-Sol"}, {"id": "gpt-5.6-terra", "name": "GPT-5.6-Terra"}]
        self.app.frontier_models = models.FrontierModels(fetch=fetch)
        expected = (200, {"models": [{"id": "gpt-6-sol", "name": "GPT-6-Sol"},
                                     {"id": "gpt-5.6-terra", "name": "GPT-5.6-Terra"}], "error": ""})
        self.assertEqual(self.call("GET", "/api/models?provider=codex"), expected)
        self.assertEqual(self.call("GET", "/api/models?provider=codex"), expected)
        self.assertEqual(calls, ["codex"])

    def test_contact_labels_use_cached_display_names_and_never_wait_for_the_network(self):
        calls = []

        def fetch(provider):
            calls.append(provider)
            return ([{"id": "claude-opus-5-5", "name": "Claude Opus 5.5"}] if provider == "claude"
                    else [{"id": "gpt-5.6-terra", "name": "GPT-5.6-Terra"}])
        self.app.frontier_models = models.FrontierModels(fetch=fetch)
        self.app.cfg.model_label = self.app.frontier_models.label
        self.app.frontier_models.warm = lambda: None  # no background thread here
        labels = lambda: {c["id"]: c["engine"] for c in self.call("GET", "/api/contacts")[1]}
        self.assertEqual(labels()["claude"], "Claude Code · claude · opus")  # cold cache: the raw id
        self.assertEqual(calls, [])
        self.call("GET", "/api/models?provider=claude")
        self.assertEqual(labels()["claude"], "Claude Code · claude · Opus 5.5 (latest)")
        self.assertEqual(labels()["frontier"], "Auto · frontier · Opus 5.5 (latest) / gpt-5.6-terra")
        self.call("GET", "/api/models?provider=codex")
        self.assertEqual(labels()["frontier"], "Auto · frontier · Opus 5.5 (latest) / GPT-5.6-Terra")

    def test_a_normally_built_app_labels_contacts_from_its_own_warmed_cache(self):
        fake = lambda request, socket_path=None, timeout=10: {"models": [{"id": "claude-opus-5-5", "name": "Claude Opus 5.5"}]}
        with patch.object(broker_client, "call", fake):
            app = server.App(self.app.cfg, self.store, MagicMock(), wake=self.wake, ui_dir=None,
                             settings_path=self.path, model_list=models.ModelList(fetch=self.fetch))
            app.frontier_models.warm = lambda: None  # warm it by hand below, no background thread
            app.frontier_models.claude()
        _, headers, _ = app.handle("POST", "/login", {"Content-Type": "application/json"},
                                   json.dumps({"password": "pw"}).encode())
        sent = {"Content-Type": "application/json", "Cookie": headers["Set-Cookie"].split(";")[0]}
        _, _, payload = app.handle("GET", "/api/contacts", sent, b"")
        labels = {c["id"]: c["engine"] for c in json.loads(payload)}
        self.assertEqual(labels["claude"], "Claude Code · claude · Opus 5.5 (latest)")

    def test_labels_follow_the_app_when_its_models_cache_is_replaced(self):
        self.app.frontier_models = models.FrontierModels(
            fetch=lambda provider: [{"id": "claude-opus-5-5", "name": "Claude Opus 5.5"}])
        self.app.frontier_models.warm = lambda: None
        self.app.frontier_models.claude()
        labels = {c["id"]: c["engine"] for c in self.call("GET", "/api/contacts")[1]}
        self.assertEqual(labels["claude"], "Claude Code · claude · Opus 5.5 (latest)")

    def test_contacts_warm_the_cache_in_the_background(self):
        fetched = threading.Event()
        self.app.frontier_models = models.FrontierModels(
            fetch=lambda provider: fetched.set() or [{"id": "claude-opus-5-5", "name": "Claude Opus 5.5"}])
        self.call("GET", "/api/contacts")
        self.assertTrue(fetched.wait(5))

    def test_contacts_carry_handle_avatar_url_and_engine(self):
        forge = self.call("GET", "/api/contacts")[1][0]
        self.assertEqual((forge["handle"], forge["avatar"], forge["engine"]),
                         ("forge", "/avatars/local-3f9a1c0b2d4e.webp", "OpenCode · local · ornith-1.5-q4"))
        clio = self.call("GET", "/api/contacts")[1][1]
        self.assertEqual(clio["avatar"], "")

    def test_archived_agents_stay_listed_marked_archived_and_still_refuse_tasks(self):
        raw = self.settings()
        raw["agents"][1]["archived"] = True
        self.put(raw)
        listed = {c["id"]: c for c in self.call("GET", "/api/contacts")[1]}
        self.assertTrue(listed["claude"]["archived"])
        self.assertFalse(listed["local"]["archived"])
        status, body = self.call("POST", "/api/contacts/claude/threads", {"repo": "o/r", "instruction": "x"})
        self.assertEqual((status, body), (403, {"error": "Clio is archived"}))
        raw = self.settings()
        raw["agents"][2]["archived"] = True
        self.put(raw)
        status, _, body = self.app.handle(
            "POST", "/api/v1/jobs", {"Content-Type": "application/json", "Authorization": f"Bearer {self.token}"},
            json.dumps({"contact": "codex", "repo": "o/r", "instruction": "x"}).encode())
        self.assertEqual((status, json.loads(body)), (403, {"error": "Vector is archived"}))


class FrontierModelsRaceTests(unittest.TestCase):
    def test_concurrent_callers_share_one_broker_fetch(self):
        inside, release, calls = threading.Event(), threading.Event(), []

        def slow(provider):
            calls.append(provider)
            inside.set()
            release.wait(5)
            return [{"id": "claude-opus-5-5", "name": "Claude Opus 5.5"}]
        frontier = models.FrontierModels(fetch=slow)
        results = []
        first = threading.Thread(target=lambda: results.append(frontier.claude()))
        first.start()
        self.assertTrue(inside.wait(5))
        second = threading.Thread(target=lambda: results.append(frontier.claude()))
        second.start()
        frontier.warm()  # the warm-up thread joins the same wait
        time.sleep(0.2)  # let the second caller reach the lock
        release.set()
        first.join(5)
        second.join(5)
        deadline = time.monotonic() + 5
        while frontier._warming and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(calls.count("claude"), 1)  # warm() then lists codex as well
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0], results[1])

    def test_warm_uses_the_socket_current_when_it_was_called(self):
        seen, started = [], []

        def fake_call(request, socket_path=None, timeout=10):
            seen.append(socket_path)
            return {"models": []}

        class Deferred:  # holds the thread so the socket can change before it runs
            def __init__(self, target, daemon=None):
                started.append(target)

            def start(self):
                pass
        frontier = models.FrontierModels()
        with patch.object(broker_client, "SOCKET", Path("/first.sock")), \
                patch.object(broker_client, "call", fake_call), patch.object(models.threading, "Thread", Deferred):
            frontier.warm()
        with patch.object(broker_client, "SOCKET", Path("/second.sock")), patch.object(broker_client, "call", fake_call):
            started[0]()
        self.assertEqual(seen, [Path("/first.sock")] * 2)  # the claude and codex lists


class ModelListTests(unittest.TestCase):
    def test_successes_are_cached_for_the_ttl_and_failures_are_not(self):
        now, calls = [0.0], []

        def fetch(endpoint):
            calls.append(endpoint)
            if len(calls) == 1:
                raise OSError("connection refused")
            return ["a"]

        listing = models.ModelList(fetch=fetch, ttl=60.0, clock=lambda: now[0])
        failed = listing.get("http://h/v1")
        self.assertEqual(failed["models"], [])
        self.assertIn("connection refused", failed["error"])
        self.assertEqual(listing.get("http://h/v1"), {"models": [{"id": "a", "name": "a"}], "error": ""})
        now[0] = 59.0
        listing.get("http://h/v1")
        self.assertEqual(len(calls), 2)
        now[0] = 61.0
        listing.get("http://h/v1")
        self.assertEqual(len(calls), 3)

    def test_fetch_models_reads_the_openai_listing(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(
            {"data": [{"id": "b"}, {"id": "a"}, {"id": "b"}, {"name": "no id"}]}).encode()
        with patch("urllib.request.urlopen", return_value=response) as urlopen:
            self.assertEqual(models.fetch_models("http://172.17.0.1:8787/v1"), ["a", "b"])
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "http://172.17.0.1:8787/v1/models")
        self.assertEqual(request.get_header("Authorization"), "Bearer headroom-local")
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 5)
        with patch("urllib.request.urlopen", return_value=response) as urlopen:
            models.fetch_models("http://mlbox:11434/v1")
        self.assertIsNone(urlopen.call_args.args[0].get_header("Authorization"))


    def test_an_oversized_reply_is_a_failure_and_is_not_cached(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b"x" * (models.MAX_LISTING + 1)
        with patch("urllib.request.urlopen", return_value=response):
            listing = models.ModelList()
            result = listing.get("http://h/v1")
        self.assertEqual(result["models"], [])
        self.assertIn("too large", result["error"])
        response.__enter__.return_value.read.assert_called_with(models.MAX_LISTING + 1)
        self.assertEqual(listing._cache, {})


if __name__ == "__main__":
    unittest.main()
