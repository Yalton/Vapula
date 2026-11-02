"""Vapula's live view of the fleet settings: contacts, limits, engines and startup."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import broker_client
from fleet import settings as fleet_settings
from fleet.settings import ResolvedEngine
from vapula import __main__ as entry
from vapula import agents, apitoken, config, server, tickets
from vapula.store import Store
from settings_fixture import sample, with_pip, write_settings


class LiveSettingsCase(unittest.TestCase):
    """A temp settings file (the sample's four agents) and a config.json without contacts."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        root = Path(self.dir.name)
        self.path = root / "fleet-settings.json"
        self.messenger = root / "config.json"
        self.messenger.write_text(json.dumps({"password_scrypt": config.hash_password("pw"),
                                              "repos": ["o/r"], "max_direct_workers": 9}))
        env = patch.dict(os.environ, {"FLEET_SETTINGS": str(self.path),
                                      "VAPULA_CONFIG": str(self.messenger),
                                      "FLEET_AVATARS_DIR": str(root / "avatars"),
                                      "VAPULA_UI": str(root / "ui"),
                                      "FLEET_VIEW_REGISTRY": str(root / "view" / "registry.json")})
        env.start()
        self.addCleanup(env.stop)
        write_settings(self.path)

    def write(self, change):
        """Save the current settings after *change(raw)*, as the settings page would."""
        current = fleet_settings.current(self.path)
        raw = current.to_json()
        change(raw)
        return fleet_settings.save(raw, current.version, self.path)


class ContactTests(unittest.TestCase):
    def test_agents_map_to_todays_contact_tiers(self):
        settings = fleet_settings.validate(sample())
        got = {a.id: agents.contact(a) for a in settings.agents}
        self.assertEqual((got["local"].tier, got["local"].provider), ("local", None))
        self.assertEqual((got["claude"].tier, got["claude"].provider), ("frontier", "claude"))
        self.assertEqual((got["codex"].tier, got["codex"].provider), ("frontier", "codex"))
        self.assertEqual((got["frontier"].tier, got["frontier"].provider), ("frontier", None))
        local = got["local"]
        self.assertEqual((local.name, local.handle, local.avatar, local.modes, local.archived),
                         ("Forge", "forge", "local-3f9a1c0b2d4e.webp", ("direct", "tickets"), False))
        self.assertEqual(local.engine, "OpenCode · local · ornith-1.5-q4")

    def test_the_usage_gate_setting_reaches_the_contact_and_a_job_can_override_it(self):
        raw = sample()
        raw["agents"][1]["past_usage_gate"] = True
        settings = fleet_settings.validate(raw)
        allowed = agents.contact(settings.agents[1])
        gated = agents.contact(settings.agents[2])
        self.assertTrue(allowed.past_gate)
        self.assertFalse(gated.past_gate)
        self.assertEqual(agents.PAST_GATE, ("inherit", "on", "off"))
        self.assertTrue(agents.job_contact(allowed, "inherit").past_gate)
        self.assertTrue(agents.job_contact(allowed, "").past_gate)
        self.assertFalse(agents.job_contact(allowed, "off").past_gate)
        self.assertTrue(agents.job_contact(gated, "on").past_gate)
        self.assertFalse(agents.job_contact(gated, None).past_gate)
        self.assertIsNone(agents.job_contact(None, "on"))

    def test_labels_use_display_names_where_known_and_raw_ids_otherwise(self):
        settings = fleet_settings.validate(sample())

        def label(provider, model):
            return {("claude", "opus"): "Opus 5.5 (latest)", ("codex", "gpt-5.6-terra"): "GPT-5.6 Terra"}.get((provider, model))
        got = {a.id: agents.contact(a, label) for a in settings.agents}
        self.assertEqual(got["claude"].engine, "Claude Code · claude · Opus 5.5 (latest)")
        self.assertEqual(got["frontier"].engine, "Auto · frontier · Opus 5.5 (latest) / GPT-5.6 Terra")
        self.assertEqual(got["local"].engine, "OpenCode · local · ornith-1.5-q4")
        self.assertEqual(agents.contact(settings.agent("claude"), lambda p, m: None).engine,
                         "Claude Code · claude · opus")

    def test_the_local_agent_takes_local_tickets(self):
        settings = fleet_settings.validate(sample())
        self.assertEqual(tickets.ticket_tiers(agents.contact(settings.agent("local"))), {"local"})


class LiveConfigTests(LiveSettingsCase):
    def setUp(self):
        super().setUp()
        self.alerts = []
        self.cfg = agents.LiveConfig(config.load(self.messenger, agent_ids={"local", "claude", "codex", "frontier"}),
                                     self.path, alert=self.alerts.append)

    def test_contacts_limits_and_owner_fields(self):
        self.assertEqual([c.id for c in self.cfg.contacts], ["local", "claude", "codex", "frontier"])
        self.assertEqual(self.cfg.max_direct_workers, 2)  # the settings', not config.json's 9
        self.assertEqual(self.cfg.usage_threshold(), 70.0)
        self.assertEqual(self.cfg.repos, ("o/r",))
        self.assertTrue(config.check_password(self.cfg.password_scrypt, "pw"))

    def test_a_file_still_naming_pip_is_served_without_him_and_saved_once(self):
        old = with_pip(json.loads(self.path.read_text()))  # as the live file was before the retirement
        self.path.write_text(json.dumps(old))
        with patch("sys.stderr"):
            contacts = [c.id for c in self.cfg.contacts]
        self.assertEqual(contacts, ["local", "claude", "codex", "frontier"])
        self.assertIsNone(self.cfg.contact("pip"))
        self.assertEqual(self.alerts, [])
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved["version"], old["version"] + 1)
        self.assertNotIn("local_small_endpoint", saved["fleet"])
        self.assertEqual(json.loads(fleet_settings.last_good_path(self.path).read_text()), saved)

    def test_a_saved_change_is_seen_on_the_next_read(self):
        self.write(lambda raw: (raw["agents"][0].update(name="Smith"),
                                raw["fleet"].update(max_direct_workers=5, usage_threshold=40)))
        self.assertEqual(self.cfg.contact("local").name, "Smith")
        self.assertEqual(self.cfg.max_direct_workers, 5)
        self.assertEqual(self.cfg.usage_threshold(), 40.0)

    def test_archived_agents_leave_the_list_but_keep_their_contact(self):
        self.write(lambda raw: raw["agents"][1].update(archived=True))
        self.assertNotIn("claude", [c.id for c in self.cfg.contacts])
        self.assertTrue(self.cfg.contact("claude").archived)
        self.assertIsNone(self.cfg.contact("nobody"))

    def test_engines_per_agent_and_provider(self):
        self.assertEqual(self.cfg.engine_for("local", "local"), ResolvedEngine(
            "opencode", "local", "ornith-1.5-q4", "http://172.17.0.1:8787/v1"))
        self.assertEqual(self.cfg.engine_for("frontier", "codex"),
                         ResolvedEngine("opencode", "codex", "gpt-5.6-terra"))
        self.assertIsNone(self.cfg.engine_for("nobody", "local"))

    def test_planner_engine_prefers_the_threads_agent_then_auto_then_the_provider(self):
        self.assertEqual(self.cfg.planner_engine("local", "local").model, "ornith-1.5-q4")
        self.assertEqual(self.cfg.planner_engine("claude", "frontier"),
                         ResolvedEngine("claude-code", "claude", "opus"))
        self.write(lambda raw: raw["agents"][3]["engine"]["models"].update(claude="sonnet"))
        self.assertEqual(self.cfg.planner_engine("claude", "local").model, "sonnet")  # auto agent
        self.write(lambda raw: raw["agents"][3].update(archived=True, modes=["direct"]))
        self.assertEqual(self.cfg.planner_engine("claude", "local").model, "opus")  # Clio
        self.assertEqual(self.cfg.planner_engine("local", "claude").model, "ornith-1.5-q4")

    def test_a_broken_file_alerts_once_and_keeps_serving(self):
        self.path.write_text("{broken")
        with patch("sys.stderr"):
            self.assertEqual(len(self.cfg.contacts), 4)
            self.assertEqual(len(self.cfg.contacts), 4)
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("keeping the last good settings", self.alerts[0])

    def test_archived_agents_refuse_new_direct_tasks(self):
        no_broker = patch.object(broker_client, "SOCKET", Path(self.dir.name) / "no-broker.sock")
        no_broker.start()
        self.addCleanup(no_broker.stop)
        self.write(lambda raw: raw["agents"][1].update(archived=True))
        app = server.App(self.cfg, Store(Path(self.dir.name) / "m.db"), MagicMock(),
                         wake=threading.Event(), ui_dir=None)
        _, headers, _ = app.handle("POST", "/login", {"Content-Type": "application/json"},
                                   json.dumps({"password": "pw"}).encode())
        status, _, body = app.handle("POST", "/api/contacts/claude/threads",
                                     {"Content-Type": "application/json",
                                      "Cookie": headers["Set-Cookie"].split(";")[0]},
                                     json.dumps({"repo": "o/r", "instruction": "x"}).encode())
        self.assertEqual((status, json.loads(body)), (403, {"error": "Clio is archived"}))


