"""Fleet settings: agents, engines, limits and the default team in one owner-edited file.

Vapula writes it (from its settings page); Vapula and the scanner read
it. It holds no secrets: the owner password and API clients stay in
config.json, credentials with the broker.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from fleet import usage

ID = re.compile(r"[a-z][a-z0-9-]{0,31}")
HANDLE = re.compile(r"[a-z0-9_]{1,24}")
# <agent id>-<12 hex of the image's sha256>.<kind>, as avatar_name() makes them.
AVATAR = re.compile(r"[a-z][a-z0-9-]{0,31}-[0-9a-f]{12}\.(?:webp|png)")
MODES = ("direct", "tickets")
PROVIDERS = ("local", "claude", "codex", "antigravity", "frontier")
# The providers that run OpenCode on the fleet endpoint (fleet.local_endpoint).
LOCAL_PROVIDERS = usage.LOCAL_TIERS
# The one table of allowed engines: (runtime, provider) -> the model field it takes.
# A new engine type is added here (and taught to fleet/launch.py), nowhere else.
ENGINES = {("opencode", "local"): "model", ("opencode", "codex"): "model", ("claude-code", "claude"): "model",
           ("antigravity", "antigravity"): "model", ("auto", "frontier"): "models"}
AUTO_PROVIDERS = ("claude", "codex", "antigravity")
AUTO_RUNTIMES = {"claude": "claude-code", "codex": "opencode", "antigravity": "antigravity"}
RUNTIME_LABELS = {"opencode": "OpenCode", "claude-code": "Claude Code", "antigravity": "Antigravity", "auto": "Auto", "cli": "CLI"}
MAX_CLI_PROVIDERS = 16
CLI_COMMAND_LIMIT = 400
BUILTIN_PROVIDERS = frozenset(PROVIDERS)
MODEL_LIMIT = 200
NAME_LIMIT = 40
ENDPOINT_LIMIT = 500
# Migration defaults. ChatGPT-plan accounts reject the older *-codex models (probe, 2026-09-23).
CODEX_MODEL = "gpt-5.6-terra"
DEFAULT_LOCAL_MODEL = "ornith-1.5-q4"  # the llama.cpp server on llmhost
DEFAULT_CLAUDE_MODEL = "opus"  # an alias for the current Opus model
# agy's base Gemini slug: agy picks its default thinking level (gemini-4-argon-high etc. pin one).
DEFAULT_ANTIGRAVITY_MODEL = "gemini-4-argon"
# The retired local-small tier (Nemotron on mlbox, ticket agent Pip). A settings
# file that still names it is upgraded without it (upgrade()).
RETIRED_PROVIDER = "local-small"
RETIRED_FLEET_KEY = "local_small_endpoint"
# The local default before the second local engine. It is gone from mlbox, so the
# upgrade moves every local agent still on it to the default.
OLD_LOCAL_MODEL = "nemotron-lightning:128k"
# Today's personas, by contact id: (name, handle, bundled portrait in the UI build).
PERSONAS = {"local": ("Forge", "forge", "forge.webp"), "claude": ("Clio", "clio", "clio.webp"),
            "codex": ("Vector", "vector", "vector.webp"), "frontier": ("Nova", "nova", "nova.webp")}
# Migrated when config.json has no contacts: today's four agents.
DEFAULT_CONTACTS = (
    {"id": "local", "tier": "local", "provider": None, "modes": ["tickets", "direct"]},
    {"id": "claude", "tier": "frontier", "provider": "claude", "modes": ["direct"]},
    {"id": "codex", "tier": "frontier", "provider": "codex", "modes": ["direct"]},
    {"id": "frontier", "tier": "frontier", "provider": None, "modes": ["tickets", "direct"]},
)
TOP_KEYS = {"version", "agents", "fleet", "team"}
TEAM_KEYS = {"lead", "builders", "piece_reviewer", "final_reviewer", "max_parallel"}
TEAM_ROLES = ("lead", "piece_reviewer", "final_reviewer")
TEAM_BUILDERS = 8
TEAM_PARALLEL = 8
TIER_COST = {"local": 1, "codex": 2, "claude": 2, "antigravity": 2, "frontier": 3}
AGENT_KEYS = {"id", "name", "handle", "avatar", "engine", "modes", "archived"}
# Optional agent keys: a settings file written before them stays valid.
AGENT_OPTIONAL_KEYS = {"past_usage_gate", "max_concurrent"}
MAX_CONCURRENT = 16
FLEET_KEYS = {"usage_threshold", "local_endpoint"}
LEGACY_WORKER_LIMIT = "max_direct_workers"
# Optional fleet keys: a settings file written before them stays valid.
FLEET_OPTIONAL_KEYS = {LEGACY_WORKER_LIMIT, "trusted_labelers", "repo_trusted_labelers", "bot_grant_skip", "org_owners",
                       "max_running_agents", "cli_providers"}
# fleet.max_running_agents: how many agent containers (scan workers, reviews, repairs, direct
# tasks, evals) may run on the host at once. Each scan launches until that many run (vap-emhw.1).
DEFAULT_MAX_RUNNING_AGENTS = 4
MAX_RUNNING_AGENTS = 16
# fleet.org_owners is {"org": login}: the person who counts as the owner of every repository
# of an organisation they run (vap-ygpv). The scanner cannot read an organisation's members,
# and a user-owned repository's owner is its owner login; this gives an organisation one.
MAX_ORG_OWNERS = 50
# Gitea logins, beyond each repo's owner and the bot, whose `agent` label the
# scanner accepts on any tracked repository (agent-fleet-scan.py).
LOGIN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$")
MAX_TRUSTED_LABELERS = 50
# fleet.repo_trusted_labelers is {"owner/repo": [login, ...]}: logins trusted on
# that one repository. It lives here on devhost, never in the repository's own
# .fleet.json, which anyone who can push the repository could edit (vap-7nvb).
REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
MAX_TRUSTED_REPOS = 100
# fleet.bot_grant_skip is ["owner/repo", ...]: the owner's repositories the scan
# never grants the bot write access on (agent-fleet-scan.py grant_bot_access).
# Absent means this default, which skips nothing.
DEFAULT_BOT_GRANT_SKIP = ()
MAX_GRANT_SKIP = 200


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
    fallback_model: str = ""  # auto only: optional model on fleet.local_endpoint

    def model_for(self, provider=None):
        return dict(self.models).get(provider, "") if self.runtime == "auto" else self.model

    def summary(self, label=None):
        """A short label such as "OpenCode · local · qwen3-coder:30b".

        *label*(provider, model) may return a display name for a model, or
        None for the raw id. It must not touch the network.
        """
        def shown(provider, model):
            return (label(provider, model) if label else None) or model
        if self.runtime == "auto":
            models = dict(self.models)
            order = [*AUTO_PROVIDERS, *(name for name in models if name not in AUTO_PROVIDERS)]
            model = " / ".join(shown(name, models[name]) for name in order if name in models)
            if self.fallback_model:
                model += f" / local {shown('local', self.fallback_model)}"
        else:
            model = shown(self.provider, self.model)
        return f"{RUNTIME_LABELS.get(self.runtime, self.runtime)} · {self.provider} · {model}"

    def to_json(self):
        data = {"runtime": self.runtime, "provider": self.provider}
        if self.runtime == "auto":
            data["models"] = dict(self.models)
            if self.fallback_model:
                data["fallback_model"] = self.fallback_model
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
    max_concurrent: int
    archived: bool = False
    # Allowed past the usage gate: this agent's work ignores fleet.usage_threshold and runs until
    # the vendor refuses (fleet.usage.VENDOR_LIMIT). A job may override it either way.
    past_usage_gate: bool = False

    def to_json(self):
        data = {"id": self.id, "name": self.name, "handle": self.handle, "avatar": self.avatar,
                "engine": self.engine.to_json(), "modes": list(self.modes), "archived": self.archived,
                "max_concurrent": self.max_concurrent}
        if self.past_usage_gate:
            data["past_usage_gate"] = True
        return data


@dataclass(frozen=True)
class CliProvider:
    """An owner-configured CLI-spawnable frontier provider (e.g. Qwen, Grok) (vap-3nb1)."""
    id: str
    label: str
    command: str
    models_command: str = ""
    default_model: str = ""
    auth_dir: str = ""

    def to_json(self):
        data = {"id": self.id, "label": self.label, "command": self.command}
        if self.models_command:
            data["models_command"] = self.models_command
        if self.default_model:
            data["default_model"] = self.default_model
        if self.auth_dir:
            data["auth_dir"] = self.auth_dir
        return data


@dataclass(frozen=True)
class Fleet:
    usage_threshold: int
    local_endpoint: str
    trusted_labelers: tuple[str, ...] = ()
    # (repository, logins) pairs in file order; repository names keep their case.
    repo_trusted_labelers: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # None when the file does not set it: the default applies and is not written back.
    bot_grant_skip: tuple[str, ...] | None = None
    # (organisation, owner login) pairs in file order.
    org_owners: tuple[tuple[str, str], ...] = ()
    # None when the file does not set it: DEFAULT_MAX_RUNNING_AGENTS applies and is not written back.
    max_running_agents: int | None = None
    # Owner-configured CLI-spawnable frontier providers (vap-3nb1).
    cli_providers: tuple[CliProvider, ...] = ()

    def cli_provider(self, provider_id: str) -> CliProvider | None:
        return next((p for p in self.cli_providers if p.id == provider_id), None)

    def running_agent_limit(self):
        """How many agent containers may run on the host at once."""
        return DEFAULT_MAX_RUNNING_AGENTS if self.max_running_agents is None else self.max_running_agents

    def org_owner(self, org):
        """The login fleet.org_owners names as *org*'s owner, matched in any case, or None."""
        wanted = org.lower()
        return next((login for name, login in self.org_owners if name.lower() == wanted), None)

    def grant_skip(self):
        """The owner/repo names the scan never grants the bot access on, lower-cased."""
        names = DEFAULT_BOT_GRANT_SKIP if self.bot_grant_skip is None else self.bot_grant_skip
        return frozenset(name.lower() for name in names)

    def labelers_for(self, repo):
        """The logins fleet.repo_trusted_labelers trusts on *repo*, whose name matches in any case."""
        wanted = repo.lower()
        return next((names for name, names in self.repo_trusted_labelers if name.lower() == wanted), ())

    def endpoint(self, provider):
        """The fleet endpoint *provider* runs on: fleet.local_endpoint for local, "" for the others."""
        return self.local_endpoint if provider in LOCAL_PROVIDERS else ""

    def to_json(self):
        data = {"usage_threshold": self.usage_threshold,
                "local_endpoint": self.local_endpoint}
        if self.trusted_labelers:
            data["trusted_labelers"] = list(self.trusted_labelers)
        if self.repo_trusted_labelers:
            data["repo_trusted_labelers"] = {repo: list(names) for repo, names in self.repo_trusted_labelers}
        if self.bot_grant_skip is not None:
            data["bot_grant_skip"] = list(self.bot_grant_skip)
        if self.org_owners:
            data["org_owners"] = dict(self.org_owners)
        if self.max_running_agents is not None:
            data["max_running_agents"] = self.max_running_agents
        if self.cli_providers:
            data["cli_providers"] = [p.to_json() for p in self.cli_providers]
        return data


