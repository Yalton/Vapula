"""Fleet settings: validation, engines, migration, load/save and the live cache."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import settings as fleet_settings
from settings_fixture import sample


def field_of(raw):
    """The field a validation failure names, or None when *raw* is valid."""
    try:
        fleet_settings.validate(raw)
    except fleet_settings.SettingsError as exc:
        return exc.field
    return None


class ValidationTests(unittest.TestCase):
    def test_sample_round_trips(self):
        settings = fleet_settings.validate(sample())
        self.assertEqual(settings.to_json(), sample())
        self.assertEqual(settings.agent("local").engine.model, "nemotron-lightning:128k")
        self.assertIsNone(settings.agent("nobody"))

    def test_every_bad_field_is_named(self):
        cases = [
            (lambda r: r.update(extra=1), ""),
            (lambda r: r.pop("fleet"), ""),
            (lambda r: r.update(version=-1), "version"),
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
            (lambda r: r["fleet"].update(max_direct_workers=0), "fleet.max_direct_workers"),
            (lambda r: r["fleet"].update(max_direct_workers=17), "fleet.max_direct_workers"),
            (lambda r: r["fleet"].update(max_direct_workers=True), "fleet.max_direct_workers"),
            (lambda r: r["fleet"].update(usage_threshold=101), "fleet.usage_threshold"),
            (lambda r: r["fleet"].update(local_endpoint="ftp://host/v1"), "fleet.local_endpoint"),
            (lambda r: r["fleet"].update(local_endpoint="http://user@host/v1"), "fleet.local_endpoint"),
            (lambda r: r["fleet"].update(local_endpoint="http:///v1"), "fleet.local_endpoint"),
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
                                  (["opencode"], "local")):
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

    def test_endpoint_loses_its_trailing_slash(self):
        raw = sample()
        raw["fleet"]["local_endpoint"] = "http://mlbox:11434/v1/"
        self.assertEqual(fleet_settings.validate(raw).fleet.local_endpoint, "http://mlbox:11434/v1")


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.settings = fleet_settings.validate(sample())

    def test_local_engine_carries_the_fleet_endpoint(self):
        local = self.settings.agent("local")
        self.assertEqual(self.settings.engine_for(local), fleet_settings.ResolvedEngine(
            "opencode", "local", "nemotron-lightning:128k", "http://172.17.0.1:8787/v1"))
        self.assertEqual(self.settings.engine_for(local, "local").model, "nemotron-lightning:128k")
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

    def test_ticket_agent_is_the_active_tickets_agent_of_a_provider(self):
        self.assertEqual(self.settings.ticket_agent("local").id, "local")
        self.assertEqual(self.settings.ticket_agent("frontier").id, "frontier")
        self.assertIsNone(self.settings.ticket_agent("claude"))

    def test_summaries(self):
        self.assertEqual(self.settings.agent("local").engine.summary(),
                         "OpenCode · local · nemotron-lightning:128k")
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


if __name__ == "__main__":
    unittest.main()
