"""Fleet settings: validation, engines, migration, load/save and the live cache."""

from __future__ import annotations

import copy
import io
import json
import os
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import settings as fleet_settings
from settings_fixture import sample

ENDPOINT = "http://models.test:8080/v1"


def field_of(raw):
    """The field a validation failure names, or None when *raw* is valid."""
    try:
        fleet_settings.validate(raw)
    except fleet_settings.SettingsError as exc:
        return exc.field
    return None


def chmod_with_new_ctime(path, mode):
    """chmod *path*, repeating until its ctime moves, so current() sees the change.

    A kernel without multigrain timestamps (before Linux 6.13) stamps ctime
    from a clock that ticks every few milliseconds, so a chmod in the same
    tick as the last stat leaves the (mtime, size, ctime) stamp that current()
    caches on unchanged, and the change goes unseen.
    """
    before = path.stat().st_ctime_ns
    path.chmod(mode)
    while path.stat().st_ctime_ns == before:
        time.sleep(0.001)
        path.chmod(mode)  # chmod sets ctime even when the mode is unchanged


class ValidationTests(unittest.TestCase):
    def test_sample_round_trips(self):
        settings = fleet_settings.validate(sample())
        self.assertEqual(settings.to_json(), sample())
        self.assertEqual(settings.agent("local").engine.model, "ornith-1.5-q4")
        self.assertIsNone(settings.agent("nobody"))

    def test_running_agent_limit_defaults_and_round_trips_only_when_set(self):
        # vap-emhw.1: a file written before the setting keeps its default and is not rewritten.
        self.assertEqual(fleet_settings.validate(sample()).fleet.running_agent_limit(),
                         fleet_settings.DEFAULT_MAX_RUNNING_AGENTS)
        raw = sample()
        raw["fleet"]["max_running_agents"] = 7
        settings = fleet_settings.validate(raw)
        self.assertEqual(settings.fleet.running_agent_limit(), 7)
        self.assertEqual(settings.to_json(), raw)

    def test_auto_local_fallback_is_opt_in_and_uses_the_selected_model(self):
        raw = sample()
        old = fleet_settings.validate(raw)
        self.assertEqual(old.agent("frontier").engine.fallback_model, "")
        with self.assertRaises(ValueError):
            old.engine_for(old.agent("frontier"), "local")
        raw["agents"][3]["engine"]["fallback_model"] = "qwen3.6-35b-a3b"
        configured = fleet_settings.validate(raw)
        self.assertEqual(configured.to_json(), raw)
        resolved = configured.engine_for(configured.agent("frontier"), "local")
        self.assertEqual((resolved.runtime, resolved.provider, resolved.model, resolved.endpoint),
                         ("opencode", "local", "qwen3.6-35b-a3b", raw["fleet"]["local_endpoint"]))
        raw["agents"][3]["engine"]["fallback_model"] = " bad "
        self.assertEqual(field_of(raw), "agents.3.engine.fallback_model")

    def test_past_usage_gate_is_off_by_default_and_round_trips_when_on(self):
        raw = sample()
        self.assertFalse(fleet_settings.validate(raw).agent("claude").past_usage_gate)
        self.assertNotIn("past_usage_gate", fleet_settings.validate(raw).to_json()["agents"][1])
        raw["agents"][1]["past_usage_gate"] = True
        settings = fleet_settings.validate(raw)
        self.assertTrue(settings.agent(raw["agents"][1]["id"]).past_usage_gate)
        self.assertEqual(settings.to_json(), raw)
        raw["agents"][1]["past_usage_gate"] = False
        self.assertFalse(fleet_settings.validate(raw).agents[1].past_usage_gate)
        raw["agents"][1]["past_usage_gate"] = "yes"
        self.assertEqual(field_of(raw), "agents.1.past_usage_gate")

    def test_team_round_trips_and_is_required(self):
        raw = sample()
        self.assertEqual(fleet_settings.validate(raw).to_json()["team"], raw["team"])
        del raw["team"]
        self.assertEqual(field_of(raw), "")

    def test_default_team_puts_frontier_in_charge_and_local_agents_to_work(self):
        agents = [
            {"id": "forge", "engine": {"runtime": "opencode", "provider": "local", "model": "qwen"},
             "modes": ["direct"], "archived": False},
            {"id": "pip", "engine": {"runtime": "opencode", "provider": "local", "model": "nemo"},
             "modes": ["direct"], "archived": False},
            {"id": "vector", "engine": {"runtime": "opencode", "provider": "local", "model": "gpt-oss"},
             "modes": ["direct"], "archived": False},
            {"id": "nova", "engine": {"runtime": "auto", "provider": "frontier",
                                      "models": {"claude": "c", "codex": "x"}},
             "modes": ["direct"], "archived": False},
            {"id": "old", "engine": {"runtime": "opencode", "provider": "local", "model": "qwen"},
             "modes": ["direct"], "archived": True},
        ]
        self.assertEqual(fleet_settings.default_team(agents),
                         {"lead": "nova", "builders": ["forge", "pip", "vector"],
                          "piece_reviewer": "pip", "final_reviewer": "nova", "max_parallel": 3})

    def test_default_team_without_frontier_or_local_agents_uses_the_first_direct_agent(self):
        agents = [{"id": "clio", "engine": {"runtime": "claude-code", "provider": "claude", "model": "m"},
                   "modes": ["direct"], "archived": False}]
        self.assertEqual(fleet_settings.default_team(agents),
                         {"lead": "clio", "builders": ["clio"], "piece_reviewer": "clio",
                          "final_reviewer": "clio", "max_parallel": 3})

    def test_default_team_chooses_the_least_common_local_model_for_review(self):
        agents = [
            {"id": agent_id, "engine": {"runtime": "opencode", "provider": "local", "model": model},
             "modes": ["direct"], "archived": False}
            for agent_id, model in (("a1", "a"), ("a2", "a"), ("b1", "b"), ("b2", "b"), ("rare", "c"))
        ]
        self.assertEqual(fleet_settings.default_team(agents)["piece_reviewer"], "rare")

    def test_default_team_uses_frontier_when_all_local_builders_share_a_model(self):
        agents = [
            {"id": agent_id, "engine": {"runtime": "opencode" if provider == "local" else "claude-code",
                                      "provider": provider, "model": model},
             "modes": ["direct"], "archived": False}
            for agent_id, provider, model in (("forge", "local", "qwen"), ("atlas", "local", "qwen"),
                                               ("nova", "claude", "opus"))
        ]
        self.assertEqual(fleet_settings.default_team(agents)["piece_reviewer"], "nova")

    def test_scrub_team_replaces_a_deleted_agent(self):
        raw = sample()
        team = {"lead": "frontier", "builders": ["local", "codex"], "piece_reviewer": "codex",
                "final_reviewer": "frontier", "max_parallel": 3}
        left = [a for a in raw["agents"] if a["id"] != "codex"]
        scrubbed = fleet_settings.scrub_team(team, "codex", left)
        self.assertEqual(scrubbed["builders"], ["local"])
        self.assertEqual(scrubbed["piece_reviewer"], fleet_settings.default_team(left)["piece_reviewer"])
        self.assertEqual(scrubbed["lead"], "frontier")

    def test_no_agents_have_no_default_team(self):
        with self.assertRaises(fleet_settings.SettingsError) as caught:
            fleet_settings.default_team([])
        self.assertEqual(caught.exception.field, "agents")
        team = {"lead": "a", "builders": ["a"], "piece_reviewer": "a", "final_reviewer": "a", "max_parallel": 1}
        self.assertEqual(fleet_settings.scrub_team(team, "a", []), team)

    def test_every_bad_field_is_named(self):
        cases = [
            (lambda r: r.update(extra=1), ""),
            (lambda r: r.pop("fleet"), ""),
            (lambda r: r.update(version=-1), "version"),
            (lambda r: r["team"].update(lead="nobody"), "team.lead"),
            (lambda r: r["team"].update(builders=[]), "team.builders"),
            (lambda r: r["team"].update(builders=["local", "local"]), "team.builders"),
            (lambda r: r["team"].update(builders=["local"] * 9), "team.builders"),
            (lambda r: r["team"].update(builders=["local", "ghost"]), "team.builders.1"),
            (lambda r: r["team"].update(piece_reviewer=7), "team.piece_reviewer"),
            (lambda r: r["team"].update(max_parallel=0), "team.max_parallel"),
            (lambda r: r["team"].update(max_parallel=9), "team.max_parallel"),
            (lambda r: r["team"].update(extra=1), "team"),
            (lambda r: r.update(agents=[]), "agents"),
            (lambda r: r["agents"][0].update(id="Local"), "agents.0.id"),
            (lambda r: r["agents"][1].update(id="local"), "agents.1.id"),
            (lambda r: r["agents"][0].update(name=""), "agents.0.name"),
            (lambda r: r["agents"][0].update(name="x" * 41), "agents.0.name"),
            (lambda r: r["agents"][0].update(name=" Forge"), "agents.0.name"),
            (lambda r: r["agents"][0].update(handle="Forge"), "agents.0.handle"),
            (lambda r: r["agents"][0].update(handle="f" * 25), "agents.0.handle"),
            (lambda r: r["agents"][0].update(avatar="../etc/passwd"), "agents.0.avatar"),
            (lambda r: r["agents"][0].update(modes=[]), "agents.0.modes"),
            (lambda r: r["agents"][0].update(modes=["direct", "direct"]), "agents.0.modes"),
            (lambda r: r["agents"][0].update(modes=["chat"]), "agents.0.modes"),
            (lambda r: r["agents"][0].update(archived="no"), "agents.0.archived"),
            (lambda r: r["agents"][0].update(colour="red"), "agents.0"),
            (lambda r: r["agents"][0]["engine"].update(model=""), "agents.0.engine.model"),
            (lambda r: r["agents"][0]["engine"].update(model="m" * 201), "agents.0.engine.model"),
            (lambda r: r["agents"][3]["engine"]["models"].pop("codex"), "agents.3.engine.models"),
            (lambda r: r["agents"][0].update(max_concurrent=0), "agents.0.max_concurrent"),
            (lambda r: r["agents"][0].update(max_concurrent=17), "agents.0.max_concurrent"),
            (lambda r: r["agents"][0].update(max_concurrent=True), "agents.0.max_concurrent"),
            (lambda r: r["fleet"].update(max_direct_workers=0), "fleet.max_direct_workers"),
            (lambda r: r["fleet"].update(max_direct_workers=17), "fleet.max_direct_workers"),
            (lambda r: r["fleet"].update(max_direct_workers=True), "fleet.max_direct_workers"),
            (lambda r: r["fleet"].update(usage_threshold=101), "fleet.usage_threshold"),
            (lambda r: r["fleet"].update(max_running_agents=0), "fleet.max_running_agents"),
            (lambda r: r["fleet"].update(max_running_agents=17), "fleet.max_running_agents"),
            (lambda r: r["fleet"].update(max_running_agents="4"), "fleet.max_running_agents"),
            (lambda r: r["fleet"].update(local_endpoint="ftp://host/v1"), "fleet.local_endpoint"),
            (lambda r: r["fleet"].update(local_endpoint="http://user@host/v1"), "fleet.local_endpoint"),
            (lambda r: r["fleet"].update(local_endpoint="http:///v1"), "fleet.local_endpoint"),
            (lambda r: r["fleet"].pop("local_endpoint"), "fleet"),
            # Retired with the local-small tier: validate() refuses it; load() upgrades it away.
            (lambda r: r["fleet"].update(local_small_endpoint="http://mlbox:8787/v1"), "fleet"),
        ]
        for change, field in cases:
            raw = sample()
            change(raw)
            with self.subTest(field=field, raw=raw):
                self.assertEqual(field_of(raw), field)

    def test_a_model_with_a_newline_or_surrounding_space_is_refused_at_its_field(self):
        for model in ("qwen3\n", "qwen3\nrm -rf /", " qwen3", "qwen3 ", "qwen\t3"):
            raw = sample()
            raw["agents"][0]["engine"]["model"] = model
            with self.subTest(model=model):
                self.assertEqual(field_of(raw), "agents.0.engine.model")
        raw = sample()
        raw["agents"][3]["engine"]["models"]["claude"] = "opus\n"
        self.assertEqual(field_of(raw), "agents.3.engine.models.claude")

    def test_only_the_four_engine_pairs_are_allowed(self):
        for runtime, provider in (("opencode", "claude"), ("claude-code", "local"), ("auto", "local"),
                                  ("opencode", "frontier"), ("claude-code", "codex"), ("docker", "local"),
                                  ("opencode", "local-small"), ("claude-code", "local-small"),
                                  ("opencode", "local-big"), (["opencode"], "local")):
            raw = sample()
            raw["agents"][0]["engine"] = {"runtime": runtime, "provider": provider, "model": "m"}
            with self.subTest(runtime=runtime, provider=provider):
                self.assertEqual(field_of(raw), "agents.0.engine")
        raw = sample()
        raw["agents"][1]["engine"] = {"runtime": "claude-code", "provider": "claude",
                                      "models": {"claude": "opus", "codex": "x"}}
        self.assertEqual(field_of(raw), "agents.1.engine")

    def test_one_active_ticket_agent_per_provider(self):
        raw = sample()
        raw["agents"].append({**raw["agents"][0], "id": "anvil", "name": "Anvil", "handle": "anvil",
                              "avatar": ""})
        self.assertEqual(field_of(raw), "agents.4.modes")
        raw["agents"][4]["archived"] = True
        self.assertIsNone(field_of(raw))
        raw["agents"][4].update(archived=False, modes=["direct"])
        self.assertIsNone(field_of(raw))

    def test_the_last_active_direct_agent_cannot_be_archived(self):
        raw = sample()
        for agent in raw["agents"]:
            agent["archived"] = True
        self.assertEqual(field_of(raw), "agents.0.archived")
        raw["agents"][2]["archived"] = False
        self.assertIsNone(field_of(raw))

    def test_handles_are_unique_among_active_agents_only(self):
        raw = sample()
        raw["agents"][1]["handle"] = "forge"
        self.assertEqual(field_of(raw), "agents.1.handle")
        raw["agents"][1]["archived"] = True
        self.assertIsNone(field_of(raw))

    def test_the_endpoint_loses_its_trailing_slash(self):
        raw = sample()
        raw["fleet"]["local_endpoint"] = "http://mlbox:11434/v1/"
        self.assertEqual(fleet_settings.validate(raw).fleet.local_endpoint, "http://mlbox:11434/v1")

    def test_trusted_labelers_are_optional_and_round_trip(self):
        raw = sample()
        self.assertEqual(fleet_settings.validate(raw).fleet.trusted_labelers, ())
        self.assertNotIn("trusted_labelers", fleet_settings.validate(raw).to_json()["fleet"])
        raw["fleet"]["trusted_labelers"] = ["purple-bot", "Ancilla.bot", "PURPLE-BOT"]
        settings = fleet_settings.validate(raw)
        self.assertEqual(settings.fleet.trusted_labelers, ("purple-bot", "Ancilla.bot"))
        self.assertEqual(settings.to_json()["fleet"]["trusted_labelers"], ["purple-bot", "Ancilla.bot"])
        self.assertEqual(fleet_settings.validate(settings.to_json()), settings)

    def test_repo_trusted_labelers_are_optional_and_round_trip(self):
        raw = sample()
        self.assertEqual(fleet_settings.validate(raw).fleet.repo_trusted_labelers, ())
        self.assertNotIn("repo_trusted_labelers", fleet_settings.validate(raw).to_json()["fleet"])
        raw["fleet"]["repo_trusted_labelers"] = {"yalt/Vapula": ["purple-bot", "PURPLE-BOT", "ancilla"],
                                                 "acme/tools": []}
        settings = fleet_settings.validate(raw)
        self.assertEqual(settings.fleet.repo_trusted_labelers,
                         (("yalt/Vapula", ("purple-bot", "ancilla")), ("acme/tools", ())))
        self.assertEqual(settings.to_json()["fleet"]["repo_trusted_labelers"],
                         {"yalt/Vapula": ["purple-bot", "ancilla"], "acme/tools": []})
        self.assertEqual(fleet_settings.validate(settings.to_json()), settings)

    def test_org_owners_are_optional_and_round_trip(self):
        raw = sample()
        self.assertEqual(fleet_settings.validate(raw).fleet.org_owners, ())
        self.assertNotIn("org_owners", fleet_settings.validate(raw).to_json()["fleet"])
        raw["fleet"]["org_owners"] = {"agents": "yalt", "Acme": "dev-login"}
        settings = fleet_settings.validate(raw)
        self.assertEqual(settings.fleet.org_owners, (("agents", "yalt"), ("Acme", "dev-login")))
        self.assertEqual(settings.fleet.org_owner("acme"), "dev-login")
        self.assertIsNone(settings.fleet.org_owner("other"))
        self.assertEqual(fleet_settings.validate(settings.to_json()), settings)
        for bad in ({"agents": ["yalt"]}, {"agents": "no spaces"}, {"agents": "a", "AGENTS": "b"}, ["agents"]):
            raw["fleet"]["org_owners"] = bad
            with self.subTest(bad=bad), self.assertRaises(fleet_settings.SettingsError):
                fleet_settings.validate(raw)

    def test_bot_grant_skip_defaults_until_the_file_sets_it(self):
        raw = sample()
        fleet = fleet_settings.validate(raw).fleet
        self.assertEqual(fleet_settings.DEFAULT_BOT_GRANT_SKIP, ())
        self.assertEqual(fleet.grant_skip(), frozenset())
        self.assertNotIn("bot_grant_skip", fleet_settings.validate(raw).to_json()["fleet"])
        raw["fleet"]["bot_grant_skip"] = []
        settings = fleet_settings.validate(raw)
        self.assertEqual(settings.fleet.grant_skip(), frozenset())
        self.assertEqual(settings.to_json()["fleet"]["bot_grant_skip"], [])
        raw["fleet"]["bot_grant_skip"] = ["yalt/Vapula", "YALT/vapula", "acme/tools"]
        settings = fleet_settings.validate(raw)
        self.assertEqual(settings.fleet.bot_grant_skip, ("yalt/Vapula", "acme/tools"))
        self.assertEqual(fleet_settings.validate(settings.to_json()), settings)
        self.assertEqual(settings.fleet.grant_skip(), {"yalt/vapula", "acme/tools"})

    def test_invalid_bot_grant_skip_is_refused_at_its_field(self):
        field = "fleet.bot_grant_skip"
        for value, where in (("yalt/r", field), (["no-slash"], f"{field}.0"),
                             (["o/r", 3], f"{field}.1"), ([f"o/r{i}" for i in range(201)], field)):
            raw = sample()
            raw["fleet"]["bot_grant_skip"] = value
            with self.subTest(value=value):
                self.assertEqual(field_of(raw), where)

    def test_repo_trusted_labelers_match_the_repo_in_any_case(self):
        raw = sample()
        raw["fleet"]["repo_trusted_labelers"] = {"yalt/Vapula": ["ancilla"]}
        fleet = fleet_settings.validate(raw).fleet
        self.assertEqual(fleet.labelers_for("YALT/vapula"), ("ancilla",))
        self.assertEqual(fleet.labelers_for("yalt/other"), ())

    def test_invalid_repo_trusted_labelers_are_refused_at_their_field(self):
        field = "fleet.repo_trusted_labelers"
        for value, where in ((["yalt/r"], field), ({f"o/r{i}": [] for i in range(101)}, field),
                             ({"no-slash": []}, f"{field}.no-slash"), ({"a/b/c": []}, f"{field}.a/b/c"),
                             ({"o/r": [], "O/R": []}, f"{field}.O/R"),
                             ({"o/r": "purple-bot"}, f"{field}.o/r"), ({"o/r": ["x"] * 51}, f"{field}.o/r"),
                             ({"o/r": ["ok", "has space"]}, f"{field}.o/r.1"), ({"o/r": [3]}, f"{field}.o/r.0")):
            raw = sample()
            raw["fleet"]["repo_trusted_labelers"] = value
            with self.subTest(value=value):
                self.assertEqual(field_of(raw), where)

    def test_invalid_trusted_labelers_are_refused_at_their_field(self):
        for value, field in (("purple-bot", "fleet.trusted_labelers"), (["x"] * 51, "fleet.trusted_labelers"),
                             ([3], "fleet.trusted_labelers.0"), (["ok", "has space"], "fleet.trusted_labelers.1"),
                             ([""], "fleet.trusted_labelers.0"), (["-dash"], "fleet.trusted_labelers.0")):
            raw = sample()
            raw["fleet"]["trusted_labelers"] = value
            with self.subTest(value=value):
                self.assertEqual(field_of(raw), field)


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.settings = fleet_settings.validate(sample())

    def test_local_engine_carries_the_fleet_endpoint(self):
        local = self.settings.agent("local")
        self.assertEqual(self.settings.engine_for(local), fleet_settings.ResolvedEngine(
            "opencode", "local", "ornith-1.5-q4", "http://172.17.0.1:8787/v1"))
        self.assertEqual(self.settings.engine_for(local, "local").model, "ornith-1.5-q4")
        with self.assertRaises(ValueError):
            self.settings.engine_for(local, "claude")

    def test_auto_engine_resolves_to_the_chosen_provider(self):
        nova = self.settings.agent("frontier")
        self.assertEqual(self.settings.engine_for(nova, "claude"),
                         fleet_settings.ResolvedEngine("claude-code", "claude", "opus"))
        self.assertEqual(self.settings.engine_for(nova, "codex"),
                         fleet_settings.ResolvedEngine("opencode", "codex", "gpt-5.6-terra"))
        for provider in (None, "local", "frontier"):
            with self.subTest(provider=provider), self.assertRaises(ValueError):
                self.settings.engine_for(nova, provider)

    def test_pinned_engines_need_no_endpoint(self):
        self.assertEqual(self.settings.engine_for(self.settings.agent("codex"), "codex"),
                         fleet_settings.ResolvedEngine("opencode", "codex", "gpt-5.6-terra"))

    def test_only_the_local_provider_runs_on_the_fleet_endpoint(self):
        self.assertEqual([self.settings.fleet.endpoint(p) for p in fleet_settings.PROVIDERS],
                         ["http://172.17.0.1:8787/v1", "", "", "", ""])
        self.assertEqual(self.settings.fleet.endpoint("local-small"), "")
        self.assertIsNone(self.settings.ticket_agent("local-small"))
        self.assertEqual(fleet_settings.LOCAL_PROVIDERS, ("local",))
        self.assertIs(fleet_settings.LOCAL_PROVIDERS, fleet_settings.usage.LOCAL_TIERS)

    def test_ticket_agent_is_the_active_tickets_agent_of_a_provider(self):
        self.assertEqual(self.settings.ticket_agent("local").id, "local")
        self.assertEqual(self.settings.ticket_agent("frontier").id, "frontier")
        self.assertIsNone(self.settings.ticket_agent("claude"))

    def test_summaries(self):
        self.assertEqual(self.settings.agent("local").engine.summary(),
                         "OpenCode · local · ornith-1.5-q4")
        self.assertEqual(self.settings.agent("frontier").engine.summary(),
                         "Auto · frontier · opus / gpt-5.6-terra")
        self.assertEqual(self.settings.agent("claude").engine.summary(), "Claude Code · claude · opus")

    def test_new_agent_ids_come_from_the_handle(self):
        self.assertEqual(fleet_settings.new_agent_id("anvil", {"local"}), "anvil")
        self.assertEqual(fleet_settings.new_agent_id("anvil", {"anvil"}), "anvil-2")
        self.assertEqual(fleet_settings.new_agent_id("anvil", {"anvil", "anvil-2"}), "anvil-3")
        self.assertEqual(fleet_settings.new_agent_id("big_forge", set()), "big-forge")
        self.assertEqual(fleet_settings.new_agent_id("7up", set()), "a-7up")
        long = fleet_settings.new_agent_id("x" * 24, {"x" * 24})
        self.assertTrue(fleet_settings.ID.fullmatch(long), long)