@dataclass(frozen=True)
class Team:
    lead: str
    builders: tuple[str, ...]
    piece_reviewer: str
    final_reviewer: str
    max_parallel: int

    def to_json(self):
        return {"lead": self.lead, "builders": list(self.builders), "piece_reviewer": self.piece_reviewer,
                "final_reviewer": self.final_reviewer, "max_parallel": self.max_parallel}


@dataclass(frozen=True)
class ResolvedEngine:
    """What one launch runs: the runtime, the provider it bills, the model and (local providers only) the endpoint."""
    runtime: str
    provider: str
    model: str
    endpoint: str = ""


@dataclass(frozen=True)
class Settings:
    version: int
    agents: tuple[Agent, ...]
    fleet: Fleet
    team: Team | None = None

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
            if provider == "local" and engine.fallback_model:
                return ResolvedEngine("opencode", "local", engine.fallback_model, self.fleet.local_endpoint)
            if provider not in AUTO_PROVIDERS:
                raise ValueError(f"{agent.id}: an auto engine needs claude, codex or antigravity, not {provider!r}")
            runtime = AUTO_RUNTIMES[provider]
            model = engine.model_for(provider) or default_models()[provider]
            return ResolvedEngine(runtime, provider, model)
        if provider not in (None, engine.provider):
            raise ValueError(f"{agent.id} runs {engine.provider}, not {provider}")
        endpoint = self.fleet.endpoint(engine.provider)
        return ResolvedEngine(engine.runtime, engine.provider, engine.model, endpoint)

    def to_json(self):
        document = {"version": self.version, "agents": [a.to_json() for a in self.agents],
                    "fleet": self.fleet.to_json()}
        if self.team is not None:
            document["team"] = self.team.to_json()
        return document


