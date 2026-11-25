"""Test-only: a valid fleet settings document with today's four agents."""

from __future__ import annotations

import copy
from pathlib import Path

from fleet import settings as fleet_settings

SAMPLE = {
    "version": 1,
    "agents": [
        {"id": "local", "name": "Forge", "handle": "forge", "avatar": "local-3f9a1c0b2d4e.webp",
         "engine": {"runtime": "opencode", "provider": "local", "model": "ornith-1.5-q4"},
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
    "fleet": {"usage_threshold": 70,
              "local_endpoint": "http://172.17.0.1:8787/v1"},
}

for agent in SAMPLE["agents"]:
    agent["max_concurrent"] = fleet_settings.default_max_concurrent(agent["engine"]["provider"])

SAMPLE["team"] = fleet_settings.default_team(SAMPLE["agents"])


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


def plain_engines():
    """Each provider's engine on its runtime's default model, for tests that run a plain Config."""
    from fleet import claude_worker, launch, opencode_worker
    return {"local": fleet_settings.ResolvedEngine("opencode", "local", opencode_worker.MODEL, opencode_worker.BASE_URL),
            "claude": fleet_settings.ResolvedEngine("claude-code", "claude", claude_worker.MODEL),
            "codex": fleet_settings.ResolvedEngine("opencode", "codex", launch.CODEX_MODEL),
            "antigravity": fleet_settings.ResolvedEngine("antigravity", "antigravity",
                                                         fleet_settings.DEFAULT_ANTIGRAVITY_MODEL)}



def _engine_config():
    from vapula.config import Config

    class EngineConfig(Config):
        """A plain Config whose contacts resolve an engine, as LiveConfig's do.

        The fleet never launches without an agent engine and a plain Config resolves none, so tests
        that launch workers use this: every listed contact runs each provider on its default model.
        """

        def engine_for(self, contact_id, provider):
            known = any(c.id == contact_id for c in self.contacts)
            return plain_engines().get(provider) if known else None

        def planner_engine(self, provider, contact_id=None):
            return plain_engines().get(provider)

    return EngineConfig


EngineConfig = _engine_config()


def tier_engine(tier):
    """The plain engine a launch on *tier* runs (an unknown tier launches as local, as launch.start does)."""
    return plain_engines()[tier if tier in ("claude", "codex") else "local"]


def tier_models(tier):
    """The model keyword arguments launch.start passes a runtime for tier_engine(*tier*)."""
    engine = tier_engine(tier)
    return {"model": engine.model, **({"base_url": engine.endpoint} if engine.provider == "local" else {})}
