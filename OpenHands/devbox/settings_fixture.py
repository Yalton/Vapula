"""Test-only: a valid fleet settings document with today's four agents."""

from __future__ import annotations

import copy
from pathlib import Path

from fleet import settings as fleet_settings

SAMPLE = {
    "version": 1,
    "agents": [
        {"id": "local", "name": "Forge", "handle": "forge", "avatar": "local-3f9a1c0b2d4e.webp",
         "engine": {"runtime": "opencode", "provider": "local", "model": "nemotron-lightning:128k"},
         "modes": ["direct", "tickets"], "archived": False},
        {"id": "claude", "name": "Clio", "handle": "clio", "avatar": "",
         "engine": {"runtime": "claude-code", "provider": "claude", "model": "opus"},
         "modes": ["direct"], "archived": False},
        {"id": "codex", "name": "Vector", "handle": "vector", "avatar": "",
         "engine": {"runtime": "opencode", "provider": "codex", "model": "gpt-5.6-terra"},
         "modes": ["direct"], "archived": False},
        {"id": "frontier", "name": "Nova", "handle": "nova", "avatar": "",
         "engine": {"runtime": "auto", "provider": "frontier",
                    "models": {"claude": "opus", "codex": "gpt-5.6-terra"}},
         "modes": ["direct", "tickets"], "archived": False},
    ],
    "fleet": {"max_direct_workers": 2, "usage_threshold": 70,
              "local_endpoint": "http://172.17.0.1:8787/v1"},
}

SAMPLE["team"] = fleet_settings.default_team(SAMPLE["agents"], SAMPLE["fleet"]["max_direct_workers"])


def sample():
    """A fresh copy of SAMPLE to change freely."""
    return copy.deepcopy(SAMPLE)


# The retired local-small tier's ticket agent, as settings files written before
# its retirement have it (beside fleet.local_small_endpoint): what upgrade() removes.
PIP = {"id": "pip", "name": "Pip", "handle": "pip", "avatar": "",
       "engine": {"runtime": "opencode", "provider": "local-small", "model": "nemotron-lightning:128k"},
       "modes": ["tickets"], "archived": False}


def with_pip(raw=None):
    """*raw* (default: a fresh sample) as a pre-retirement file: PIP and its endpoint added; returns *raw*."""
    raw = sample() if raw is None else raw
    raw["agents"].append(copy.deepcopy(PIP))
    raw["fleet"]["local_small_endpoint"] = "http://mlbox:8787/v1"
    return raw


def write_settings(path, raw=None):
    """Write *raw* (default: SAMPLE) as a fresh settings file at *path*, version 1; return the Settings."""
    raw = sample() if raw is None else raw
    path = Path(path)
    path.unlink(missing_ok=True)
    fleet_settings._cache.pop(path, None)
    fleet_settings._errors.pop(path, None)
    return fleet_settings.save(fleet_settings.validate(dict(raw, version=0)), 0, path)