class ConfigLoadTests(LiveSettingsCase):
    def test_agent_ids_replace_the_contact_list(self):
        cfg = config.load(self.messenger, agent_ids={"local"})
        self.assertEqual(cfg.contacts, ())
        with self.assertRaises(config.ConfigError):
            config.load(self.messenger)  # still required without agent ids

    def test_client_contacts_must_be_agents(self):
        raw = json.loads(self.messenger.read_text())
        raw["api_clients"] = [{"name": "ancilla", "token_sha256": "a" * 64, "contacts": ["anvil"],
                               "repos": ["o/*"]}]
        self.messenger.write_text(json.dumps(raw))
        with self.assertRaises(config.ConfigError):
            config.load(self.messenger, agent_ids={"local"})
        self.assertEqual(config.load(self.messenger, agent_ids={"anvil"}).api_clients[0].contacts, ("anvil",))

    def test_a_plain_config_has_no_engines(self):
        cfg = config.load(self.messenger, agent_ids={"local"})
        self.assertIsNone(cfg.engine_for("local", "local"))
        self.assertIsNone(cfg.planner_engine("claude"))
        self.assertIsNone(cfg.usage_threshold())


class StartupTests(LiveSettingsCase):
    def test_load_config_wraps_messenger_json_in_the_live_settings(self):
        cfg = entry.load_config()
        self.assertIsInstance(cfg, agents.LiveConfig)
        self.assertEqual(cfg.contact("local").name, "Forge")

    def test_load_config_migrates_from_the_given_messenger_config(self):
        other = Path(self.dir.name) / "other.json"
        other.write_text(json.dumps({"password_scrypt": config.hash_password("pw"), "contacts": [
            {"id": "solo", "name": "Solo", "tier": "local", "provider": None, "modes": ["direct"]}]}))
        fresh = Path(self.dir.name) / "fresh-settings.json"
        with patch("sys.stderr"):
            cfg = entry.load_config(fresh, other)
        self.assertIn("solo", [c.id for c in cfg.contacts])

    def test_no_usable_settings_refuses_startup(self):
        self.path.write_text(json.dumps({"version": 1}))
        fleet_settings.last_good_path(self.path).unlink()
        fleet_settings._cache.clear()
        with patch("sys.stderr"), self.assertRaises(SystemExit) as caught:
            entry.load_config()
        self.assertIn("no usable fleet settings", str(caught.exception))

    def test_apitoken_checks_contacts_against_the_settings_agents(self):
        out = io.StringIO()
        with redirect_stdout(out):
            apitoken.main(["ancilla", "--contact", "codex", "--repo", "o/*"], path=self.messenger)
        self.assertIn("token", out.getvalue())
        with self.assertRaises(SystemExit):
            apitoken.main(["beta", "--contact", "nobody", "--repo", "o/*"], path=self.messenger)


if __name__ == "__main__":
    unittest.main()
