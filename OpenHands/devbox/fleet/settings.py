"""Fleet settings: the agents, their engines and three fleet limits, in one owner-edited file.

Messenger writes it (from its settings page); Messenger and the scanner read
it. It holds no secrets: the owner password and API clients stay in
messenger.json, credentials with the broker.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

ID = re.compile(r"[a-z][a-z0-9-]{0,31}")
HANDLE = re.compile(r"[a-z0-9_]{1,24}")
# <agent id>-<12 hex of the image's sha256>.<kind>, as avatar_name() makes them.
AVATAR = re.compile(r"[a-z][a-z0-9-]{0,31}-[0-9a-f]{12}\.(?:webp|png)")
MODES = ("direct", "tickets")
PROVIDERS = ("local", "claude", "codex", "frontier")
# The one table of allowed engines: (runtime, provider) -> the model field it takes.
# A new engine type is added here (and taught to fleet/launch.py), nowhere else.
ENGINES = {("opencode", "local"): "model", ("opencode", "codex"): "model",
           ("claude-code", "claude"): "model", ("auto", "frontier"): "models"}
AUTO_PROVIDERS = ("claude", "codex")
RUNTIME_LABELS = {"opencode": "OpenCode", "claude-code": "Claude Code", "auto": "Auto"}
MODEL_LIMIT = 200
NAME_LIMIT = 40
ENDPOINT_LIMIT = 500
# Migration defaults. ChatGPT-plan accounts reject the older *-codex models (probe, 2026-09-23).
CODEX_MODEL = "gpt-5.6-terra"
DEFAULT_LOCAL_MODEL = "nemotron-lightning:128k"
DEFAULT_CLAUDE_MODEL = "opus"  # an alias for the current Opus model
DEFAULT_ENDPOINT = "http://172.17.0.1:8787/v1"
# Today's personas, by contact id: (name, handle, bundled portrait in the UI build).
PERSONAS = {"local": ("Forge", "forge", "forge.webp"), "claude": ("Clio", "clio", "clio.webp"),
            "codex": ("Vector", "vector", "vector.webp"), "frontier": ("Nova", "nova", "nova.webp")}
# Migrated when messenger.json has no contacts: today's four agents.
DEFAULT_CONTACTS = (
    {"id": "local", "tier": "local", "provider": None, "modes": ["tickets", "direct"]},
    {"id": "claude", "tier": "frontier", "provider": "claude", "modes": ["direct"]},
    {"id": "codex", "tier": "frontier", "provider": "codex", "modes": ["direct"]},
    {"id": "frontier", "tier": "frontier", "provider": None, "modes": ["tickets", "direct"]},
)
TOP_KEYS = {"version", "agents", "fleet"}
AGENT_KEYS = {"id", "name", "handle", "avatar", "engine", "modes", "archived"}
FLEET_KEYS = {"max_direct_workers", "usage_threshold", "local_endpoint"}


class SettingsError(ValueError):
    """Invalid settings; *field* is the dotted path of the offending value ("" for the whole file)."""

    def __init__(self, message, field=""):
        super().__init__(f"{field}: {message}" if field else message)
        self.message, self.field = message, field


class SettingsConflict(RuntimeError):
    """The file changed since the caller read it (another save won)."""

    def __init__(self, current_version):
        super().__init__(f"settings changed elsewhere (now version {current_version})")
        self.current_version = current_version


@dataclass(frozen=True)
class Engine:
    runtime: str
    provider: str
    model: str = ""
    models: tuple[tuple[str, str], ...] = ()  # auto only: (("claude", m), ("codex", m))

    def model_for(self, provider=None):
        return dict(self.models).get(provider, "") if self.runtime == "auto" else self.model

    def summary(self):
        """A short label such as "OpenCode · local · qwen3-coder:30b"."""
        if self.runtime == "auto":
            models = dict(self.models)
            model = " / ".join(models[name] for name in AUTO_PROVIDERS)
        else:
            model = self.model
        return f"{RUNTIME_LABELS[self.runtime]} · {self.provider} · {model}"

    def to_json(self):
        data = {"runtime": self.runtime, "provider": self.provider}
        if self.runtime == "auto":
            data["models"] = dict(self.models)
        else:
            data["model"] = self.model
        return data


@dataclass(frozen=True)
class Agent:
    id: str
    name: str
    handle: str
    avatar: str
    engine: Engine
    modes: tuple[str, ...]
    archived: bool = False

    def to_json(self):
        return {"id": self.id, "name": self.name, "handle": self.handle, "avatar": self.avatar,
                "engine": self.engine.to_json(), "modes": list(self.modes), "archived": self.archived}


@dataclass(frozen=True)
class Fleet:
    max_direct_workers: int
    usage_threshold: int
    local_endpoint: str

    def to_json(self):
        return {"max_direct_workers": self.max_direct_workers, "usage_threshold": self.usage_threshold,
                "local_endpoint": self.local_endpoint}


@dataclass(frozen=True)
class ResolvedEngine:
    """What one launch runs: the runtime, the provider it bills, the model and (local only) the endpoint."""
    runtime: str
    provider: str
    model: str
    endpoint: str = ""


@dataclass(frozen=True)
class Settings:
    version: int
    agents: tuple[Agent, ...]
    fleet: Fleet

    def agent(self, agent_id):
        return next((a for a in self.agents if a.id == agent_id), None)

    def active(self):
        return tuple(a for a in self.agents if not a.archived)

    def ticket_agent(self, provider):
        """The one non-archived agent that takes *provider*'s tickets, or None."""
        return next((a for a in self.active() if a.engine.provider == provider and "tickets" in a.modes), None)

    def engine_for(self, agent, provider=None):
        """The engine one launch of *agent* runs on *provider*.

        An auto agent needs the provider the usage gate chose (claude runs
        Claude Code, codex runs OpenCode). Any other agent runs its own
        provider; naming another one is a ValueError.
        """
        engine = agent.engine
        if engine.runtime == "auto":
            if provider not in AUTO_PROVIDERS:
                raise ValueError(f"{agent.id}: an auto engine needs claude or codex, not {provider!r}")
            runtime = "claude-code" if provider == "claude" else "opencode"
            return ResolvedEngine(runtime, provider, engine.model_for(provider))
        if provider not in (None, engine.provider):
            raise ValueError(f"{agent.id} runs {engine.provider}, not {provider}")
        endpoint = self.fleet.local_endpoint if engine.provider == "local" else ""
        return ResolvedEngine(engine.runtime, engine.provider, engine.model, endpoint)

    def to_json(self):
        return {"version": self.version, "agents": [a.to_json() for a in self.agents],
                "fleet": self.fleet.to_json()}


