"""Vapula configuration: who the contacts are, where new repositories go, the owner's login hash, and the job API's clients. Hand-edited (clients via vapula.apitoken); any invalid field refuses startup."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from urllib.parse import urlsplit

TIERS = {"local", "frontier"}
PROVIDERS = {"claude", "codex"}
MODES = {"tickets", "direct"}
REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
ORG = re.compile(r"^[A-Za-z0-9_.-]+$")
SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}
CLIENT_NAME = re.compile(r"^[a-z0-9-]{1,40}$")
SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
SECRET = re.compile(r"^[!-~]{32,256}$")
HOST = re.compile(r"^[a-z0-9.-]+(:[0-9]{1,5})?$")
TOKEN_PREFIX = "vap_"
# Defaults for the team-job caps; config.json's "team" object overrides them one by one.
# worker_budget None leaves a frontier worker the fleet's own broker budget (fleet.project).
# builder_timeout_seconds None puts no wall-clock limit on a builder: a long piece may take
# hours, and a stuck one is caught by the runtime's inactivity checks instead.
TEAM_LIMITS = {"pieces": 12, "lead_runs": 25, "invalid_batches": 2, "review_rounds": 2,
               "final_rounds": 2, "worker_budget": None, "final_review_budget": 800_000,
               "lead_timeout_seconds": 1800, "builder_timeout_seconds": None,
               "piece_review_timeout_seconds": 900, "piece_review_idle_timeout_seconds": 300,
               "final_review_timeout_seconds": 900,
               # Messages between a team job's agents (Store.add_agent_message): the longest text, a
               # worker attempt's total and spacing, the job's total, the exchanges between two addresses
               # without a piece changing state, urgent lead wakes between merges, and how long the same
               # text to the same address counts as a repeat. lead_tool_messages caps the sends one lead
               # run makes with the team send_to_agent tool while it runs (its batch's message actions are
               # not counted); team_tool_refusals is how many refused team tool calls end a run.
               "message_chars": 4000, "messages_per_attempt": 12, "message_interval_seconds": 10,
               "messages_per_job": 300, "pair_exchanges": 6, "agent_wakes": 4, "repeat_window_seconds": 600,
               "lead_tool_messages": 8, "team_tool_refusals": 20}
# message_chars' ceiling, whatever config.json says: one message stays under one inbox read's
# 16 KB (store.INBOX_BYTES), which the store also enforces in bytes.
MAX_MESSAGE_CHARS = 16000
TEAM_ALIASES = {"budget": "worker_budget"}  # the old name of a key, still accepted
MAX_OPEN_JOBS = 10  # a client's default cap on jobs that are not done
COORD_SCOPES = {"register", "discover", "message", "message:any-repo", "beads:claim", "delegate:offer",
                "delegate:accept", "spawn:request"}
# message:any-repo marks a principal as one of the owner's own runtimes: its sessions may mail, and be
# mailed by, any other such session by session id whatever repository either is in (or with none).


# A job's "allowed past the usage gate" override (threads.past_gate): inherit the agent's
# setting, or on / off whatever the agent says (vapula.agents.job_contact).
PAST_GATE = ("inherit", "on", "off")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Contact:
    id: str
    name: str
    tier: str
    provider: str | None
    modes: tuple[str, ...]
    # From the fleet settings (vapula.agents.contact); empty for a config.json contact.
    handle: str = ""
    avatar: str = ""
    engine: str = ""  # a short label, e.g. "OpenCode · local · qwen3-coder:30b"
    archived: bool = False
    local_fallback: bool = False  # Auto agents only; used after both frontier usage windows exceed the gate
    fallback_model: str = ""  # Shown before a team starts so the owner can see model overlap.
    engine_model: str = ""  # The configured model id for a pinned or local agent.
    # Allowed past the usage gate: admitted until a window reaches the vendor limit (100%), not the
    # fleet threshold. The agent's setting, or a job's override (vapula.agents.job_contact).
    past_gate: bool = False


@dataclass(frozen=True)
class ApiClient:
    """A service that submits jobs. Only the token's SHA-256 is kept; the token
    is 256 random bits, so a fast hash is enough and no salt is needed."""
    name: str
    token_sha256: str
    contacts: tuple[str, ...]
    repos: tuple[str, ...]  # owner/name globs
    may_create_repo: bool = False
    callback_hosts: tuple[str, ...] = ()  # host or host:port; empty: no callbacks
    # Signs callbacks, so it is kept as is (config.json is 0600); never in a repr.
    callback_secret: str = field(default="", repr=False)
    # Jobs not yet done (queued through awaiting-ci) the client may have at once;
    # bounds what a leaked or looping token can queue.
    max_open_jobs: int = MAX_OPEN_JOBS
    # Team jobs may ask Vapula to merge their review pull request once the final review
    # approves and CI passes (merge_review); off unless the owner grants it.
    may_merge_review: bool = False
    # Direct jobs may set past_usage_gate "on" (run past the fleet usage gate); off unless the
    # owner grants it. "off" and "inherit" need no grant: they never spend more usage.
    may_pass_usage_gate: bool = False
    # May report closed fleet pull requests for the track record (vap-ec0r.6), for any repository:
    # the scanner's client. Off unless the owner grants it; reading the summary needs no grant.
    may_report_outcomes: bool = False
    # May submit goal jobs (vap-ec0r.9): a loop of iterations that can spend budget overnight.
    # Off unless the owner grants it; the owner's own UI needs no grant.
    may_submit_goal_jobs: bool = False
    # May start projects from a repository's epics and read their progress through the job MCP
    # (vap-uxa7): it writes agent: labels on the shared beads server. Off unless the owner grants it.
    may_hand_off_projects: bool = False

    def may_use_repo(self, repo):
        return any(fnmatchcase(repo, pattern) for pattern in self.repos)

    def may_call_back(self, url):
        """True for an http(s) URL with a host, no credentials, inside callback_hosts."""
        if not url.isprintable() or any(ch.isspace() for ch in url):
            return False  # http.client would refuse it at every delivery
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            return False
        if parts.scheme not in ("http", "https") or not parts.hostname or "@" in parts.netloc:
            return False
        if not self.callback_hosts:
            return False  # an allowlist is the SSRF control, so none means no callbacks
        host = parts.hostname.lower()
        return host in self.callback_hosts or (port is not None and f"{host}:{port}" in self.callback_hosts)


@dataclass(frozen=True)
class CoordinationPrincipal:
    id: str
    token_sha256: str
    repos: tuple[str, ...]
    scopes: tuple[str, ...]
    contacts: tuple[str, ...] = ()
    beads_actor: str = ""

    def may_use_repo(self, repo):
        return any(fnmatchcase(repo, pattern) for pattern in self.repos)

    def allows(self, scope):
        return scope in self.scopes


@dataclass(frozen=True)
class CoordinationConfig:
    enabled: bool = False
    heartbeat_seconds: int = 10
    lease_seconds: int = 30
    principals: tuple[CoordinationPrincipal, ...] = ()

    def principal(self, principal_id):
        return next((p for p in self.principals if p.id == principal_id), None)

    def bearer(self, token):
        if not self.enabled or not isinstance(token, str) or not token:
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        found = None
        for principal in self.principals:
            if hmac.compare_digest(digest, principal.token_sha256):
                found = principal
        return found


@dataclass(frozen=True)
class Config:
    contacts: tuple[Contact, ...]
    repos: tuple[str, ...]
    password_scrypt: str
    max_direct_workers: int
    new_repo_org: str = "fleet"
    api_clients: tuple[ApiClient, ...] = ()
    public_url: str = ""  # Vapula's own address, for links handed to API clients
    team_limits: tuple = ()
    # Browser origins besides public_url's that /mcp accepts (vapula.mcp); requests without one always pass.
    mcp_origins: tuple[str, ...] = ()
    coordination: CoordinationConfig = field(default_factory=CoordinationConfig)

    def limit(self, name):
        return dict(self.team_limits).get(name, TEAM_LIMITS[name])

    @property
    def all_contacts(self):
        return self.contacts

    def contact(self, contact_id):
        return next((c for c in self.contacts if c.id == contact_id), None)

    # A plain Config has no fleet settings: launches use the runtime defaults
    # and the gate uses usage.THRESHOLD. vapula.agents.LiveConfig overrides them.
    def engine_for(self, contact_id, provider):
        return None

    def planner_engine(self, provider, contact_id=None):
        return None

    def usage_threshold(self):
        return None

    def api_client(self, token):
        """The client holding bearer *token*, or None. Every client is compared,
        in constant time, so the answer's timing says nothing about which matched."""
        if not isinstance(token, str) or not token:
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        found = None
        for client in self.api_clients:
            if hmac.compare_digest(digest, client.token_sha256):
                found = client
        return found