def _object(raw, keys, field, optional=frozenset()):
    if not isinstance(raw, dict):
        raise SettingsError("must be an object", field)
    unknown = sorted(str(key) for key in set(raw) - keys - optional)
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


def _cli_providers(value, field):
    if not isinstance(value, list) or len(value) > MAX_CLI_PROVIDERS:
        raise SettingsError(f"must be a list of at most {MAX_CLI_PROVIDERS} CLI providers", field)
    seen, out = set(), []
    for index, item in enumerate(value):
        where = f"{field}.{index}"
        _object(item, {"id", "label", "command"}, where, {"models_command", "default_model", "auth_dir"})
        pid = item["id"]
        if not isinstance(pid, str) or not ID.fullmatch(pid):
            raise SettingsError("id must be a-z, 0-9 and -, starting with a letter, at most 32", f"{where}.id")
        if pid in BUILTIN_PROVIDERS:
            raise SettingsError(f"{pid!r} is a built-in provider", f"{where}.id")
        if pid in seen:
            raise SettingsError(f"duplicate CLI provider {pid!r}", f"{where}.id")
        seen.add(pid)
        label = _text(item["label"], f"{where}.label", NAME_LIMIT, "label")
        command = _text(item["command"], f"{where}.command", CLI_COMMAND_LIMIT, "command")
        models_cmd = item.get("models_command", "")
        if models_cmd:
            models_cmd = _text(models_cmd, f"{where}.models_command", CLI_COMMAND_LIMIT, "models command")
        elif models_cmd != "":
            raise SettingsError("models command must be a string", f"{where}.models_command")
        default_model = item.get("default_model", "")
        if default_model:
            default_model = _text(default_model, f"{where}.default_model", MODEL_LIMIT, "default model")
        elif default_model != "":
            raise SettingsError("default model must be a string", f"{where}.default_model")
        auth_dir = item.get("auth_dir", "")
        if auth_dir:
            auth_dir = _text(auth_dir, f"{where}.auth_dir", ENDPOINT_LIMIT, "auth directory")
        elif auth_dir != "":
            raise SettingsError("auth directory must be a string", f"{where}.auth_dir")
        out.append(CliProvider(pid, label, command, models_cmd, default_model, auth_dir))
    return tuple(out)