def _object(raw, keys, field):
    if not isinstance(raw, dict):
        raise SettingsError("must be an object", field)
    unknown = sorted(str(key) for key in set(raw) - keys)
    if unknown:
        raise SettingsError(f"unknown key {unknown[0]!r}", field)
    missing = sorted(keys - set(raw))
    if missing:
        raise SettingsError(f"missing key {missing[0]!r}", field)
    return raw


def _text(value, field, limit, what):
    if (not isinstance(value, str) or not value or len(value) > limit or not value.isprintable()
            or value != value.strip()):
        raise SettingsError(f"{what} must be 1-{limit} printable characters without surrounding spaces",
                            field)
    return value


def _int(value, low, high, field):
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise SettingsError(f"must be an integer {low}-{high}", field)
    return value


def _engine(raw, field):
    if not isinstance(raw, dict):
        raise SettingsError("engine must be an object", field)
    runtime, provider = raw.get("runtime"), raw.get("provider")
    kind = ENGINES.get((runtime, provider)) if isinstance(runtime, str) and isinstance(provider, str) else None
    if kind is None:
        raise SettingsError(f"unsupported engine {runtime!r} + {provider!r}", field)
    _object(raw, {"runtime", "provider", kind}, field)
    if kind == "model":
        return Engine(runtime, provider, _text(raw["model"], f"{field}.model", MODEL_LIMIT, "model"))
    models = _object(raw["models"], set(AUTO_PROVIDERS), f"{field}.models")
    return Engine(runtime, provider, "", tuple(
        (name, _text(models[name], f"{field}.models.{name}", MODEL_LIMIT, "model")) for name in AUTO_PROVIDERS))