def default_path() -> Path:
    return Path(os.environ.get("VAPULA_CONFIG")
                or Path.home() / ".config/vapula/config.json")


def _contact(raw) -> Contact:
    if not isinstance(raw, dict):
        raise ConfigError("contact must be an object")
    cid, name, tier = raw.get("id"), raw.get("name"), raw.get("tier")
    provider, modes = raw.get("provider"), raw.get("modes")
    if not (isinstance(cid, str) and re.fullmatch(r"[a-z0-9-]+", cid)):
        raise ConfigError(f"bad contact id: {cid!r}")
    if not (isinstance(name, str) and name.strip()):
        raise ConfigError(f"contact {cid}: name required")
    if tier not in TIERS:
        raise ConfigError(f"contact {cid}: unknown tier {tier!r}")
    if provider is not None and (provider not in PROVIDERS or tier != "frontier"):
        raise ConfigError(f"contact {cid}: provider {provider!r} needs tier frontier")
    if (not isinstance(modes, list) or not modes or any(m not in MODES for m in modes)
            or len(set(modes)) != len(modes)):
        raise ConfigError(f"contact {cid}: modes must be a non-empty subset of {sorted(MODES)}")
    return Contact(cid, name.strip(), tier, provider, tuple(modes))


def _api_client(raw, contact_ids) -> ApiClient:
    if not isinstance(raw, dict):
        raise ConfigError("api client must be an object")
    name = raw.get("name")
    if not (isinstance(name, str) and CLIENT_NAME.match(name)):
        raise ConfigError(f"bad api client name: {name!r}")
    digest = raw.get("token_sha256")
    if not (isinstance(digest, str) and SHA256_HEX.match(digest)):
        raise ConfigError(f"api client {name}: token_sha256 missing; run: python3 -m vapula.apitoken {name}")
    contacts, repos = raw.get("contacts", []), raw.get("repos", [])
    if not isinstance(contacts, list) or any(c not in contact_ids for c in contacts):
        raise ConfigError(f"api client {name}: contacts must be a list of contact ids")
    if not isinstance(repos, list) or any(not isinstance(r, str) or not r or "/" not in r for r in repos):
        raise ConfigError(f"api client {name}: repos must be a list of owner/name globs")
    may_create = raw.get("may_create_repo", False)
    if not isinstance(may_create, bool):
        raise ConfigError(f"api client {name}: may_create_repo must be true or false")
    may_merge = raw.get("may_merge_review", False)
    if not isinstance(may_merge, bool):
        raise ConfigError(f"api client {name}: may_merge_review must be true or false")
    may_pass_gate = raw.get("may_pass_usage_gate", False)
    if not isinstance(may_pass_gate, bool):
        raise ConfigError(f"api client {name}: may_pass_usage_gate must be true or false")
    may_report = raw.get("may_report_outcomes", False)
    if not isinstance(may_report, bool):
        raise ConfigError(f"api client {name}: may_report_outcomes must be true or false")
    may_goal = raw.get("may_submit_goal_jobs", False)
    if not isinstance(may_goal, bool):
        raise ConfigError(f"api client {name}: may_submit_goal_jobs must be true or false")
    may_hand_off = raw.get("may_hand_off_projects", False)
    if not isinstance(may_hand_off, bool):
        raise ConfigError(f"api client {name}: may_hand_off_projects must be true or false")
    hosts = raw.get("callback_hosts", [])
    if not isinstance(hosts, list) or any(not isinstance(h, str) or not HOST.match(h) for h in hosts):
        raise ConfigError(f"api client {name}: callback_hosts must be a list of lowercase host or host:port")
    secret = raw.get("callback_secret", "")
    if not isinstance(secret, str) or secret and not SECRET.match(secret):
        raise ConfigError(f"api client {name}: callback_secret must be 32-256 printable characters")
    cap = raw.get("max_open_jobs", MAX_OPEN_JOBS)
    if not isinstance(cap, int) or isinstance(cap, bool) or cap < 1:
        raise ConfigError(f"api client {name}: max_open_jobs must be a positive integer")
    return ApiClient(name, digest, tuple(contacts), tuple(repos), may_create, tuple(hosts), secret, cap, may_merge,
                     may_pass_gate, may_report, may_goal, may_hand_off)