def _engine(raw, field, custom_providers=()):
    if not isinstance(raw, dict):
        raise SettingsError("engine must be an object", field)
    runtime, provider = raw.get("runtime"), raw.get("provider")
    custom_ids = {p.id for p in custom_providers}
    if isinstance(runtime, str) and isinstance(provider, str) and runtime == "cli" and provider in custom_ids:
        kind = "model"
    else:
        kind = ENGINES.get((runtime, provider)) if isinstance(runtime, str) and isinstance(provider, str) else None
    if kind is None:
        raise SettingsError(f"unsupported engine {runtime!r} + {provider!r}", field)
    _object(raw, {"runtime", "provider", kind} | ({"fallback_model"} if kind == "models" and "fallback_model" in raw else set()), field)
    if kind == "model":
        return Engine(runtime, provider, _text(raw["model"], f"{field}.model", MODEL_LIMIT, "model"))
    optional_models = {"antigravity"} | custom_ids
    models = _object(raw["models"], {"claude", "codex"}, f"{field}.models", optional=optional_models)
    fallback = raw.get("fallback_model", "")
    if fallback:
        fallback = _text(fallback, f"{field}.fallback_model", MODEL_LIMIT, "fallback model")
    elif fallback != "":
        raise SettingsError("fallback model must be a string", f"{field}.fallback_model")
    order = [*AUTO_PROVIDERS, *(p.id for p in custom_providers)]
    resolved_models = []
    for name in order:
        if name in models:
            resolved_models.append((name, _text(models[name], f"{field}.models.{name}", MODEL_LIMIT, "model")))
    return Engine(runtime, provider, "", tuple(resolved_models), fallback)


def _labelers(value, field):
    if not isinstance(value, list) or len(value) > MAX_TRUSTED_LABELERS:
        raise SettingsError(f"must be a list of at most {MAX_TRUSTED_LABELERS} Gitea logins", field)
    for index, name in enumerate(value):
        if not isinstance(name, str) or not LOGIN.fullmatch(name):
            raise SettingsError("must be a Gitea login", f"{field}.{index}")
    unique = {}
    for name in value:
        unique.setdefault(name.lower(), name)
    return tuple(unique.values())


def _repo_labelers(value, field):
    if not isinstance(value, dict) or len(value) > MAX_TRUSTED_REPOS:
        raise SettingsError(f"must be an object of at most {MAX_TRUSTED_REPOS} owner/repo keys", field)
    seen, pairs = set(), []
    for repo, names in value.items():
        if not isinstance(repo, str) or not REPO.fullmatch(repo):
            raise SettingsError("must be keyed by owner/repo", f"{field}.{repo}")
        if repo.lower() in seen:
            raise SettingsError(f"{repo} is listed twice", f"{field}.{repo}")
        seen.add(repo.lower())
        pairs.append((repo, _labelers(names, f"{field}.{repo}")))
    return tuple(pairs)


def _org_owners(value, field):
    if not isinstance(value, dict) or len(value) > MAX_ORG_OWNERS:
        raise SettingsError(f"must be an object of at most {MAX_ORG_OWNERS} organisation names", field)
    seen, pairs = set(), []
    for org, login in value.items():
        if not isinstance(org, str) or not LOGIN.fullmatch(org):
            raise SettingsError("must be keyed by an organisation name", f"{field}.{org}")
        if org.lower() in seen:
            raise SettingsError(f"{org} is listed twice", f"{field}.{org}")
        if not isinstance(login, str) or not LOGIN.fullmatch(login):
            raise SettingsError("must be a Gitea login", f"{field}.{org}")
        seen.add(org.lower())
        pairs.append((org, login))
    return tuple(pairs)


def _repo_list(value, field):
    if not isinstance(value, list) or len(value) > MAX_GRANT_SKIP:
        raise SettingsError(f"must be a list of at most {MAX_GRANT_SKIP} owner/repo names", field)
    unique = {}
    for index, repo in enumerate(value):
        if not isinstance(repo, str) or not REPO.fullmatch(repo):
            raise SettingsError("must be owner/repo", f"{field}.{index}")
        unique.setdefault(repo.lower(), repo)
    return tuple(unique.values())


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


def default_max_concurrent(provider):
    return 2 if provider in LOCAL_PROVIDERS else 3


def _legacy_worker_limit(fleet):
    if LEGACY_WORKER_LIMIT in fleet:
        return _int(fleet[LEGACY_WORKER_LIMIT], 1, MAX_CONCURRENT, f"fleet.{LEGACY_WORKER_LIMIT}")
    return None


def _agent(item, field, legacy_limit, custom_providers=()):
    _object(item, AGENT_KEYS, field, AGENT_OPTIONAL_KEYS)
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
    engine = _engine(item["engine"], f"{field}.engine", custom_providers)
    modes = item["modes"]
    if (not isinstance(modes, list) or not modes or any(mode not in MODES for mode in modes)
            or len(set(modes)) != len(modes)):
        raise SettingsError("modes must be a non-empty subset of direct, tickets", f"{field}.modes")
    archived = item["archived"]
    if not isinstance(archived, bool):
        raise SettingsError("archived must be true or false", f"{field}.archived")
    past_gate = item.get("past_usage_gate", False)
    if not isinstance(past_gate, bool):
        raise SettingsError("past_usage_gate must be true or false", f"{field}.past_usage_gate")
    default = legacy_limit if legacy_limit is not None else default_max_concurrent(engine.provider)
    limit = _int(item.get("max_concurrent", default), 1, MAX_CONCURRENT, f"{field}.max_concurrent")
    return Agent(agent_id, name, handle, avatar, engine, tuple(modes), limit, archived, past_gate)


def _team(raw, agents, field="team"):
    """*agents* maps each agent id to its Agent, or is a set of ids (a stored roster, read
    without the agents' engines: only names are checked)."""
    team = _object(raw, TEAM_KEYS, field)

    def known(value, where):
        if not isinstance(value, str) or not ID.fullmatch(value) or value not in agents:
            raise SettingsError("must name an agent", where)
        return value

    reads = known
    builders = team["builders"]
    if (not isinstance(builders, list) or not 1 <= len(builders) <= TEAM_BUILDERS
            or len(set(map(str, builders))) != len(builders)):
        raise SettingsError(f"builders must be 1-{TEAM_BUILDERS} different agents", f"{field}.builders")
    return Team(reads(team["lead"], f"{field}.lead"),
                tuple(known(b, f"{field}.builders.{i}") for i, b in enumerate(builders)),
                reads(team["piece_reviewer"], f"{field}.piece_reviewer"),
                reads(team["final_reviewer"], f"{field}.final_reviewer"),
                _int(team["max_parallel"], 1, TEAM_PARALLEL, f"{field}.max_parallel"))


