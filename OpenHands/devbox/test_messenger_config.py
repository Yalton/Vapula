"""Messenger configuration: contacts, allowlist, and the login hash."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from messenger import config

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