def _coordination(raw) -> CoordinationConfig:
    if not isinstance(raw, dict) or set(raw) - {"enabled", "heartbeat_seconds", "lease_seconds", "principals"}:
        raise ConfigError("coordination must contain only enabled, heartbeat_seconds, lease_seconds and principals")
    enabled = raw.get("enabled", False)
    heartbeat = raw.get("heartbeat_seconds", 10)
    lease = raw.get("lease_seconds", 30)
    if not isinstance(enabled, bool):
        raise ConfigError("coordination.enabled must be true or false")
    if any(not isinstance(v, int) or isinstance(v, bool) or v < 1 or v > 3600 for v in (heartbeat, lease)) or lease <= heartbeat:
        raise ConfigError("coordination heartbeat and lease must be positive seconds, with lease longer than heartbeat")
    raw_principals = raw.get("principals", [])
    if not isinstance(raw_principals, list):
        raise ConfigError("coordination.principals must be a list")
    principals = []
    for entry in raw_principals:
        if not isinstance(entry, dict) or set(entry) - {"id", "token_sha256", "repos", "scopes", "contacts",
                                                      "beads_actor"}:
            raise ConfigError("coordination principal must have id, token_sha256, repos and scopes")
        pid, digest = entry.get("id"), entry.get("token_sha256")
        repos, scopes = entry.get("repos"), entry.get("scopes")
        if not isinstance(pid, str) or not CLIENT_NAME.fullmatch(pid):
            raise ConfigError("coordination principal id must be 1-40 lowercase letters, numbers or hyphens")
        if not isinstance(digest, str) or not SHA256_HEX.fullmatch(digest):
            raise ConfigError(f"coordination principal {pid}: token_sha256 required")
        if not isinstance(repos, list) or not repos or any(
                not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_*?.-]+", repo)
                for repo in repos):
            raise ConfigError(f"coordination principal {pid}: repos must be owner/name globs")
        if not isinstance(scopes, list) or not scopes or any(not isinstance(s, str) or s not in COORD_SCOPES for s in scopes):
            raise ConfigError(f"coordination principal {pid}: invalid scopes")
        if len(set(scopes)) != len(scopes):
            raise ConfigError(f"coordination principal {pid}: duplicate scope")
        if "message:any-repo" in scopes and "message" not in scopes:
            raise ConfigError(f"coordination principal {pid}: message:any-repo needs the message scope")
        contacts = entry.get("contacts", [])
        if (not isinstance(contacts, list) or any(not isinstance(c, str) or not CLIENT_NAME.fullmatch(c)
                                                  for c in contacts) or len(set(contacts)) != len(contacts)
                or ("spawn:request" in scopes and not contacts)):
            raise ConfigError(f"coordination principal {pid}: spawn:request needs explicit contacts")
        beads_actor = entry.get("beads_actor", "")
        if (not isinstance(beads_actor, str) or beads_actor in {"fleet", "vapula"}
                or (beads_actor and not CLIENT_NAME.fullmatch(beads_actor))
                or (("delegate:offer" in scopes or "beads:claim" in scopes) and not beads_actor)):
            raise ConfigError(f"coordination principal {pid}: Beads work needs a trusted beads_actor")
        principals.append(CoordinationPrincipal(pid, digest, tuple(repos), tuple(scopes), tuple(contacts),
                                                beads_actor))
    if len({p.id for p in principals}) != len(principals) or len({p.token_sha256 for p in principals}) != len(principals):
        raise ConfigError("duplicate coordination principal or token")
    actors = [p.beads_actor for p in principals if p.beads_actor]
    if len(actors) != len(set(actors)):
        raise ConfigError("duplicate coordination beads_actor")
    return CoordinationConfig(enabled, heartbeat, lease, tuple(principals))


