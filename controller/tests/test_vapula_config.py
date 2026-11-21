"""Vapula configuration: contacts, allowlist, and the login hash."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from vapula import config

GOOD = {
    "contacts": [
        {"id": "local", "name": "Local", "tier": "local", "provider": None, "modes": ["tickets", "direct"]},
        {"id": "claude", "name": "Claude", "tier": "frontier", "provider": "claude", "modes": ["direct"]},
    ],
    "repos": ["yalt/agent-integration-lab"],
    "password_scrypt": "",
    "max_direct_workers": 2,
}


def write(data):
    handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
    json.dump(data, handle)
    handle.close()
    return Path(handle.name)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.good = json.loads(json.dumps(GOOD))
        self.good["password_scrypt"] = config.hash_password("pw")

    def load_with(self, extra):
        return config.load(write({**self.good, **extra}))

    def test_loads_valid_config(self):
        loaded = config.load(write(self.good))
        self.assertEqual(loaded.contact("claude").provider, "claude")
        self.assertEqual(loaded.contact("local").modes, ("tickets", "direct"))
        self.assertIsNone(loaded.contact("nobody"))
        self.assertEqual(loaded.repos, ("yalt/agent-integration-lab",))

    def test_rejects_bad_fields(self):
        cases = [
            ("duplicate id", lambda d: d["contacts"].append(dict(d["contacts"][0]))),
            ("unknown tier", lambda d: d["contacts"][0].update(tier="gpu")),
            ("unknown provider", lambda d: d["contacts"][1].update(provider="gemini")),
            ("provider on local", lambda d: d["contacts"][0].update(provider="claude")),
            ("unknown mode", lambda d: d["contacts"][0].update(modes=["chat"])),
            ("bad repo", lambda d: d.update(repos=["not a repo"])),
            ("bad workers", lambda d: d.update(max_direct_workers=0)),
            ("missing hash", lambda d: d.update(password_scrypt="")),
        ]
        for label, mutate in cases:
            with self.subTest(label):
                data = json.loads(json.dumps(self.good))
                mutate(data)
                with self.assertRaises(config.ConfigError):
                    config.load(write(data))

    def test_password_round_trip(self):
        stored = config.hash_password("correct horse")
        self.assertTrue(config.check_password(stored, "correct horse"))
        self.assertFalse(config.check_password(stored, "wrong"))
        self.assertFalse(config.check_password("garbage", "x"))
        self.assertNotEqual(stored, config.hash_password("correct horse"))  # salted

    def test_repos_optional_and_org_default(self):
        data = json.loads(json.dumps(self.good))
        del data["repos"]
        loaded = config.load(write(data))
        self.assertEqual(loaded.repos, ())
        self.assertEqual(loaded.new_repo_org, "fleet")
        data["new_repo_org"] = "agents"
        self.assertEqual(config.load(write(data)).new_repo_org, "agents")

    def test_bad_org_rejected(self):
        data = json.loads(json.dumps(self.good))
        data["new_repo_org"] = "a/b"
        with self.assertRaises(config.ConfigError):
            config.load(write(data))

    def test_team_limits_default_and_override(self):
        cfg = self.load_with({})
        self.assertEqual(cfg.limit("pieces"), 12)
        self.assertIsNone(cfg.limit("worker_budget"))  # the fleet's own per-worker budget
        self.assertIsNone(cfg.limit("final_review_budget"))  # no cap of its own either
        self.assertEqual((cfg.limit("lead_timeout_seconds"), cfg.limit("builder_timeout_seconds")),
                         (1800, None))  # builders: no wall-clock limit (vap-53ck)
        self.assertEqual((cfg.limit("piece_review_timeout_seconds"), cfg.limit("final_review_timeout_seconds")),
                         (900, 900))
        cfg = self.load_with({"team": {"pieces": 6}})
        self.assertEqual((cfg.limit("pieces"), cfg.limit("lead_runs")), (6, 25))
        cfg = self.load_with({"team": {"worker_budget": 300_000, "final_review_budget": 900_000}})
        self.assertEqual((cfg.limit("worker_budget"), cfg.limit("final_review_budget")), (300_000, 900_000))
        cfg = self.load_with({"team": {"piece_review_timeout_seconds": 60}})
        self.assertEqual(cfg.limit("piece_review_timeout_seconds"), 60)

    def test_agent_message_limits_default_and_override(self):
        cfg = self.load_with({})
        names = ("message_chars", "messages_per_attempt", "message_interval_seconds", "messages_per_job",
                 "pair_exchanges", "agent_wakes", "repeat_window_seconds")
        self.assertEqual([cfg.limit(n) for n in names], [4000, 12, 10, 300, 6, 4, 600])
        cfg = self.load_with({"team": {"agent_wakes": 2, "messages_per_job": 50}})
        self.assertEqual((cfg.limit("agent_wakes"), cfg.limit("messages_per_job"), cfg.limit("pair_exchanges")),
                         (2, 50, 6))
        with self.assertRaises(config.ConfigError):
            self.load_with({"team": {"message_chars": 0}})
        # A message must fit one 16 KB inbox read, whatever config.json says.
        self.assertEqual(self.load_with({"team": {"message_chars": 50_000}}).limit("message_chars"), 16000)
        self.assertEqual(self.load_with({"team": {"message_chars": 8000}}).limit("message_chars"), 8000)

    def test_the_old_budget_key_still_sets_the_worker_budget(self):
        cfg = self.load_with({"team": {"budget": 300_000}})
        self.assertEqual(cfg.limit("worker_budget"), 300_000)
        with self.assertRaises(config.ConfigError):
            self.load_with({"team": {"budget": 300_000, "worker_budget": 400_000}})

    def test_bad_team_limits_are_refused(self):
        for raw in ({"team": {"pieces": 0}}, {"team": {"surprise": 1}}, {"team": []},
                    {"team": {"worker_budget": 0}}, {"team": {"final_review_budget": True}},
                    {"team": {"piece_review_timeout_seconds": 0}}):
            with self.subTest(raw=raw), self.assertRaises(config.ConfigError):
                self.load_with(raw)

    def test_a_leftover_review_models_map_runs_no_model(self):
        # Every model the fleet runs is an agent: the old reviewer model map is read by nothing.
        cfg = self.load_with({"review_models": {"qwen": "gpt-oss"}})
        self.assertFalse(hasattr(cfg, "review_models"))