def _endpoint(value, field):
    message = "must be an http(s) URL with a host"
    if (not isinstance(value, str) or not value or len(value) > ENDPOINT_LIMIT or not value.isprintable()
            or any(ch.isspace() for ch in value) or "@" in value):
        raise SettingsError(message, field)
    try:
        parts = urlsplit(value)
        parts.port  # noqa: B018 - raises ValueError for a bad port
    except ValueError:
        raise SettingsError(message, field) from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise SettingsError(message, field)
    return value.rstrip("/")


def _agent(item, field):
    _object(item, AGENT_KEYS, field)
    agent_id = item["id"]
    if not isinstance(agent_id, str) or not ID.fullmatch(agent_id):
        raise SettingsError("id must be a-z, 0-9 and -, starting with a letter, at most 32", f"{field}.id")
    name = _text(item["name"], f"{field}.name", NAME_LIMIT, "name")
    handle = item["handle"]
    if not isinstance(handle, str) or not HANDLE.fullmatch(handle):
        raise SettingsError("handle must be 1-24 of a-z, 0-9 and _", f"{field}.handle")
    avatar = item["avatar"]
    if not isinstance(avatar, str) or avatar and not AVATAR.fullmatch(avatar):
        raise SettingsError("avatar must be an uploaded picture's file name or empty", f"{field}.avatar")
    engine = _engine(item["engine"], f"{field}.engine")
    modes = item["modes"]
    if (not isinstance(modes, list) or not modes or any(mode not in MODES for mode in modes)
            or len(set(modes)) != len(modes)):
        raise SettingsError("modes must be a non-empty subset of direct, tickets", f"{field}.modes")
    archived = item["archived"]
    if not isinstance(archived, bool):
        raise SettingsError("archived must be true or false", f"{field}.archived")
    return Agent(agent_id, name, handle, avatar, engine, tuple(modes), archived)


def validate(raw) -> Settings:
    """The Settings in *raw*, or SettingsError naming the first bad field."""
    _object(raw, TOP_KEYS, "")
    version = _int(raw["version"], 0, 10**9, "version")
    items = raw["agents"]
    if not isinstance(items, list) or not items:
        raise SettingsError("at least one agent is required", "agents")
    agents, ids = [], set()
    for index, item in enumerate(items):
        agent = _agent(item, f"agents.{index}")
        if agent.id in ids:
            raise SettingsError(f"duplicate id {agent.id}", f"agents.{index}.id")
        ids.add(agent.id)
        agents.append(agent)
    handles, tickets = {}, {}
    for index, agent in enumerate(agents):
        if agent.archived:
            continue
        if agent.handle in handles:
            raise SettingsError(f"@{agent.handle} is taken by {handles[agent.handle]}", f"agents.{index}.handle")
        handles[agent.handle] = agent.name
        if "tickets" in agent.modes:
            provider = agent.engine.provider
            if provider in tickets:
                raise SettingsError(f"{tickets[provider]} already takes {provider} tickets",
                                    f"agents.{index}.modes")
            tickets[provider] = agent.name
    if not any(not a.archived and "direct" in a.modes for a in agents):
        index = next((i for i, a in enumerate(agents) if "direct" in a.modes), None)
        raise SettingsError("at least one active agent must take direct tasks",
                            f"agents.{index}.archived" if index is not None else "agents.0.modes")
    fleet_raw = _object(raw["fleet"], FLEET_KEYS, "fleet")
    fleet = Fleet(_int(fleet_raw["max_direct_workers"], 1, 16, "fleet.max_direct_workers"),
                  _int(fleet_raw["usage_threshold"], 1, 100, "fleet.usage_threshold"),
                  _endpoint(fleet_raw["local_endpoint"], "fleet.local_endpoint"))
    return Settings(version, tuple(agents), fleet)


def new_agent_id(handle, taken):
    """A new agent's permanent id, from its handle: "big_forge" -> "big-forge", then -2, -3 on collision."""
    base = handle.replace("_", "-")[:29]
    if not base[:1].isalpha():
        base = f"a-{base}"[:29]
    n = 1
    while True:
        suffix = "" if n == 1 else f"-{n}"
        candidate = f"{base[:32 - len(suffix)]}{suffix}"
        if candidate not in taken:
            return candidate
        n += 1