def validate(raw) -> Settings:
    """The Settings in *raw*, or SettingsError naming the first bad field."""
    _object(raw, TOP_KEYS, "")
    version = _int(raw["version"], 0, 10**9, "version")
    items = raw["agents"]
    if not isinstance(items, list) or not items:
        raise SettingsError("at least one agent is required", "agents")
    fleet_raw = _object(raw["fleet"], FLEET_KEYS, "fleet", FLEET_OPTIONAL_KEYS)
    legacy_limit = _legacy_worker_limit(fleet_raw)
    cli_providers = _cli_providers(fleet_raw.get("cli_providers", []), "fleet.cli_providers")
    agents, ids = [], set()
    for index, item in enumerate(items):
        agent = _agent(item, f"agents.{index}", legacy_limit, cli_providers)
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
    fleet = Fleet(_int(fleet_raw["usage_threshold"], 1, 100, "fleet.usage_threshold"),
                  _endpoint(fleet_raw["local_endpoint"], "fleet.local_endpoint"),
                  _labelers(fleet_raw.get("trusted_labelers", []), "fleet.trusted_labelers"),
                  _repo_labelers(fleet_raw.get("repo_trusted_labelers", {}), "fleet.repo_trusted_labelers"),
                  (_repo_list(fleet_raw["bot_grant_skip"], "fleet.bot_grant_skip")
                   if "bot_grant_skip" in fleet_raw else None),
                  _org_owners(fleet_raw.get("org_owners", {}), "fleet.org_owners"),
                  (_int(fleet_raw["max_running_agents"], 1, MAX_RUNNING_AGENTS, "fleet.max_running_agents")
                   if "max_running_agents" in fleet_raw else None),
                  cli_providers)
    # Archived agents stay valid team names so archiving never makes a save fail; use-time checks are elsewhere.
    team = _team(raw["team"], {agent.id: agent for agent in agents})
    return Settings(version, tuple(agents), fleet, team)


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


def default_path() -> Path:
    return Path(os.environ.get("FLEET_SETTINGS") or Path.home() / ".config/agent-fleet/fleet-settings.json")


def avatars_dir() -> Path:
    return Path(os.environ.get("FLEET_AVATARS_DIR") or Path.home() / "agent-fleet/avatars")


def skills_dir() -> Path:
    """The shared fleet-skills checkout deploy.sh keeps current; workers mount it read-only."""
    return Path(os.environ.get("FLEET_SKILLS_DIR") or Path.home() / "agent-fleet/skills")


def vapula_config_path() -> Path:
    return Path(os.environ.get("VAPULA_CONFIG") or Path.home() / ".config/vapula/config.json")


def ui_dir() -> Path:
    return Path(os.environ.get("VAPULA_UI") or Path.home() / "agent-fleet/vapula-ui")


def last_good_path(path) -> Path:
    path = Path(path)
    return path.with_name(path.name + ".last-good")


def default_models():
    """Today's models: the env values the runtimes read, else their defaults."""
    return {"local": os.environ.get("FLEET_OPENCODE_MODEL") or DEFAULT_LOCAL_MODEL,
            "claude": os.environ.get("FLEET_CLAUDE_MODEL") or DEFAULT_CLAUDE_MODEL,
            "codex": CODEX_MODEL,
            "antigravity": os.environ.get("FLEET_AGY_MODEL") or DEFAULT_ANTIGRAVITY_MODEL}


def ui_engine_options(settings: Settings | None = None):
    """The engine choices, frontier providers, and model defaults enforced by this backend."""
    custom = settings.fleet.cli_providers if settings is not None else ()
    engines = [{"value": f"{runtime}/{provider}", "runtime": runtime,
                "provider": provider, "model_field": kind,
                "label": f"{RUNTIME_LABELS.get(runtime, runtime)} · {provider}"}
               for (runtime, provider), kind in ENGINES.items()]
    models = default_models()
    frontier_providers = [
        {"id": "claude", "label": "Claude", "builtin": True, "required": True},
        {"id": "codex", "label": "Codex", "builtin": True, "required": True},
        {"id": "antigravity", "label": "Antigravity (Gemini)", "builtin": True, "required": False},
    ]
    for provider in custom:
        engines.append({"value": f"cli/{provider.id}", "runtime": "cli",
                        "provider": provider.id, "model_field": "model",
                        "label": f"{provider.label} · {provider.id}"})
        if provider.default_model:
            models[provider.id] = provider.default_model
        frontier_providers.append({"id": provider.id, "label": provider.label,
                                   "builtin": False, "required": False,
                                   "models_command": bool(provider.models_command)})
    return {"engines": engines, "default_models": models, "frontier_providers": frontier_providers}