MESSENGER_JSON = {
    "contacts": [
        {"id": "local", "name": "Local", "tier": "local", "provider": None, "modes": ["tickets", "direct"]},
        {"id": "claude", "name": "Claude", "tier": "frontier", "provider": "claude", "modes": ["direct"]},
        {"id": "frontier", "name": "Frontier", "tier": "frontier", "provider": None, "modes": ["tickets"]},
    ],
    "max_direct_workers": 3, "password_scrypt": "a:b", "repos": [],
}


class FileCase(unittest.TestCase):
    """A temp settings path, config.json, UI portraits and avatars directory, and no model env."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        root = Path(self.dir.name)
        self.path = root / "fleet-settings.json"
        self.ui = root / "ui"
        (self.ui / "avatars").mkdir(parents=True)
        for name in ("forge", "clio", "vector", "nova"):
            (self.ui / "avatars" / f"{name}.webp").write_bytes(f"portrait-{name}".encode())
        self.avatars = root / "avatars"
        (root / "config.json").write_text(json.dumps(MESSENGER_JSON))
        env = patch.dict(os.environ, {"FLEET_SETTINGS": str(self.path),
                                      "VAPULA_CONFIG": str(root / "config.json"),
                                      "VAPULA_UI": str(self.ui),
                                      "FLEET_AVATARS_DIR": str(self.avatars)})
        env.start()
        self.addCleanup(env.stop)
        for name in ("FLEET_OPENCODE_MODEL", "FLEET_CLAUDE_MODEL"):
            os.environ.pop(name, None)  # patch.dict restores them
        os.environ["FLEET_OPENCODE_BASE_URL"] = ENDPOINT  # the install configuration's; there is no built-in one
        # usage.THRESHOLD is read from FLEET_USAGE_THRESHOLD at import: pin it too.
        threshold = patch.object(fleet_settings.usage, "THRESHOLD", 70.0)
        threshold.start()
        self.addCleanup(threshold.stop)
        quiet = patch("sys.stderr")  # load() announces the file it creates
        quiet.start()
        self.addCleanup(quiet.stop)
        fleet_settings._cache.clear()
        fleet_settings._errors.clear()

class FileTests(FileCase):
    def test_migration_keeps_todays_agents_and_adds_no_small_engine(self):
        settings = fleet_settings.validate(fleet_settings.migrate())
        self.assertEqual(settings.version, 1)
        self.assertEqual([(a.id, a.name, a.handle) for a in settings.agents],
                         [("local", "Forge", "forge"), ("claude", "Clio", "clio"), ("frontier", "Nova", "nova")])
        self.assertEqual(settings.engine_for(settings.agent("local")), fleet_settings.ResolvedEngine(
            "opencode", "local", "ornith-1.5-q4", ENDPOINT))
        self.assertNotIn("local_small_endpoint", settings.to_json()["fleet"])
        self.assertEqual(settings.agent("claude").engine.model, "opus")
        self.assertEqual(dict(settings.agent("frontier").engine.models), {"claude": "opus", "codex": "gpt-5.6-terra"})
        self.assertEqual(settings.agent("frontier").modes, ("tickets",))
        self.assertEqual([a.max_concurrent for a in settings.agents], [3, 3, 3])
        self.assertEqual(settings.fleet.usage_threshold, 70)
        forge = settings.agent("local").avatar
        self.assertRegex(forge, r"^local-[0-9a-f]{12}\.webp$")
        self.assertEqual((self.avatars / forge).read_bytes(), b"portrait-forge")
        self.assertEqual((self.avatars / forge).stat().st_mode & 0o777, 0o644)

    def test_migration_without_an_install_endpoint_names_the_key(self):
        os.environ.pop("FLEET_OPENCODE_BASE_URL")
        with self.assertRaisesRegex(fleet_settings.SettingsError, "FLEET_OPENCODE_BASE_URL is not set"):
            fleet_settings.migrate(copy_avatars=False)

    def test_migration_reads_model_env_and_defaults_without_messenger_json(self):
        os.environ["VAPULA_CONFIG"] = str(Path(self.dir.name) / "missing.json")
        os.environ["FLEET_OPENCODE_MODEL"] = "qwen3-coder:30b"
        os.environ["FLEET_OPENCODE_BASE_URL"] = "http://llmhost:8080/v1/"
        settings = fleet_settings.validate(fleet_settings.migrate(copy_avatars=False))
        self.assertEqual([a.id for a in settings.agents], ["local", "claude", "codex", "frontier"])
        self.assertEqual(settings.agent("local").engine.model, "qwen3-coder:30b")
        self.assertEqual(settings.fleet.local_endpoint, "http://llmhost:8080/v1")
        self.assertEqual({a.avatar for a in settings.agents}, {""})
        self.assertFalse(self.avatars.exists())

    def test_migration_adds_a_ticket_agent_a_tier_would_otherwise_lose(self):
        only_direct = dict(MESSENGER_JSON, contacts=[MESSENGER_JSON["contacts"][1]])
        (Path(self.dir.name) / "config.json").write_text(json.dumps(only_direct))
        settings = fleet_settings.validate(fleet_settings.migrate(copy_avatars=False))
        self.assertEqual(settings.ticket_agent("local").id, "local")
        self.assertEqual(settings.ticket_agent("frontier").id, "frontier")
        self.assertEqual(settings.agent("local").modes, ("tickets",))

    def test_load_creates_the_file_and_its_last_good_copy(self):
        settings = fleet_settings.load()
        self.assertEqual(json.loads(self.path.read_text()), settings.to_json())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o644)
        self.assertEqual(json.loads(fleet_settings.last_good_path(self.path).read_text()), settings.to_json())
        self.assertEqual(fleet_settings.load(), settings)

    def test_load_without_create_writes_nothing(self):
        settings = fleet_settings.load(create=False)
        self.assertEqual(settings.agent("local").name, "Forge")
        self.assertEqual(settings.agent("local").avatar, "")
        self.assertFalse(self.path.exists())
        self.assertFalse(self.avatars.exists())

    def test_save_bumps_the_version_and_refuses_a_stale_one(self):
        first = fleet_settings.load()
        renamed = replace(first, agents=(replace(first.agents[0], name="Smith"),) + first.agents[1:])
        saved = fleet_settings.save(renamed, first.version)
        self.assertEqual((saved.version, saved.agents[0].name), (2, "Smith"))
        self.assertEqual(fleet_settings.current(), saved)
        with self.assertRaises(fleet_settings.SettingsConflict) as caught:
            fleet_settings.save(renamed, first.version)
        self.assertEqual(caught.exception.current_version, 2)

    def test_save_validates_before_writing(self):
        first = fleet_settings.load()
        bad = replace(first, agents=(replace(first.agents[0], max_concurrent=99), *first.agents[1:]))
        with self.assertRaises(fleet_settings.SettingsError):
            fleet_settings.save(bad, first.version)
        self.assertEqual(fleet_settings.load().version, 1)

    def test_save_replaces_the_file_atomically_from_a_temp_in_the_same_directory(self):
        first = fleet_settings.load()
        real, moves = os.replace, []

        def move(source, target):
            moves.append((Path(source), Path(target)))
            real(source, target)

        with patch("fleet.settings.os.replace", side_effect=move):
            fleet_settings.save(first, first.version)
        self.assertEqual([target for _, target in moves], [self.path, fleet_settings.last_good_path(self.path)])
        for source, target in moves:
            self.assertEqual(source.parent, target.parent)
            self.assertFalse(source.exists())
        self.assertEqual([p.name for p in self.path.parent.iterdir() if p.name.startswith(".")], [])

    def test_current_rereads_only_when_the_file_changes(self):
        first = fleet_settings.current()
        with patch("fleet.settings.load", wraps=fleet_settings.load) as load:
            self.assertIs(fleet_settings.current(), first)
            load.assert_not_called()
            raw = first.to_json()
            raw["agents"][0]["name"] = "Smith"
            self.path.write_text(json.dumps(raw))
            stat = self.path.stat()
            os.utime(self.path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
            self.assertEqual(fleet_settings.current().agents[0].name, "Smith")
            load.assert_called_once()

    def test_a_broken_file_keeps_the_last_good_settings(self):
        good = fleet_settings.current()
        self.path.write_text("{not json")
        with patch("sys.stderr"):
            self.assertEqual(fleet_settings.current(), good)
        self.assertIn("not valid JSON", fleet_settings.last_error())
        fleet_settings._cache.clear()  # a fresh process: the last-good copy serves
        with patch("sys.stderr"):
            self.assertEqual(fleet_settings.current(), good)

    def test_no_good_settings_at_all_raises(self):
        self.path.write_text(json.dumps({"version": 1}))
        with patch("sys.stderr"), self.assertRaises(fleet_settings.SettingsError):
            fleet_settings.current()

    def test_a_save_repairs_a_broken_file_that_kept_its_version(self):
        good = fleet_settings.current()
        raw = good.to_json()
        raw["fleet"]["usage_threshold"] = 0
        self.path.write_text(json.dumps(raw))
        with patch("sys.stderr"):
            served = fleet_settings.current()
        self.assertEqual(served, good)
        self.assertEqual(fleet_settings.save(served, served.version).version, 2)
        self.assertEqual(fleet_settings.last_error(), "")

    def test_a_deleted_file_is_restored_from_last_good_not_migrated(self):
        first = fleet_settings.load()
        saved = fleet_settings.save(replace(first, agents=(replace(first.agents[0], name="Smith"),) + first.agents[1:]),
                                    first.version)
        good = fleet_settings.last_good_path(self.path)
        before = good.read_bytes()
        self.path.unlink()
        fleet_settings._cache.clear()
        restored = fleet_settings.load()
        self.assertEqual(restored, saved)
        self.assertEqual(json.loads(self.path.read_text()), saved.to_json())
        self.assertEqual(good.read_bytes(), before)

    def test_a_deleted_file_without_create_is_served_from_last_good_and_not_rewritten(self):
        first = fleet_settings.load()
        saved = fleet_settings.save(replace(first, agents=(replace(first.agents[0], name="Smith"),) + first.agents[1:]),
                                    first.version)
        self.path.unlink()
        self.assertEqual(fleet_settings.load(create=False), saved)
        self.assertFalse(self.path.exists())

    def test_a_deleted_file_with_a_broken_last_good_is_migrated_again(self):
        fleet_settings.load()
        self.path.unlink()
        fleet_settings.last_good_path(self.path).write_text("{not json")
        settings = fleet_settings.load()
        self.assertEqual(settings.version, 1)
        self.assertEqual(json.loads(fleet_settings.last_good_path(self.path).read_text()), settings.to_json())

    def test_a_stat_failure_serves_the_last_good_settings(self):
        good = fleet_settings.current()
        with patch("fleet.settings._stamp", side_effect=PermissionError("denied")), patch("sys.stderr"):
            self.assertEqual(fleet_settings.current(), good)
            self.assertIn("denied", fleet_settings.last_error())
            fleet_settings._cache.clear()  # a fresh process: the last-good copy serves
            self.assertEqual(fleet_settings.current(), good)

    def test_a_stat_failure_with_no_good_settings_raises_settings_error(self):
        with patch("fleet.settings._stamp", side_effect=PermissionError("denied")), patch("sys.stderr"):
            with self.assertRaises(fleet_settings.SettingsError):
                fleet_settings.current()

    def test_a_broken_file_is_not_re_parsed_until_it_changes(self):
        good = fleet_settings.current()
        self.path.write_text("{not json")
        with patch("fleet.settings.load", wraps=fleet_settings.load) as load, patch("sys.stderr"):
            self.assertEqual(fleet_settings.current(), good)
            self.assertEqual(fleet_settings.current(), good)
            load.assert_called_once()
            raw = good.to_json()
            raw["agents"][0]["name"] = "Smith"
            self.path.write_text(json.dumps(raw))
            self.assertEqual(fleet_settings.current().agents[0].name, "Smith")
            self.assertEqual(load.call_count, 2)
        self.assertEqual(fleet_settings.last_error(), "")

    def test_a_broken_file_served_from_last_good_in_a_fresh_process_is_not_re_parsed(self):
        fleet_settings.current()
        self.path.write_text("{not json")
        fleet_settings._cache.clear()
        with patch("fleet.settings.load", wraps=fleet_settings.load) as load, patch("sys.stderr"):
            fleet_settings.current()
            fleet_settings.current()
            load.assert_called_once()

    def test_a_save_against_the_served_version_recovers_a_hand_edit_that_bumped_the_version_and_broke_the_file(self):
        good = fleet_settings.current()
        raw = good.to_json()
        raw["version"] = 5
        raw["fleet"]["usage_threshold"] = 0
        self.path.write_text(json.dumps(raw))
        with patch("sys.stderr"):
            served = fleet_settings.current()
        self.assertEqual((served, fleet_settings.last_error() != ""), (good, True))
        with self.assertRaises(fleet_settings.SettingsConflict) as caught:
            fleet_settings.save(served, served.version - 1)  # a stale editor still conflicts
        self.assertEqual(caught.exception.current_version, served.version)
        saved = fleet_settings.save(served, served.version)
        self.assertEqual(saved.version, 2)
        self.assertEqual(json.loads(self.path.read_text())["version"], 2)
        self.assertEqual(fleet_settings.last_error(), "")
        self.assertEqual(fleet_settings.current(), saved)

    def test_a_save_against_the_served_version_recovers_a_file_broken_after_a_hand_edit_was_served(self):
        good = fleet_settings.current()
        raw = good.to_json()
        raw["version"] = 5
        self.path.write_text(json.dumps(raw))
        fleet_settings._cache.clear()
        edited = fleet_settings.current()
        self.assertEqual(edited.version, 5)  # last-good still says 1
        self.path.write_text("{not json")
        with patch("sys.stderr"):
            self.assertEqual(fleet_settings.current(), edited)
        self.assertEqual(fleet_settings.save(edited, edited.version).version, 6)

    @unittest.skipIf(os.geteuid() == 0, "root reads a chmod 000 file")
    def test_a_file_that_becomes_readable_again_is_re_read(self):
        good = fleet_settings.current()
        self.addCleanup(self.path.chmod, 0o644)
        chmod_with_new_ctime(self.path, 0o000)
        with patch("sys.stderr"):
            self.assertEqual(fleet_settings.current(), good)
        self.assertIn("denied", fleet_settings.last_error())
        chmod_with_new_ctime(self.path, 0o644)  # changes neither mtime nor size
        self.assertEqual(fleet_settings.current(), good)
        self.assertEqual(fleet_settings.last_error(), "")

    def test_a_stale_cache_cannot_save_over_a_newer_save_recorded_in_last_good(self):
        first = fleet_settings.current()
        other = replace(first, agents=(replace(first.agents[0], name="Smith"),) + first.agents[1:])
        fleet_settings.save(other, first.version)  # another process's save: last-good is version 2
        fleet_settings._cache[self.path] = (None, first)  # this process still caches version 1
        self.path.write_text("{not json")
        with self.assertRaises(fleet_settings.SettingsConflict) as caught:
            fleet_settings.save(first, first.version)
        self.assertEqual(caught.exception.current_version, 2)

    def test_the_restore_does_not_overwrite_a_save_that_landed_first(self):
        first = fleet_settings.load()
        self.path.unlink()
        newer = replace(first, version=2, agents=(replace(first.agents[0], name="Smith"),) + first.agents[1:])

        class Landing:  # a save wins the lock first and writes the file
            def __enter__(self):
                fleet_settings._write_json(fleet_settings.last_good_path(self_.path), newer.to_json())
                fleet_settings._write_json(self_.path, newer.to_json())

            def __exit__(self, *exc):
                return False

        self_ = self
        with patch("fleet.settings._save_lock", Landing()):
            settings = fleet_settings.load()
        self.assertEqual((settings.version, settings.agent("local").name), (2, "Smith"))
        self.assertEqual(json.loads(self.path.read_text()), newer.to_json())


def old_settings():
    """A settings document as it was written before the second local engine: no small endpoint, no team."""
    raw = sample()
    del raw["team"]
    return raw


# The live devhost file's shape when the local-small tier was retired (2026-10-12):
# Pip on local-small, its endpoint, and a team.
LIVE_BEFORE_RETIREMENT = {
    "version": 12,
    "agents": [
        {"id": "local", "name": "Forge", "handle": "forge", "avatar": "local-e0cdb706fd58.webp",
         "engine": {"runtime": "opencode", "provider": "local", "model": "ornith-1.5-q4"},
         "modes": ["tickets", "direct"], "archived": False},
        {"id": "pip", "name": "Pip", "handle": "pip", "avatar": "",
         "engine": {"runtime": "opencode", "provider": "local-small", "model": "nemotron-lightning:128k"},
         "modes": ["tickets"], "archived": False},
        {"id": "claude", "name": "Clio", "handle": "clio", "avatar": "claude-073a649105bf.webp",
         "engine": {"runtime": "claude-code", "provider": "claude", "model": "opus"},
         "modes": ["direct"], "archived": False},
        {"id": "codex", "name": "Vector", "handle": "vector", "avatar": "codex-2ab8baf0accc.webp",
         "engine": {"runtime": "opencode", "provider": "codex", "model": "gpt-5.6-terra"},
         "modes": ["direct"], "archived": False},
        {"id": "frontier", "name": "Nova", "handle": "nova", "avatar": "frontier-d1420cf03f83.webp",
         "engine": {"runtime": "auto", "provider": "frontier",
                    "models": {"claude": "opus", "codex": "gpt-5.6-terra"}},
         "modes": ["tickets", "direct"], "archived": False},
    ],
    "fleet": {"max_direct_workers": 2, "usage_threshold": 70,
              "local_endpoint": ENDPOINT,
              "local_small_endpoint": "http://172.17.0.1:8787/v1"},
    "team": {"lead": "frontier", "builders": ["local"], "piece_reviewer": "local",
             "final_reviewer": "frontier", "max_parallel": 2},
}


def live_before_retirement():
    return copy.deepcopy(LIVE_BEFORE_RETIREMENT)


class UpgradeTests(FileCase):
    def write_old(self, raw=None):
        raw = old_settings() if raw is None else raw
        self.path.write_text(json.dumps(raw))
        fleet_settings.last_good_path(self.path).write_text(json.dumps(raw))
        return raw

    def test_agent_concurrency_defaults_without_legacy_limit(self):
        raw = sample()
        for agent in raw["agents"]:
            del agent["max_concurrent"]
        settings = fleet_settings.validate(raw)
        self.assertEqual([agent.max_concurrent for agent in settings.agents], [2, 3, 3, 3])

    def test_legacy_worker_limit_fills_only_missing_agent_limits_once(self):
        raw = sample()
        raw["fleet"]["max_direct_workers"] = 5
        for agent in raw["agents"]:
            del agent["max_concurrent"]
        raw["agents"][1]["max_concurrent"] = 1
        self.assertFalse(fleet_settings.needs_upgrade(fleet_settings.upgrade(raw)))
        self.write_old(raw)
        read_only = fleet_settings.load(self.path, create=False)
        self.assertEqual([agent.max_concurrent for agent in read_only.agents], [5, 1, 5, 5])
        self.assertEqual(json.loads(self.path.read_text()), raw)

        saved = fleet_settings.load(self.path)
        self.assertEqual(saved.version, raw["version"] + 1)
        self.assertEqual([agent.max_concurrent for agent in saved.agents], [5, 1, 5, 5])
        self.assertNotIn("max_direct_workers", json.loads(self.path.read_text())["fleet"])
        self.assertEqual(fleet_settings.load(self.path), saved)

    def test_upgrade_clamps_or_ignores_stale_out_of_range_max_direct_workers(self):
        # vap-tdtb: stale/out-of-range legacy fleet.max_direct_workers must never crash startup.
        raw = sample()
        raw["fleet"]["max_direct_workers"] = 99
        upgraded = fleet_settings.upgrade(raw)
        self.assertNotIn("max_direct_workers", upgraded["fleet"])
        # Agents already had max_concurrent, so they keep their own values.
        self.assertEqual(upgraded["agents"][0]["max_concurrent"], sample()["agents"][0]["max_concurrent"])
        # When an agent lacks max_concurrent, an out-of-range legacy int is clamped to [1, MAX_CONCURRENT].
        raw2 = sample()
        raw2["fleet"]["max_direct_workers"] = 99
        del raw2["agents"][0]["max_concurrent"]
        upgraded2 = fleet_settings.upgrade(raw2)
        self.assertEqual(upgraded2["agents"][0]["max_concurrent"], fleet_settings.MAX_CONCURRENT)
        # Non-int stale value is ignored so defaults apply.
        raw3 = sample()
        raw3["fleet"]["max_direct_workers"] = "bad"
        del raw3["agents"][0]["max_concurrent"]
        upgraded3 = fleet_settings.upgrade(raw3)
        self.assertNotIn("max_direct_workers", upgraded3["fleet"])
        self.assertNotIn("max_concurrent", upgraded3["agents"][0])

    def test_a_file_without_a_team_gains_the_default_team(self):
        raw = sample()
        raw["fleet"]["local_small_endpoint"] = "http://mlbox:8787/v1"  # after the second engine, before the team
        del raw["team"]
        self.path.write_text(json.dumps(raw))
        settings = fleet_settings.load(self.path)
        self.assertEqual(settings.team.to_json(),
                         fleet_settings.default_team(raw["agents"]))
        self.assertEqual(settings.fleet.local_endpoint, raw["fleet"]["local_endpoint"])  # not a pre-engine file

    def test_a_local_agent_on_nemotron_moves_to_the_default_model_in_any_file(self):
        raw = sample()  # a current file: a team and no small endpoint
        raw["agents"][0]["engine"]["model"] = "nemotron-lightning:128k"
        raw["agents"].append({"id": "anvil", "name": "Anvil", "handle": "anvil", "avatar": "",
                              "engine": {"runtime": "opencode", "provider": "local", "model": "qwen3-coder:30b"},
                              "modes": ["direct"], "archived": False})
        self.assertTrue(fleet_settings.needs_upgrade(raw))
        self.write_old(raw)
        settings = fleet_settings.load()
        self.assertEqual(settings.version, raw["version"] + 1)
        self.assertEqual(settings.agent("local").engine.model, "ornith-1.5-q4")
        self.assertEqual(settings.agent("anvil").engine.model, "qwen3-coder:30b")  # the owner's choice stays
        self.assertEqual(settings.fleet.local_endpoint, raw["fleet"]["local_endpoint"])
        self.assertFalse(fleet_settings.needs_upgrade(json.loads(self.path.read_text())))

    def test_the_old_endpoint_is_replaced_by_the_new_server(self):
        self.write_old()
        settings = fleet_settings.load()
        self.assertEqual(settings.fleet.local_endpoint, ENDPOINT)
        self.assertEqual(set(settings.to_json()["fleet"]), {"usage_threshold", "local_endpoint"})
        self.assertIsNone(settings.agent("pip"))  # the upgrade no longer adds the retired small agent

    def test_old_default_models_move_to_ornith_and_custom_models_stay(self):
        raw = old_settings()
        raw["agents"].append({"id": "anvil", "name": "Anvil", "handle": "anvil", "avatar": "",
                              "engine": {"runtime": "opencode", "provider": "local", "model": "qwen3-coder:30b"},
                              "modes": ["direct"], "archived": False})
        self.write_old(raw)
        settings = fleet_settings.load()
        self.assertEqual(settings.agent("local").engine.model, "ornith-1.5-q4")
        self.assertEqual(settings.agent("anvil").engine.model, "qwen3-coder:30b")
        self.assertEqual(settings.agent("claude").engine.model, "opus")

    def test_the_live_file_from_before_the_retirement_loads_without_pip_or_its_endpoint(self):
        self.write_old(live_before_retirement())
        with patch("sys.stderr", new_callable=io.StringIO) as err:
            settings = fleet_settings.load()
        self.assertEqual(settings.version, 13)
        self.assertEqual([a.id for a in settings.agents], ["local", "claude", "codex", "frontier"])
        self.assertEqual(settings.fleet.to_json(), {"usage_threshold": 70, "local_endpoint": ENDPOINT})
        self.assertEqual(settings.agent("local").engine.model, "ornith-1.5-q4")  # the owner's model stays
        self.assertEqual(settings.team.to_json(), LIVE_BEFORE_RETIREMENT["team"])
        self.assertIsNone(settings.ticket_agent("local-small"))
        self.assertIn("dropped fleet.local_small_endpoint", err.getvalue())
        self.assertIn("removed agent 'pip' (Pip)", err.getvalue())
        # Written once, with its last-good copy; the next load has nothing to upgrade.
        self.assertEqual(json.loads(self.path.read_text()), settings.to_json())
        self.assertEqual(json.loads(fleet_settings.last_good_path(self.path).read_text()), settings.to_json())
        self.assertFalse(fleet_settings.needs_upgrade(json.loads(self.path.read_text())))
        with patch("fleet.settings.save") as save:
            self.assertEqual(fleet_settings.load(), settings)
        save.assert_not_called()

    def test_pip_leaves_every_team_role(self):
        raw = live_before_retirement()
        raw["team"].update(builders=["local", "pip"], piece_reviewer="pip")
        self.write_old(raw)
        team = fleet_settings.load().team
        self.assertEqual(team.builders, ("local",))
        self.assertNotIn("pip", (team.lead, team.piece_reviewer, team.final_reviewer))

    def test_an_archived_local_small_agent_is_removed_too(self):
        raw = live_before_retirement()
        raw["agents"][1]["archived"] = True
        self.write_old(raw)
        self.assertIsNone(fleet_settings.load().agent("pip"))

    def test_the_upgrade_is_written_once_as_the_next_version(self):
        self.write_old()
        first = fleet_settings.load()
        self.assertEqual(first.version, 2)
        self.assertEqual(json.loads(self.path.read_text()), first.to_json())
        self.assertEqual(json.loads(fleet_settings.last_good_path(self.path).read_text()), first.to_json())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o644)
        with patch("fleet.settings.save") as save:
            self.assertEqual(fleet_settings.load(), first)
        save.assert_not_called()

    def test_without_create_the_upgrade_stays_in_memory(self):
        raw = self.write_old(live_before_retirement())
        before = self.path.read_bytes()
        settings = fleet_settings.load(create=False)
        self.assertEqual(settings.version, 12)
        self.assertIsNone(settings.agent("pip"))
        self.assertNotIn("local_small_endpoint", settings.to_json()["fleet"])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(json.loads(fleet_settings.last_good_path(self.path).read_text()), raw)

    def test_a_broken_file_is_left_alone_and_a_last_good_copy_naming_local_small_upgrades_in_memory(self):
        good = self.write_old(live_before_retirement())
        broken = live_before_retirement()
        broken["fleet"]["usage_threshold"] = 0
        self.path.write_text(json.dumps(broken))
        before = self.path.read_bytes()
        with patch("sys.stderr"):
            served = fleet_settings.current()
        self.assertEqual(served.version, 12)
        self.assertIsNone(served.agent("pip"))
        self.assertEqual(served.fleet.local_endpoint, ENDPOINT)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(json.loads(fleet_settings.last_good_path(self.path).read_text()), good)

    def test_a_missing_file_is_restored_from_a_last_good_copy_naming_local_small(self):
        good = live_before_retirement()
        fleet_settings.last_good_path(self.path).write_text(json.dumps(good))
        settings = fleet_settings.load()
        self.assertEqual(settings.version, 13)
        self.assertIsNone(settings.agent("pip"))
        self.assertEqual(json.loads(self.path.read_text()), settings.to_json())

    def test_upgrade_leaves_its_input_unchanged(self):
        for raw, made in ((old_settings(), old_settings), (live_before_retirement(), live_before_retirement)):
            fleet_settings.upgrade(raw)
            self.assertEqual(raw, made())
            self.assertTrue(fleet_settings.needs_upgrade(raw))
        self.assertFalse(fleet_settings.needs_upgrade(sample()))
        self.assertFalse(fleet_settings.needs_upgrade([]))

    def test_a_save_that_loses_the_race_during_the_upgrade_serves_the_other_writers_file(self):
        self.write_old()
        other = fleet_settings.upgrade(old_settings())
        other["version"] = 2
        other["agents"][0]["name"] = "Smith"

        def lose(settings, version, path):
            Path(path).write_text(json.dumps(other))
            raise fleet_settings.SettingsConflict(2)

        with patch("fleet.settings.save", side_effect=lose):
            settings = fleet_settings.load()
        self.assertEqual((settings.version, settings.agent("local").name), (2, "Smith"))
        self.assertEqual(settings.to_json(), other)


class AntigravityEngineTests(unittest.TestCase):
    """Antigravity is an engine an agent may pick; no default agent uses it (vap-ysdr)."""

    def raw(self):
        raw = sample()
        raw["agents"].append({"id": "argon", "name": "Argon", "handle": "argon", "avatar": "",
                              "engine": {"runtime": "antigravity", "provider": "antigravity",
                                         "model": "gemini-4-argon-high"},
                              "modes": ["direct", "tickets"], "archived": False})
        return raw

    def test_an_antigravity_agent_validates_and_resolves_to_its_own_engine(self):
        settings = fleet_settings.validate(self.raw())
        agent = settings.agent("argon")
        self.assertEqual(settings.engine_for(agent),
                         fleet_settings.ResolvedEngine("antigravity", "antigravity", "gemini-4-argon-high", ""))
        self.assertEqual(settings.ticket_agent("antigravity"), agent)

    def test_it_is_off_by_default_and_offered_in_settings(self):
        self.assertFalse(any(a["engine"]["provider"] == "antigravity" for a in sample()["agents"]))
        options = fleet_settings.ui_engine_options()
        choice = next(e for e in options["engines"] if e["value"] == "antigravity/antigravity")
        self.assertEqual((choice["model_field"], choice["label"]), ("model", "Antigravity · antigravity"))
        self.assertEqual(options["default_models"]["antigravity"], fleet_settings.DEFAULT_ANTIGRAVITY_MODEL)

    def test_an_auto_engine_resolves_to_antigravity_with_default_or_configured_model(self):
        settings = fleet_settings.validate(self.raw())
        self.assertEqual(
            settings.engine_for(settings.agent("frontier"), "antigravity"),
            fleet_settings.ResolvedEngine("antigravity", "antigravity", fleet_settings.default_models()["antigravity"]),
        )
        custom = self.raw()
        custom["agents"][3]["engine"]["models"]["antigravity"] = "gemini-3.8-flash-medium"
        settings_custom = fleet_settings.validate(custom)
        self.assertEqual(
            settings_custom.engine_for(settings_custom.agent("frontier"), "antigravity"),
            fleet_settings.ResolvedEngine("antigravity", "antigravity", "gemini-3.8-flash-medium"),
        )


    def test_an_antigravity_agent_takes_any_team_role(self):
        # vap-cfs7: the owner wants every provider able to lead, review and build.
        raw = self.raw()
        for role in fleet_settings.TEAM_ROLES:
            raw["team"][role] = "argon"
        raw["team"]["builders"] = ["argon"]
        team = fleet_settings.validate(raw).team
        self.assertEqual((team.lead, team.piece_reviewer, team.final_reviewer, team.builders),
                         ("argon", "argon", "argon", ("argon",)))

    def test_the_default_team_may_lead_with_antigravity_when_it_is_the_only_agent(self):
        agents = [a for a in self.raw()["agents"]]
        agents.insert(0, agents.pop())  # Argon first
        alone = [agents[0], {**agents[1], "modes": ["direct"]}]
        team = fleet_settings.default_team([alone[0]])
        self.assertEqual(team["lead"], "argon")


if __name__ == "__main__":
    unittest.main()