def load(path: Path | None = None, *, agent_ids=None) -> Config:
    """config.json. With *agent_ids* (the fleet settings' agents) its contacts and
    max_direct_workers are superseded and skipped; API client contacts must be agents."""
    path = path or default_path()
    try:
        raw = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("config must be an object")
    if agent_ids is None:
        contacts = tuple(_contact(c) for c in raw.get("contacts") or [])
        if not contacts:
            raise ConfigError("at least one contact is required")
        ids = [c.id for c in contacts]
        if len(set(ids)) != len(ids):
            raise ConfigError("duplicate contact id")
    else:
        contacts, ids = (), sorted(agent_ids)
    repos = raw.get("repos", [])
    if not isinstance(repos, list) or any(not isinstance(r, str) or not REPO.match(r) for r in repos):
        raise ConfigError("repos must be a list of owner/name")
    org = raw.get("new_repo_org", "fleet")
    if not isinstance(org, str) or not ORG.match(org):
        raise ConfigError("new_repo_org must be a Gitea org name")
    workers = raw.get("max_direct_workers", 2) if agent_ids is None else 2
    if not isinstance(workers, int) or isinstance(workers, bool) or workers < 1:
        raise ConfigError("max_direct_workers must be a positive integer")
    stored = raw.get("password_scrypt")
    if not (isinstance(stored, str) and ":" in stored):
        raise ConfigError("password_scrypt missing; run: python3 -m vapula.passwd")
    clients = raw.get("api_clients", [])
    if not isinstance(clients, list):
        raise ConfigError("api_clients must be a list")
    clients = tuple(_api_client(c, set(ids)) for c in clients)
    if len({c.name for c in clients}) != len(clients):
        raise ConfigError("duplicate api client name")
    if len({c.token_sha256 for c in clients}) != len(clients):
        raise ConfigError("two api clients share a token")
    public_url = raw.get("public_url", "")
    if not isinstance(public_url, str) or public_url and urlsplit(public_url).scheme not in ("http", "https"):
        raise ConfigError("public_url must be an http(s) URL")
    team = raw.get("team", {})
    if not isinstance(team, dict) or set(team) - set(TEAM_LIMITS) - set(TEAM_ALIASES) or any(
            not isinstance(v, int) or isinstance(v, bool) or v < 1 for v in team.values()):
        raise ConfigError(f"team must be an object of positive integers: {', '.join(TEAM_LIMITS)}")
    for old_name, name in TEAM_ALIASES.items():
        if old_name in team and name in team:
            raise ConfigError(f"team sets both {old_name} and {name}; keep only {name}")
    team = {TEAM_ALIASES.get(k, k): v for k, v in team.items()}
    if "message_chars" in team:
        team["message_chars"] = min(team["message_chars"], MAX_MESSAGE_CHARS)
    origins = raw.get("mcp_origins", [])
    if not isinstance(origins, list) or any(not isinstance(o, str) or origin(o) != o.lower().rstrip("/")
                                            for o in origins):
        raise ConfigError("mcp_origins must be a list of http(s) origins, e.g. http://localhost:6274")
    coordination = _coordination(raw.get("coordination", {}))
    if {p.token_sha256 for p in coordination.principals} & {c.token_sha256 for c in clients}:
        raise ConfigError("a coordination principal and API client share a token")
    return Config(contacts, tuple(repos), stored, workers, org, clients, public_url.rstrip("/"),
                  tuple(team.items()), tuple(origin(o) for o in origins), coordination)


def origin(url):
    """The lowercased scheme://host[:port] of an http(s) *url*, or "" when it has none."""
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - raises on a bad port
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname or "@" in parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}".lower()


def new_token() -> tuple[str, str]:
    """A fresh bearer token and the SHA-256 hex that is all the config keeps of it."""
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    return token, hashlib.sha256(token.encode()).hexdigest()


def new_callback_secret() -> str:
    return secrets.token_hex(32)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, **SCRYPT)
    return f"{salt.hex()}:{digest.hex()}"


def check_password(stored: str, password: str) -> bool:
    try:
        salt_hex, digest_hex = stored.split(":", 1)
        expected = bytes.fromhex(digest_hex)
        digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex), **SCRYPT)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest, expected)