def default_endpoint():
    """The install configuration's model endpoint (FLEET_OPENCODE_BASE_URL); there is no built-in one."""
    value = os.environ.get("FLEET_OPENCODE_BASE_URL")
    if not value:
        raise SettingsError("FLEET_OPENCODE_BASE_URL is not set; set it in the install configuration "
                            "(controller/install.env.example) and redeploy", "fleet.local_endpoint")
    return value


def avatar_name(agent_id, data, kind):
    """<id>-<12 hex of sha256>.<kind>: a new picture gets a new name, which busts caches."""
    return f"{agent_id}-{hashlib.sha256(data).hexdigest()[:12]}.{kind}"


def _replace_atomically(path, write):
    """Write through *write(handle)* into a temp file beside *path*, fsync, chmod 0644, os.replace."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp, "wb") as handle:
            write(handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return path


def write_avatar(directory, name, data):
    """Store one portrait as *directory*/*name*, mode 0644, atomically."""
    return _replace_atomically(Path(directory) / name, lambda handle: handle.write(data))


def _write_json(path, data):
    _replace_atomically(path, lambda handle: handle.write((json.dumps(data, indent=2) + "\n").encode()))


def _contact_engine(contact, models):
    if contact.get("tier") == "local":
        return {"runtime": "opencode", "provider": "local", "model": models["local"]}
    provider = contact.get("provider")
    if provider == "claude":
        return {"runtime": "claude-code", "provider": "claude", "model": models["claude"]}
    if provider == "codex":
        return {"runtime": "opencode", "provider": "codex", "model": models["codex"]}
    return {"runtime": "auto", "provider": "frontier",
            "models": {"claude": models["claude"], "codex": models["codex"]}}


def _persona(agent_id, fallback_name):
    if agent_id in PERSONAS:
        return PERSONAS[agent_id]
    handle = re.sub(r"[^a-z0-9_]", "_", str(agent_id).lower())[:24] or "agent"
    return str(fallback_name or agent_id).strip()[:NAME_LIMIT], handle, ""


def _portrait(agent_id, portrait, ui, avatars):
    """Copy a bundled portrait from the UI build into the avatars directory; "" when it is missing."""
    source = Path(ui or ui_dir()) / "avatars" / portrait
    try:
        data = source.read_bytes()
    except OSError:
        print(f"fleet settings: no portrait at {source}; {agent_id} shows its initial", file=sys.stderr)
        return ""
    name = avatar_name(agent_id, data, "webp")
    write_avatar(avatars or avatars_dir(), name, data)
    return name


def _provider(agent):
    return agent.get("engine", {}).get("provider", "")


def default_team(agents):
    """The team a fresh install or an upgraded file starts with (spec: The team)."""
    if not agents:
        raise SettingsError("at least one agent is required", "agents")
    usable = [a for a in agents if not a.get("archived") and "direct" in a.get("modes", ())]
    usable = usable or [a for a in agents if not a.get("archived")] or list(agents)
    readers = usable
    first = readers[0]["id"]
    lead = next((a["id"] for a in readers if _provider(a) == "frontier"),
                next((a["id"] for a in readers if _provider(a) in AUTO_PROVIDERS), first))
    local = [a for a in usable if _provider(a) in LOCAL_PROVIDERS]
    builders = [a["id"] for a in local] or [lead]
    models = [a.get("engine", {}).get("model", "") for a in local]
    common = max(models, key=models.count) if models else ""
    alternatives = [a for a in local if a.get("engine", {}).get("model", "") != common]
    if alternatives:
        reviewer = min(alternatives, key=lambda a: models.count(a.get("engine", {}).get("model", "")))["id"]
    else:
        leader = next(a for a in agents if a["id"] == lead)
        reviewer = lead if local and leader.get("engine", {}).get("model", "") != common else builders[0]
    return {"lead": lead, "builders": builders[:TEAM_BUILDERS], "piece_reviewer": reviewer,
            "final_reviewer": lead, "max_parallel": 3}


def scrub_team(team, agent_id, agents):
    """*team* with *agent_id* (being deleted) replaced by the defaults for *agents*."""
    if not agents:
        return dict(team)  # nothing to fall back to; saving refuses a fleet with no agents
    fallback = default_team(agents)
    scrubbed = dict(team)
    scrubbed["builders"] = [b for b in team["builders"] if b != agent_id] or fallback["builders"]
    for role in TEAM_ROLES:
        if scrubbed[role] == agent_id:
            scrubbed[role] = fallback[role]
    return scrubbed


def migrate(vapula_config=None, *, ui=None, avatars=None, copy_avatars=True) -> dict:
    """Today's fleet as a settings document (version 1).

    config.json contacts (or today's four when it has none) with the
    hard-coded personas, the env/default models, per-agent limits and the
    usage threshold. Every ticket tier keeps an agent, because the scanner
    works local and frontier tickets today whatever the contacts say.
    *copy_avatars* copies the bundled portraits from the UI build into the
    avatars directory; without it every agent shows its initial.
    """
    try:
        raw = json.loads(Path(vapula_config or vapula_config_path()).read_text())
    except (OSError, ValueError):
        raw = {}
    raw = raw if isinstance(raw, dict) else {}
    contacts = ([c for c in raw.get("contacts") or [] if isinstance(c, dict)]
                or [dict(c) for c in DEFAULT_CONTACTS])
    workers = raw.get(LEGACY_WORKER_LIMIT)
    if isinstance(workers, int) and not isinstance(workers, bool):
        workers = min(max(workers, 1), MAX_CONCURRENT)
    else:
        workers = None
    models = default_models()
    agents = []
    for contact in contacts:
        agent_id = contact.get("id")
        name, handle, portrait = _persona(agent_id, contact.get("name"))
        agents.append({"id": agent_id, "name": name, "handle": handle,
                       "avatar": _portrait(agent_id, portrait, ui, avatars) if copy_avatars and portrait else "",
                       "engine": _contact_engine(contact, models),
                       "modes": list(contact.get("modes") or ["direct"]), "archived": False})
    for provider in ("local", "frontier"):
        if any(a["engine"]["provider"] == provider and "tickets" in a["modes"] for a in agents):
            continue
        same = next((a for a in agents if a["id"] == provider), None)
        if same is not None:
            if same["engine"]["provider"] == provider:
                same["modes"].append("tickets")
            continue
        contact = next(c for c in DEFAULT_CONTACTS if c["id"] == provider)
        name, handle, portrait = PERSONAS[provider]
        agents.append({"id": provider, "name": name, "handle": handle,
                       "avatar": _portrait(provider, portrait, ui, avatars) if copy_avatars else "",
                       "engine": _contact_engine(contact, models), "modes": ["tickets"], "archived": False})
    for agent in agents:
        agent["max_concurrent"] = workers if workers is not None else default_max_concurrent(_provider(agent))
    document = {"version": 1, "agents": agents,
                "fleet": {"usage_threshold": min(max(int(round(usage.THRESHOLD)), 1), 100),
                          "local_endpoint": default_endpoint()}}
    document["team"] = default_team(agents)
    return document


def _retired_agent(agent):
    return (isinstance(agent, dict) and isinstance(agent.get("engine"), dict)
            and agent["engine"].get("provider") == RETIRED_PROVIDER)


def _old_model_agent(agent):
    return (isinstance(agent, dict) and isinstance(agent.get("engine"), dict)
            and agent["engine"].get("provider") == "local" and agent["engine"].get("model") == OLD_LOCAL_MODEL)


def needs_upgrade(raw):
    """True for a settings document upgrade() changes.

    That is one from before the team, one that still names the retired
    local-small tier (fleet.local_small_endpoint or an agent on it), or one
    with a local agent still on the removed Nemotron model, or one with the
    legacy fleet worker limit.
    """
    if not (isinstance(raw, dict) and isinstance(raw.get("fleet"), dict)):
        return False
    agents = raw.get("agents")
    return ("team" not in raw or RETIRED_FLEET_KEY in raw["fleet"] or LEGACY_WORKER_LIMIT in raw["fleet"]
            or isinstance(agents, list) and any(_retired_agent(a) or _old_model_agent(a) for a in agents))


def upgrade(raw) -> dict:
    """A needs_upgrade() document brought up to date; *raw* itself is left as it was.

    A document from before the second local engine (no small endpoint and no
    team) had one endpoint, Headroom to Nemotron, which is gone: the local
    endpoint becomes the default. A local agent still on Nemotron, in any
    document, moves to the default local model, since Nemotron is no longer
    served. Any other model is the owner's choice and stays.

    The retired local-small tier is dropped with a warning: its endpoint and
    every agent on it (Pip), who also leaves the team. A document without a
    team gets the default one. The version is unchanged: load() writes the
    result as the next version. The legacy fleet worker limit fills missing
    per-agent limits and is removed.
    """
    data = copy.deepcopy(raw)
    fleet = data["fleet"]
    agents = data.get("agents")
    if RETIRED_FLEET_KEY not in fleet and "team" not in data:
        fleet["local_endpoint"] = default_endpoint()
    if isinstance(agents, list):
        for agent in agents:
            if _old_model_agent(agent):
                agent["engine"]["model"] = default_models()["local"]
    if RETIRED_FLEET_KEY in fleet:
        del fleet[RETIRED_FLEET_KEY]
        print(f"fleet settings: dropped fleet.{RETIRED_FLEET_KEY}; the local-small tier is retired",
              file=sys.stderr)
    if isinstance(agents, list):
        retired = [a for a in agents if _retired_agent(a)]
        agents[:] = [a for a in agents if not _retired_agent(a)]
        for agent in retired:
            print(f"fleet settings: removed agent {agent.get('id')!r} ({agent.get('name')}); the "
                  "local-small tier is retired and its tickets run on local", file=sys.stderr)
            if isinstance(data.get("team"), dict) and agents and all(isinstance(a, dict) for a in agents):
                try:
                    data["team"] = scrub_team(data["team"], agent.get("id"), agents)
                except (KeyError, TypeError, SettingsError):
                    pass  # a malformed team fails validation, naming its own field
    if LEGACY_WORKER_LIMIT in fleet:
        raw_limit = fleet.pop(LEGACY_WORKER_LIMIT)
        if isinstance(agents, list) and any(isinstance(a, dict) and "max_concurrent" not in a for a in agents):
            if isinstance(raw_limit, int) and not isinstance(raw_limit, bool):
                clamped = max(1, min(MAX_CONCURRENT, raw_limit))
                for agent in agents:
                    if isinstance(agent, dict):
                        agent.setdefault("max_concurrent", clamped)
    if "team" not in data and isinstance(agents, list) and all(isinstance(a, dict) for a in agents) and agents:
        data["team"] = default_team(agents)
    return data


def _raw(path):
    try:
        return json.loads(Path(path).read_text())
    except ValueError as exc:
        raise SettingsError(f"not valid JSON ({exc})") from None


def _read(path):
    """The settings in the file at *path*; one needs_upgrade() is upgraded in memory."""
    raw = _raw(path)
    return validate(upgrade(raw) if needs_upgrade(raw) else raw)


def load(path=None, *, create=True, vapula_config=None) -> Settings:
    """Read and validate the settings file.

    A missing file is restored from its last-good copy; with none, migrated
    from today's configuration. With *create* the result is written (a
    migration with its last-good copy, and the portraits copied); without it
    (the scanner, which never writes) it stays in memory.

    An old file, or one naming the retired local-small tier, is upgraded (upgrade()). With
    *create* the upgrade is saved as the next version, with its last-good
    copy, so it runs once; without it the upgrade stays in memory.
    """
    path = Path(path or default_path())
    if not path.exists():
        # Migrating would overwrite the last-good copy and reset the version.
        try:
            good = _read(last_good_path(path))
        except (OSError, SettingsError):
            good = None
        if good is not None:
            if not create:
                return good
            with _save_lock:
                if not path.exists():  # a save may have landed since the check above
                    _write_json(path, _raw(last_good_path(path)))  # an old copy is upgraded below
                    print(f"fleet settings: restored {path} from its last-good copy", file=sys.stderr)
        else:
            settings = validate(migrate(vapula_config, copy_avatars=create))
            if create:
                _write_json(path, settings.to_json())
                _write_json(last_good_path(path), settings.to_json())
                print(f"fleet settings: created {path} from today's configuration", file=sys.stderr)
            return settings
    raw = _raw(path)
    if not needs_upgrade(raw):
        return validate(raw)
    settings = validate(upgrade(raw))
    if not create:
        return settings
    try:
        settings = save(settings, settings.version, path)
    except SettingsConflict:
        return _read(path)  # another save won the race; serve what it wrote
    print(f"fleet settings: upgraded {path} (version {settings.version})", file=sys.stderr)
    return settings


_save_lock = threading.Lock()
_cache = {}  # path -> ((mtime_ns, size, ctime_ns) or None, Settings)
_errors = {}  # path -> the last load error, until a load succeeds


def _stamp(path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns  # ctime: chmod and chown change neither of the others


def _quiet_stamp(path):
    try:
        return _stamp(path)
    except OSError:
        return None


def current(path=None, *, create=True, vapula_config=None) -> Settings:
    """load(), re-read only when the file's mtime or size changes.

    A failed re-read (or stat) is logged once and the last good value keeps
    serving: the one this process cached, else the last-good copy beside the
    file. With neither, SettingsError. The failing stamp is cached with it,
    so a broken file is parsed again only when it changes.
    """
    path = Path(path or default_path())
    stat_error = None
    try:
        stamp = _stamp(path)
    except OSError as exc:
        stamp, stat_error = None, exc
    cached = _cache.get(path)
    if cached and stamp is not None and cached[0] == stamp:
        return cached[1]
    try:
        if stat_error:
            raise stat_error
        settings = load(path, create=create, vapula_config=vapula_config)
    except (OSError, SettingsError) as exc:
        message = f"{path}: {exc}"
        if _errors.get(path) != message:
            print(f"fleet settings: {message}; keeping the last good settings", file=sys.stderr)
        _errors[path] = message
        if cached:
            good = cached[1]
        else:
            try:
                good = _read(last_good_path(path))
            except (OSError, SettingsError):
                raise SettingsError(message) from None
        _cache[path] = (stamp, good)
        return good
    _errors.pop(path, None)
    _cache[path] = (_quiet_stamp(path), settings)
    return settings


def last_error(path=None) -> str:
    """Why the file at *path* is not being served as written; "" when it is."""
    return _errors.get(Path(path or default_path()), "")


def _disk_version(path):
    """The version the file says it is: 0 when missing.

    An unreadable file (not JSON, or invalid) has no trustworthy version, so
    it counts as the version being served (this process's, else the last-good
    copy's). Otherwise a hand edit that raised the version and broke the file
    would conflict with every save of what current() serves.
    """
    try:
        return _read(path).version
    except FileNotFoundError:
        return 0
    except (OSError, SettingsError):
        pass
    # The last-good copy is checked against the cache: another process may
    # have saved since this one cached, and only the last-good copy records
    # that. The cache still counts when it is ahead (a hand edit it served).
    try:
        good = _read(last_good_path(path)).version
    except (OSError, SettingsError):
        good = 0
    cached = _cache.get(path)
    return max(good, cached[1].version) if cached else good


def save(new, expected_version, path=None) -> Settings:
    """Validate *new*, check the file is still *expected_version*, write it as expected_version + 1.

    Vapula is the only writer; the lock and the version check together
    keep two saves from silently overwriting each other.
    """
    path = Path(path or default_path())
    data = new.to_json() if isinstance(new, Settings) else dict(new)
    data["version"] = expected_version + 1
    settings = validate(data)
    with _save_lock:
        found = _disk_version(path)
        if found != expected_version:
            raise SettingsConflict(found)
        _write_json(path, settings.to_json())
        _write_json(last_good_path(path), settings.to_json())
        _cache[path] = (_quiet_stamp(path), settings)
        _errors.pop(path, None)
    return settings


def agent(agent_id, path=None):
    return current(path).agent(agent_id)


def ticket_agent(provider, path=None):
    return current(path).ticket_agent(provider)


def engine_for(agent, provider=None, path=None):
    return current(path).engine_for(agent, provider)
