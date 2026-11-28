"""Vapula HTTP: login, JSON API, server-sent events, the UI, and the job API.

`App.handle` is a pure function of the request so it is tested without
sockets; `serve` adapts it to http.server and adds the streaming route.

Browser routes take only the session cookie. /api/v1/ (the job API) and
/mcp (the same API as an MCP server, vapula.mcp) take only a client's
bearer token, and no bearer token reaches any other route. A bearer token is
never sent by a browser on its own, so CSRF does not apply.
"""

from __future__ import annotations

import json
import math
import hashlib
import hmac
import mimetypes
import re
import secrets
import subprocess
import sys
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from broker.proxy import MODEL_PREFIXES
from fleet import settings as fleet_settings
from fleet import maintenance_view, project, server_beads, sibling_order, usage, view_registry
from vapula import agents, approvals, avatars, capacity, compute, config, goals, job_api, jobs, maintenance_repos, mcp, models, operator_config, operator_install, operator_tokens, orchestrator_reports, projects, screenshots, spec_uploads, team, team_messages, tickets
from vapula.gitea import GiteaError
from vapula.http_errors import BadInput, STORAGE_FULL_MESSAGE, STORAGE_FULL_RETRY_AFTER, is_storage_full
from vapula.store import TEAM_FINISHED, JobLimit, ProjectEpicTaken, Store

PUBLIC_THREAD = ("id", "kind", "contact", "repo", "title", "issue", "instruction", "state", "reason",
                 "pr_number", "pr_url", "followups", "repo_created", "planner", "bead_seq", "api_client",
                 "created_at", "updated_at", "epic_mode", "standing_team_id", "resume_at", "released_branch",
                 "ticket_bead", "ticket_attempt", "ticket_outcome", "ticket_tokens")
COOKIE = "fm_session"
DRAIN_TIMEOUT = 2  # seconds a refused request may take to hand over its unread body
MAX_BODY = 65536
KEEPALIVE_SECONDS = 5
WORKER_TIMEOUT = 30  # seconds an idle worker connection is kept
WORKER_CONNECTIONS = 32  # worker connections served at once; more are answered 503
WORKER_LINGER = 2  # seconds a closing worker connection's unread input is drained
WORKER_REFUSALS = 16  # 503 refusals draining at once; more are closed outright
SERVE_BACKLOG = 64  # pending connections serve() queues; Python's default 5 makes bursts wait ~1 s on SYN retransmit
COORD_READY_DEFAULT = 5  # ready Beads per repository on the Connected agents page; ?repo=&all=1 lists the rest
COORD_READY_MAX = 100
# Mail to a session that has gone offline is held for its agent's next session in the same repository
# when it went offline at most this long ago (vap-z4yi); the mail itself keeps for 30 days.
COORD_OFFLINE_SECONDS = 7 * 86400
LIVE_STATES = job_api.LIVE_STATES
# States in which some worker is busy on the thread, team states included.
ACTIVE_STATES = LIVE_STATES | {"leading", "final-review"}
TICKET_REF = re.compile(r"\b([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)\b")
CONFLICT = "settings changed elsewhere; reload and reapply"
PIECE_KEYS = ("id", "repo", "title", "description", "acceptance", "builder", "depends_on", "state", "note",
              "branch", "pr_number", "pr_url", "review_rounds", "rebases", "state_changed_at", "epic_id")
REVIEW_KEYS = ("piece_id", "kind", "round", "agent", "model", "verdict", "notes", "risk", "risk_reasons")
TEAM_INSTRUCTION_LIMIT = 20_000
TEAM_REPOS = 5
# What GET /api/settings tells the UI, so its forms never keep their own copies of these.
LIMITS = {"team": {"repos": TEAM_REPOS, "builders": fleet_settings.TEAM_BUILDERS,
                   "max_parallel": fleet_settings.TEAM_PARALLEL, "instruction_length": TEAM_INSTRUCTION_LIMIT}}


class RequestError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status, self.message = status, message


def body_length(headers, limit=MAX_BODY):
    """Validated Content-Length (0 when absent); raises RequestError(400/413)."""
    raw = headers.get("Content-Length")
    if raw is None or str(raw).strip() == "":
        return 0
    try:
        length = int(str(raw).strip())
    except ValueError:
        raise RequestError(400, "invalid Content-Length") from None
    if length < 0:
        raise RequestError(400, "invalid Content-Length")
    if length > limit:
        raise RequestError(413, "request body too large")
    return length


AVATAR_UPLOAD = re.compile(r"/api/agents/[a-z][a-z0-9-]{0,31}/avatar")
APPROVALS = "/api/v1/coordination/approvals"
APPROVAL_IMAGE_UPLOAD = f"{APPROVALS}/images"


def request_limit(method, path):
    """Route-specific caps; all other routes keep MAX_BODY."""
    if method == "POST" and AVATAR_UPLOAD.fullmatch(urlsplit(path).path):
        return avatars.MAX_BODY
    if method == "POST" and urlsplit(path).path == "/api/threads":
        return spec_uploads.MAX_REQUEST
    if method == "POST" and urlsplit(path).path == APPROVAL_IMAGE_UPLOAD:
        return screenshots.MAX_BYTES
    return MAX_BODY


# The claude CLI turns these aliases into a full model id before the broker sees the request.
CLAUDE_ALIASES = models.CLAUDE_ALIASES


def model_warnings(settings):
    """One warning per configured Claude or Codex model the broker would refuse (403) at runtime.

    Advisory only: the broker is deployed separately, so a save is never rejected for this.
    """
    found = []
    for index, agent in enumerate(settings.agents):
        if agent.archived:
            continue
        engine = agent.engine
        for provider in ("claude", "codex"):
            if engine.runtime == "auto":
                model, field = engine.model_for(provider), f"agents.{index}.engine.models.{provider}"
            elif engine.provider == provider:
                model, field = engine.model, f"agents.{index}.engine.model"
            else:
                continue
            if model in CLAUDE_ALIASES and provider == "claude" or model.startswith(MODEL_PREFIXES[provider]):
                continue
            allowed = ", ".join(f"{prefix}*" for prefix in MODEL_PREFIXES[provider])
            found.append({"field": field, "message": f"{agent.name}: the credential broker only allows "
                                                     f"{provider} models matching {allowed}; {model!r} would be refused"})
    return found


def public_thread(row):
    data = {k: row.get(k) for k in PUBLIC_THREAD}
    data["readonly"] = row.get("kind") not in ("direct", "team")
    data["repo_created"] = bool(row.get("repo_created"))
    data["planner"] = row.get("planner", "")
    data["bead_seq"] = row.get("bead_seq", 0)
    data["api_client"] = row.get("api_client") or None
    data["past_usage_gate"] = row.get("past_gate") or "inherit"
    data["beads"] = []
    data["goal"] = goals.load(row)
    data["goal_outcome"] = row.get("goal_outcome") or ""
    return data


def _team_agents(job_team):
    return {*job_team.get("builders", ()), *(job_team.get(role) for role in fleet_settings.TEAM_ROLES)}


def _snippet(text, limit=60):
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _after(query):
    try:
        return int((query.get("after") or ["0"])[0] or 0)
    except ValueError:
        return 0


class App(job_api.JobApiRoutes):
    def __init__(self, cfg, store, engine, *, wake, ui_dir, can_write=lambda repo: True, live_usage=None,
                 gitea_url="", settings_path=None, model_list=None, avatars_dir=None,
                 frontier_models=None, resolve_coord_repo=None, coord_clock=time.time, handoff=None,
                 exposure="local", public_origin="", operator_config_path=None, operator_install_path=None,
                 operator_token_paths=None, browser_bind_host="127.0.0.1", scan_trigger=None):
        if exposure not in ("local", "proxy", "legacy-lan"):
            raise ValueError("invalid Vapula browser exposure")
        origin = urlsplit(public_origin)
        try:
            origin.port  # raises for an invalid port
        except ValueError:
            raise ValueError("proxy exposure requires a valid HTTPS origin") from None
        if exposure == "proxy" and (origin.scheme != "https" or not origin.netloc
                                     or origin.path not in ("", "/") or origin.query or origin.fragment
                                     or origin.username or origin.password):
            raise ValueError("proxy exposure requires an HTTPS public origin")
        if exposure != "proxy" and public_origin:
            raise ValueError("public origin is only for proxy exposure")
        self.exposure = exposure
        if exposure == "proxy":
            hostname = origin.hostname
            host = f"[{hostname}]" if ":" in hostname else hostname
            port = f":{origin.port}" if origin.port not in (None, 443) else ""
            self.public_origin = f"https://{host}{port}"
        else:
            self.public_origin = ""
        self.cfg, self.store, self.engine, self.wake = cfg, store, engine, wake
        self.gitea_url = gitea_url
        self.settings_path = settings_path  # None: fleet_settings.default_path()
        self.operator_config_path = Path(operator_config_path) if operator_config_path else None
        self.operator_config_loaded_version = (operator_config.view(self.operator_config_path)["version"]
                                               if self.operator_config_path else None)
        self.operator_config_lock = threading.Lock()
        self.operator_install_path = Path(operator_install_path) if operator_install_path else None
        self.operator_install_lock = threading.Lock()
        self.operator_token_paths = {kind: Path(path) for kind, path in (operator_token_paths or {}).items()
                                     if kind in {"fleet", "vapula"}}
        self.operator_token_lock = threading.Lock()
        self.browser_bind_host = browser_bind_host
        self.model_list = model_list or models.ModelList()
        self.frontier_models = frontier_models or models.FrontierModels()
        if hasattr(cfg, "model_label"):
            cfg.model_label = lambda provider, model: self.frontier_models.label(provider, model)  # at call time
        self.avatars_dir = Path(avatars_dir) if avatars_dir else fleet_settings.avatars_dir()
        self.avatar_lock = threading.Lock()  # store, save and prune as one step
        self.live_usage = live_usage or capacity.LiveUsage()
        self.ui_dir = Path(ui_dir) if ui_dir else None
        self.can_write = can_write
        self.resolve_coord_repo = resolve_coord_repo
        self.coord_clock = coord_clock
        self.project_beads = projects.BeadsCache(
            lambda database: server_beads.run_existing_json(database, ["list", "--all", "--limit", "0"]))
        # repo -> (read at, beads database or None): a ticket thread polls, .fleet.json rarely changes.
        self.repo_databases, self.repo_databases_lock = {}, threading.Lock()
        # Project label writes (up to two bd calls per epic) run off the request thread, one
        # project at a time under its own lock; the page polls while any is queued.
        self.project_writes = {}  # project id -> "queued", "running", or "again" (changed while running)
        self._project_locks = {}
        self._project_guard = threading.Lock()
        self.run_project_write = lambda work: threading.Thread(target=work, name="vapula-project-labels",
                                                               daemon=True).start()
        # Starts the fleet's scan once the owner's change has landed (vapula/scan_trigger.py);
        # None (tests, a local hand-off server) leaves the scan to its timer.
        self.scan_trigger = scan_trigger
        self.handoff = handoff
        if handoff is not None:
            handoff.app = self
        self.sessions = set()
        self.verify_commands = {}  # attempt id -> its verify command, for the publishing status line
        self.login_lock = threading.Lock()  # one scrypt check at a time
        self.mcp = mcp.Server(self)
        self.coordination_mcp = mcp.CoordinationServer(self)
        # The compute router (experimental; vapula/compute.py). It touches nothing until a compute
        # route is called, and there is none while compute.enabled is false.
        self.compute_router = compute.Router(lambda: self.cfg, store)

    # -- helpers
    def _json(self, status, body, headers=None):
        return status, {"Content-Type": "application/json", **(headers or {})}, json.dumps(body).encode()

    def authed(self, headers):
        # Header names are case-insensitive: HTTP/2 proxies and Playwright send them lowercase.
        h = {k.lower(): v for k, v in headers.items()}
        cookie = SimpleCookie(h.get("cookie") or "")
        return COOKIE in cookie and cookie[COOKIE].value in self.sessions

    # -- routing
    def handle(self, method, path, headers, body, connected=None):
        """*connected*() says whether the client still holds the connection, for the one route
        that waits (a queued POST /api/v1/compute/runs); None when the caller cannot tell."""
        url = urlsplit(path)
        query = parse_qs(url.query)
        refused = self.browser_proxy_refusal(url.path, headers)
        if refused:
            return refused
        if url.path == mcp.PATH:
            return self.mcp.handle(method, headers, body)
        if url.path == mcp.CoordinationServer.PATH:
            return self.coordination_mcp.handle(method, headers, body)
        if url.path.startswith("/api/v1/coordination/"):
            return self._coord_api(method, url.path, headers, body, query=query)
        if url.path.startswith("/api/v1/"):
            return self._job_api(method, url.path, query, headers, body, connected=connected)
        if method in ("POST", "PUT", "DELETE"):
            denied = self._csrf(headers, login=url.path == "/login")
            if denied:
                return denied
        if method == "POST" and url.path == "/login":
            return self._login(body)
        if method == "GET" and url.path.startswith("/avatars/"):
            return self._avatar_file(url.path[len("/avatars/"):])
        if not url.path.startswith("/api/"):
            return self._static(url.path)
        if not self.authed(headers):
            return self._json(401, {"error": "login required"})
        try:
            payload = json.loads(body or b"null")
        except ValueError:
            return self._json(400, {"error": "invalid JSON"})
        if url.path == "/api/operator-credentials":
            if method == "GET":
                return self._credential_status(headers)
            if method == "POST":
                return self._credential_action(payload, headers)
        routes = [
            ("GET", r"/api/coordination/agents", self._coord_owner_agents),
            ("GET", r"/api/coordination/beads", self._coord_owner_beads),
            ("GET", r"/api/contacts", self._contacts),
            ("GET", r"/api/settings", self._settings),
            ("PUT", r"/api/settings", self._put_settings),
            ("GET", r"/api/operator-config", self._operator_config),
            ("PUT", r"/api/operator-config", self._put_operator_config),
            ("GET", r"/api/operator-install", self._operator_install),
            ("PUT", r"/api/operator-install", self._put_operator_install),
            ("DELETE", r"/api/agents/([a-z][a-z0-9-]{0,31})", self._delete_agent),
            ("POST", r"/api/agents/([a-z][a-z0-9-]{0,31})/avatar", self._avatar),
            ("GET", r"/api/models", self._models),
            ("GET", r"/api/alerts", self._alerts),
            ("GET", r"/api/track-record", self._track_record_owner),
            ("POST", r"/api/alerts/dismiss", self._dismiss_alert),
            ("GET", r"/api/maintenance/repos", self._maintenance_repos),
            ("GET", r"/api/maintenance/repos/preview", self._maintenance_preview),
            ("POST", r"/api/maintenance/repos", self._maintenance_enroll),
            ("DELETE", r"/api/maintenance/repos/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)", self._maintenance_unenroll),
            ("POST", r"/api/maintenance/repos/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/remove", self._maintenance_remove),
            ("GET", r"/api/maintenance/repos/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/issues", self._maintenance_issues),
            ("GET", r"/api/projects/repo", self._project_repo),
            ("GET", r"/api/projects", self._projects),
            ("POST", r"/api/projects", self._start_project),
            ("POST", r"/api/projects/idea", self._create_idea_project),
            ("POST", r"/api/projects/plan", self._plan_project),
            ("POST", r"/api/projects/pending/(approve|dismiss)", self._pending_bead),
            ("POST", r"/api/projects/(p-[0-9a-f]{12})/messages", self._project_message),
            ("GET", r"/api/projects/(p-[0-9a-f]{12})", self._project),
            ("DELETE", r"/api/projects/(p-[0-9a-f]{12})", self._delete_project),
            ("PUT", r"/api/projects/(p-[0-9a-f]{12})/meta", self._update_project_meta),
            ("POST", r"/api/projects/(p-[0-9a-f]{12})/meta", self._update_project_meta),
            ("POST", r"/api/projects/(p-[0-9a-f]{12})/accept", self._accept_project),
            ("POST", r"/api/projects/(p-[0-9a-f]{12})/labels", self._project_labels),
            ("POST", r"/api/projects/(p-[0-9a-f]{12})/create-beads", self._create_project_beads),
            ("POST", r"/api/projects/(p-[0-9a-f]{12})/approve", self._approve_project),
            ("POST", r"/api/projects/(p-[0-9a-f]{12})/revise", self._revise_project),
            ("POST", r"/api/projects/(p-[0-9a-f]{12})/cancel", self._release_project),
            ("POST", r"/api/projects/(p-[0-9a-f]{12})/release", self._release_project),
            ("POST", r"/api/projects/(p-[0-9a-f]{12})/handoff", self._hand_off_project),
            ("POST", r"/api/projects/(p-[0-9a-f]{12})/beads/([A-Za-z][A-Za-z0-9_-]*-[A-Za-z0-9.]+)/agent",
             self._pin_project_bead),
            ("PUT", r"/api/projects/(p-[0-9a-f]{12})/usage-gate", self._project_usage_gate),
            ("PUT", r"/api/projects/(p-[0-9a-f]{12})/usage-budget", self._project_usage_budget),
            ("GET", r"/api/repositories/resolve", self._resolve_repository),
            ("POST", r"/api/repositories", self._create_repository),
            ("GET", r"/api/contacts/([a-z0-9-]+)/threads", self._threads),
            ("POST", r"/api/contacts/([a-z0-9-]+)/threads", self._create),
            ("GET", r"/api/threads", self._list_threads),
            ("GET", r"/api/inbox", self._inbox),
            ("POST", r"/api/approvals/items/(ai-[0-9a-f]+)/answer", self._approval_answer),
            ("GET", r"/api/approvals/images/(am-[0-9a-f]+)", self._approval_image),
            ("GET", r"/api/standing-teams", self._standing_teams),
            ("POST", r"/api/threads", self._create_thread),
            ("GET", r"/api/threads/([A-Za-z0-9_.-]+)", self._thread),
            ("GET", r"/api/threads/([A-Za-z0-9_.-]+)/screenshots/([0-9]+)", self._screenshot),
            ("PUT", r"/api/threads/([A-Za-z0-9_.-]+)/team", self._change_team),
            ("PUT", r"/api/threads/([A-Za-z0-9_.-]+)/usage-gate", self._set_usage_gate),
            ("GET", r"/api/threads/([A-Za-z0-9_.-]+)/events", self._events),
            ("POST", r"/api/threads/([A-Za-z0-9_.-]+)/messages", self._message),
            ("POST", r"/api/threads/([A-Za-z0-9_.-]+)/agent-messages", self._agent_message),
            ("POST", r"/api/threads/([A-Za-z0-9_.-]+)/retry", self._retry),
            ("POST", r"/api/threads/([A-Za-z0-9_.-]+)/stop", self._stop),
            ("POST", r"/api/threads/([A-Za-z0-9_.-]+)/release", self._release),
            ("POST", r"/api/threads/([A-Za-z0-9_.-]+)/handoff", self._handoff),
            ("POST", r"/api/threads/([A-Za-z0-9_.-]+)/dismiss", self._dismiss_thread),
            ("DELETE", r"/api/threads/([A-Za-z0-9_.-]+)", self._delete_thread),
        ]
        for verb, pattern, handler in routes:
            match = re.fullmatch(pattern, url.path)
            if match and verb == method:
                try:
                    return handler(*match.groups(), payload=payload, query=query)
                except BadInput as exc:
                    return self._json(400, {"error": exc.message, "field": exc.field})
        return self._json(404, {"error": "not found"})

    def browser_proxy_refusal(self, path, headers):
        """Only browser routes use the reverse proxy's HTTPS assertion."""
        if self.exposure != "proxy" or path.startswith("/api/v1/") or path in (
                mcp.PATH, mcp.CoordinationServer.PATH):
            return None
        h = {k.lower(): v for k, v in headers.items()}
        if h.get("host") != urlsplit(self.public_origin).netloc or h.get("x-forwarded-proto") != "https":
            return self._json(403, {"error": "HTTPS proxy required"})
        return None

    @staticmethod
    def _coord_model(model):
        """(provider, id) from a {provider, id} object, or None when either is not a short printable string."""
        provider, model_id = model.get("provider", ""), model.get("id", "")
        if any(not isinstance(v, str) or len(v) > 128 or not v.isprintable() for v in (provider, model_id)):
            return None
        return provider, model_id

    @staticmethod
    def _coord_public(row):
        return {"sessionId": row["id"], "agentId": row["principal_id"], "runtime": row["runtime"],
                "model": {"provider": row["model_provider"], "id": row["model_id"]},
                "repository": row["repo"] or None, "status": row["status"],
                "beadId": row["bead_id"] or None, "currentWorkVerified": False,
                "capabilities": json.loads(row["capabilities_json"]), "lastHeartbeatAt": row["last_heartbeat_at"],
                "expiresAt": row["expires_at"]}

    def _coord_owner_live(self):
        coordination = self.cfg.coordination
        rows = self.store.coordination_live(at=self.coord_clock())
        return [row for row in rows if (p := coordination.principal(row["principal_id"]))
                and hmac.compare_digest(p.token_sha256, row["credential_hash"])]

    def _coord_owner_agents(self, payload=None, query=None):
        if not self.cfg.coordination.enabled:
            return self._json(404, {"error": "not found"})
        return self._json(200, [self._coord_public(row) for row in self._coord_owner_live()])

    def _coord_owner_beads(self, payload=None, query=None):
        """Bead counts, all in-progress and the top ?ready=N (default 5) ready Beads per connected repository.

        ?repo=OWNER/NAME limits it to that repository and &all=1 returns its whole ready list. A Bead a
        live session reports working on is left out of Ready, as the card already shows it.
        """
        if not self.cfg.coordination.enabled:
            return self._json(404, {"error": "not found"})
        query = query or {}
        limit, only = (query.get("ready") or [str(COORD_READY_DEFAULT)])[0], (query.get("repo") or [""])[0]
        if not limit.isdigit() or int(limit) > COORD_READY_MAX:
            return self._json(400, {"error": f"ready must be 0-{COORD_READY_MAX}"})
        limit = None if (query.get("all") or [""])[0] in ("1", "true") and only else int(limit)
        reported, claimed = {}, {}
        for row in self._coord_owner_live():
            if row["repo"]:
                reported.setdefault(row["repo"], set()).update([row["beads_database"]] if row["beads_database"] else [])
                claimed.setdefault(row["repo"], set()).update([row["bead_id"]] if row["bead_id"] else [])
        if only and only not in reported:
            return self._json(404, {"error": "no connected session in that repository"})
        return self._json(200, {"repositories": [self._coord_repo_beads(repo, reported[repo], limit, claimed[repo])
                                                 for repo in sorted(reported) if not only or repo == only]})

    def _coord_repo_beads(self, repo, reported=(), limit=COORD_READY_DEFAULT, claimed=()):
        """One repository's remaining Beads; a read failure is reported, never an empty list.

        The database is the fleet enrollment's, else the one the repository's
        live sessions report, which must exist on the shared server. Sessions
        that disagree are shown as a conflict, never resolved by a guess.
        Ready is sorted by priority and cut to limit (None for all); counts cover the whole list.
        """
        view = {"repository": repo, "state": "ok", "counts": {"inProgress": 0, "ready": 0, "readyByPriority": {}},
                "ready": [], "inProgress": []}
        try:
            settings = self.engine.git.settings(repo)
            database = project.beads_database(settings) if isinstance(settings, dict) else None
            if not database and len(reported) > 1:
                return {**view, "state": "conflict", "databases": sorted(reported)}
            database = database or next(iter(reported), None)
            if not database:
                return {**view, "state": "not-enrolled"}
            ready = server_beads.run_existing_json(
                database, ["ready", "--exclude-type", "epic", "--exclude-label",
                           ",".join(server_beads.EXCLUDED_LABELS)])
            working = server_beads.run_existing_json(database, ["list", "--status", "in_progress"])
        except server_beads.NotEnrolled:
            return {**view, "state": "not-enrolled"}
        except Exception:
            return {**view, "state": "unavailable"}
        if any(not isinstance(rows, list) or any(not isinstance(row, dict) or not isinstance(row.get("id"), str)
                                                 for row in rows) for rows in (ready, working)):
            return {**view, "state": "unavailable"}
        bead = lambda row: {**self._coord_bead_view(row), "priority": row.get("priority")}
        rank = lambda row: (not isinstance(row.get("priority"), int), row.get("priority") or 0)
        ready = sorted((row for row in ready if row["id"] not in claimed), key=rank)
        by_priority = {}
        for row in ready:
            key = f"P{row['priority']}" if isinstance(row.get("priority"), int) else "none"
            by_priority[key] = by_priority.get(key, 0) + 1
        return {**view, "counts": {"inProgress": len(working), "ready": len(ready), "readyByPriority": by_priority},
                "ready": [bead(row) for row in ready[:limit]], "inProgress": [bead(row) for row in working]}

    @staticmethod
    def _coord_bearer(headers):
        h = {k.lower(): v for k, v in headers.items()}
        scheme, _, token = (h.get("authorization") or "").partition(" ")
        return token.strip() if scheme.lower() == "bearer" else ""

    def _coord_session(self, token):
        if not token or not token.startswith("vcs_"):
            return None, None
        row = self.store.coordination_session(hashlib.sha256(token.encode()).hexdigest(), at=self.coord_clock())
        principal = self.cfg.coordination.principal(row["principal_id"]) if row else None
        if principal is None or not hmac.compare_digest(principal.token_sha256, row["credential_hash"]):
            return None, None
        if row["repo"] and not principal.may_use_repo(row["repo"]):
            return None, None
        return row, principal

    def _coord_offline_key(self, sender, row, sender_any_repo):
        """The agent mailbox ("p:<principal>:<repo>") that holds mail for *row*, a session gone offline,
        or None when *sender* may not leave it mail there (vap-z4yi).

        The same rules as mail to a live session: the same repository, unless both are the owner's own
        sessions; a principal that still has `message` and that repository, on the credential the
        session held. Whichever session of that agent next runs in that repository reads it.
        A session with no repository cannot have mail held in a shared empty-repo mailbox (vap-y1xv).
        """
        if not row["repo"]:
            return None
        other = self.cfg.coordination.principal(row["principal_id"])
        if (other is None or not other.allows("message")
                or not hmac.compare_digest(other.token_sha256, row["credential_hash"])):
            return None
        if sender["repo"] == row["repo"] and other.may_use_repo(row["repo"]):
            return f"p:{other.id}:{row['repo']}"
        if sender_any_repo and other.allows("message:any-repo") and other.may_use_repo(row["repo"]):
            return f"p:{other.id}:{row['repo']}"
        return None

    def _coord_any_repo(self, rows):
        """Ids of the sessions among *rows* that are the owner's own: mail between two of them is not
        limited to one repository.

        That is a live session of a principal the owner gave `message` and `message:any-repo` (the
        presence principals for the owner's local runtimes), on its current credential and in a
        repository it may use or none. A session bound as an OpenCode handoff sender runs in a
        container and keeps repository-scoped mail even under such a principal. Fleet workers have no
        coordination principal at all.
        """
        coordination = self.cfg.coordination
        candidates = [row for row in rows if (p := coordination.principal(row["principal_id"])) is not None
                      and p.allows("message") and p.allows("message:any-repo")
                      and hmac.compare_digest(p.token_sha256, row["credential_hash"])
                      and (not row["repo"] or p.may_use_repo(row["repo"]))]
        bound = self.store.coordination_handoff_bound(row["id"] for row in candidates)
        return {row["id"] for row in candidates if row["id"] not in bound}

    def _coord_repo(self, repo, principal):
        if repo is None or repo == "":
            return "", None
        if not isinstance(repo, str):
            return None, self._json(400, {"error": "repository must be owner/name or host/owner/name"})
        if config.EXTERNAL_REPO.fullmatch(repo):
            host, rest = repo.split("/", 1)
            normalized = f"{host.lower()}/{rest}"
            if not (principal.may_use_repo(normalized) or principal.allows("message:any-repo")):
                return None, self._json(403, {"error": "repository not authorized"})
            return normalized, None
        if not config.REPO.fullmatch(repo):
            return None, self._json(400, {"error": "repository must be owner/name"})
        if not principal.may_use_repo(repo):
            return None, self._json(403, {"error": "repository not authorized"})
        if self.resolve_coord_repo is None:
            return None, self._json(503, {"error": "repository resolver unavailable"})
        try:
            canonical = self.resolve_coord_repo(repo)
        except GiteaError as exc:
            return None, self._json(404 if exc.status == 404 else 503,
                                    {"error": "repository unavailable"})
        if not isinstance(canonical, str) or not config.REPO.fullmatch(canonical) or not principal.may_use_repo(canonical):
            return None, self._json(403, {"error": "repository not authorized"})
        return canonical, None

    def _coord_delegation_source(self, repo, bead_id):
        """Read only the origin repository's enrolled Beads database."""
        try:
            settings = self.engine.git.settings(repo)
            database = project.beads_database(settings) if isinstance(settings, dict) else None
            if not database:
                return None, None, self._json(409, {"code": "BEADS_NOT_ENROLLED",
                                                    "error": "origin repository has no enrolled Beads database"})
            rows = server_beads.run_existing_json(database, ["show", bead_id])
        except (server_beads.NotEnrolled, server_beads.Unreachable, OSError, ValueError) as exc:
            return None, None, self._json(503, {"code": "BEADS_UNAVAILABLE", "error": str(exc)})
        except Exception:
            return None, None, self._json(503, {"code": "BEADS_UNAVAILABLE",
                                                "error": "origin Beads cannot be verified"})
        row = rows[0] if isinstance(rows, list) and rows else None
        if not isinstance(row, dict) or row.get("id") != bead_id:
            return None, None, self._json(404, {"code": "BEAD_UNAVAILABLE", "error": "Bead unavailable"})
        return database, row, None

    @staticmethod
    def _coord_delegation_view(row):
        return {"delegationId": row["id"], "repository": row["repo"], "beadId": row["bead_id"],
                "from": {"agentId": row["sender_principal"], "sessionId": row["sender_session"]},
                "to": {"agentId": row["receiver_principal"], "sessionId": row["receiver_session"]},
                "state": row["state"], "reason": row["reason"], "errorCode": row["error_code"] or None,
                "expiresAt": row["expires_at"]}

    @staticmethod
    def _coord_publication_view(row):
        if row is None:
            return None
        return {"stage": row["stage"], "branch": row["branch"],
                "commitSha": row["commit_sha"] or None, "pullNumber": row["pr_number"] or None,
                "pullUrl": row["pr_url"] or None, "ciState": row["ci_state"] or None,
                "errorCode": row["error_code"] or None, "errorDetail": row["error_detail"] or None}

    @staticmethod
    def _coord_bead_view(row):
        return {"beadId": row["id"], "title": row.get("title", ""), "status": row.get("status", ""),
                "assignee": row.get("assignee") or None}

    @staticmethod
    def _coord_approval_view(batch):
        """A batch as the asking agent reads it; answer and acted are None until given."""
        items = []
        for item in batch["items"]:
            labels = {option["key"]: option["label"] for option in item["options"]}
            items.append({"id": item["id"], "title": item["title"], "body": item["body"],
                          "options": item["options"], "hands": item["hands"], "images": item["images"],
                          "answer": item["answer"] or None, "answerLabel": labels.get(item["answer"]),
                          "note": item["note"], "answeredAt": item["answered_at"],
                          "dismissed": item["dismissed"],
                          "acted": item["acted"] if item["acted_at"] is not None else None})
        return {"id": batch["id"], "repository": batch["repo"] or None, "label": batch["session_label"],
                "createdAt": batch["created_at"], "withdrawn": batch["withdrawn_at"] is not None,
                "expired": batch["expired_at"] is not None,
                "answered": all(item["answer"] or item["note"] or item["dismissed"] for item in items),
                "items": items}

    def _coord_approvals(self, method, path, session, body, query):
        """Questions this session queues for the owner (vap-zm2c). A batch belongs to its agent and
        repository, so a later session of the same agent there can read the answers."""
        at, mine = self.coord_clock(), (session["principal_id"], session["repo"])
        if method == "POST" and path == APPROVAL_IMAGE_UPLOAD:
            alt = (query.get("alt") or [""])[0]
            try:
                screenshots.check_png(body)
            except screenshots.ScreenshotError as exc:
                return self._json(400, {"error": str(exc).replace("screenshot", "image")})
            return self._json(201, {"id": self.store.approval_add_image(session["principal_id"], body, alt, at=at)})
        payload = None
        if method == "POST":
            try:
                payload = json.loads(body or b"null")
            except ValueError:
                return self._json(400, {"error": "invalid JSON"})
            if not isinstance(payload, dict):
                return self._json(400, {"error": "a JSON object is required"})
        if method == "POST" and path == APPROVALS:
            if set(payload) - {"clientRef", "label", "items"}:
                return self._json(400, {"error": "only clientRef, label and items are accepted"})
            label = payload.get("label") or f"{session['runtime']}-{session['id'][3:7]}"
            status, batch = self.store.approval_create(session, payload.get("items"), label=label, at=at,
                                                       client_ref=payload.get("clientRef"))
            return self._json(201 if status == "created" else 200,
                              {"id": batch["id"], "items": [item["id"] for item in batch["items"]]})
        if method == "GET" and path == APPROVALS:
            return self._json(200, {"batches": [self._coord_approval_view(batch)
                                                for batch in self.store.approval_batches_for(*mine)]})
        result = None
        if method == "GET" and (match := re.fullmatch(APPROVALS + r"/(ab-[0-9a-f]+)", path)):
            batch = self.store.approval_batch(match.group(1))
            if batch is not None and (batch["principal_id"], batch["repo"]) == mine:
                return self._json(200, self._coord_approval_view(batch))
        elif method == "POST" and (match := re.fullmatch(APPROVALS + r"/items/(ai-[0-9a-f]+)/acted", path)):
            result = self.store.approval_acted(match.group(1), *mine, payload.get("text"), at=at)
        elif method == "POST" and (match := re.fullmatch(APPROVALS + r"/(ab-[0-9a-f]+)/withdraw", path)):
            result = self.store.approval_withdraw(match.group(1), *mine, at=at)
        return self._json(200, {"ok": True}) if result == "ok" else self._json(404, {"error": "not found"})

    def _coord_api(self, method, path, headers, body, *, query=None):
        coordination = self.cfg.coordination
        if not coordination.enabled:
            return self._json(404, {"error": "not found"})
        h = {k.lower(): v for k, v in headers.items()}
        wanted = "image/png" if path == APPROVAL_IMAGE_UPLOAD else "application/json"
        if method == "POST" and not (h.get("content-type") or "").lower().startswith(wanted):
            return self._json(415, {"error": f"Content-Type must be {wanted}"})
        token = self._coord_bearer(headers)
        if method == "POST" and path == "/api/v1/coordination/sessions":
            principal = coordination.bearer(token)
            if principal is None:
                return self.unauthorized()
            if not principal.allows("register"):
                return self._json(403, {"error": "registration not allowed"})
            try:
                payload = json.loads(body or b"null")
            except ValueError:
                return self._json(400, {"error": "invalid JSON"})
            if not isinstance(payload, dict) or type(payload.get("schemaVersion")) is not int or payload["schemaVersion"] != 1:
                return self._json(400, {"error": "schemaVersion 1 required"})
            instance_id, runtime = payload.get("instanceId"), payload.get("runtime")
            if not isinstance(instance_id, str) or not 1 <= len(instance_id) <= 128 or not instance_id.isprintable():
                return self._json(400, {"error": "instanceId required"})
            if not isinstance(runtime, str) or not 1 <= len(runtime) <= 64 or not runtime.isprintable():
                return self._json(400, {"error": "runtime required"})
            model, capabilities = payload.get("model") or {}, payload.get("capabilities") or {}
            if not isinstance(model, dict) or not isinstance(capabilities, dict) or len(json.dumps(capabilities)) > 4096:
                return self._json(400, {"error": "invalid model or capabilities"})
            if (identity := self._coord_model(model)) is None:
                return self._json(400, {"error": "invalid model"})
            provider, model_id = identity
            # Display only: the owner page reads it after checking it exists on the shared server.
            beads_database = payload.get("beadsDatabase", "")
            if beads_database != "" and not (isinstance(beads_database, str) and len(beads_database) <= 64
                                             and project.BEADS_DATABASE.fullmatch(beads_database)):
                return self._json(400, {"error": "invalid beadsDatabase"})
            repo, error = self._coord_repo(payload.get("repository"), principal)
            if error:
                return error
            issued = self.store.coordination_register(principal.id, principal.token_sha256, instance_id,
                                                       runtime, provider, model_id, repo, capabilities,
                                                       clock=self.coord_clock, lease=coordination.lease_seconds,
                                                       beads_database=beads_database if repo else "")
            return self._json(201, {"agentId": principal.id, **issued,
                                    "heartbeatIntervalSeconds": coordination.heartbeat_seconds,
                                    "leaseSeconds": coordination.lease_seconds,
                                    "repository": repo or None})
        session, principal = self._coord_session(token)
        if session is None:
            return self.unauthorized()
        if path == APPROVALS or path.startswith(APPROVALS + "/"):
            if not principal.allows("message"):
                return self._json(403, {"error": "asking the owner not allowed"})
            try:
                return self._coord_approvals(method, path, session, body, query or {})
            except approvals.ApprovalError as exc:
                return self._json(400, {"error": str(exc)})
        bead_match = re.fullmatch(r"/api/v1/coordination/beads/([A-Za-z0-9_.-]{1,128})(?:/(heartbeat))?", path)
        ready = method == "GET" and path == "/api/v1/coordination/beads/ready"
        show_bead = method == "GET" and bead_match and not bead_match.group(2) and not ready
        heartbeat_bead = method == "POST" and bead_match and bead_match.group(2) == "heartbeat"
        claim_bead = method == "POST" and path == "/api/v1/coordination/beads/claim"
        if ready or show_bead or heartbeat_bead or claim_bead:
            if not principal.allows("beads:claim") or not principal.beads_actor:
                return self._json(403, {"code": "BEADS_NOT_ALLOWED", "error": "Beads access not allowed"})
            if ready or show_bead:
                values = (query or {}).get("repository", [])
                if len(values) != 1 or set(query or {}) != {"repository"}:
                    return self._json(400, {"error": "repository required"})
                requested_repo = values[0]
            else:
                try:
                    payload = json.loads(body or b"null")
                except ValueError:
                    return self._json(400, {"error": "invalid JSON"})
                expected = {"repository", "clientRef"} if claim_bead else {"repository"}
                if not isinstance(payload, dict) or set(payload) != expected:
                    return self._json(400, {"error": "invalid Beads request"})
                requested_repo = payload["repository"]
                if claim_bead and (not isinstance(payload["clientRef"], str)
                                   or not 1 <= len(payload["clientRef"]) <= 128
                                   or not payload["clientRef"].isprintable()):
                    return self._json(400, {"error": "invalid clientRef"})
            repo, error = self._coord_repo(requested_repo, principal)
            if error:
                return error
            if not repo or session["repo"] != repo:
                return self._json(403, {"code": "REPOSITORY_UNAVAILABLE", "error": "repository unavailable"})
            try:
                settings = self.engine.git.settings(repo)
                database = project.beads_database(settings) if isinstance(settings, dict) else None
                if not database:
                    return self._json(409, {"code": "BEADS_NOT_ENROLLED", "error": "origin Beads not enrolled"})
                if claim_bead or heartbeat_bead:
                    try:
                        writable = self.can_write(repo)
                    except GiteaError:
                        writable = False
                    if not writable:
                        return self._json(403, {"code": "REPOSITORY_UNAVAILABLE",
                                                "error": "repository unavailable"})
                if claim_bead:
                    # Replays and a principal-wide pending claim must be read
                    # from the durable ledger before an unavailable Beads probe
                    # can mask their outcome. New claims still probe before reserve.
                    result, prior = self.store.coordination_claim_inspect(
                        session, repo, principal.beads_actor, payload["clientRef"], clock=self.coord_clock)
                    if result == "eligible":
                        try:
                            server_beads.existing_stub(database)
                        except Exception:
                            # Another request could reserve while the probe was
                            # in flight; prefer that durable result if it did.
                            result, prior = self.store.coordination_claim_inspect(
                                session, repo, principal.beads_actor, payload["clientRef"],
                                clock=self.coord_clock)
                            if result == "eligible":
                                raise
                        else:
                            result, prior = self.store.coordination_claim_begin(
                                session, repo, principal.beads_actor, payload["clientRef"], database,
                                clock=self.coord_clock)
                    if result == "conflict":
                        return self._json(409, {"code": "CLIENT_REF_CONFLICT", "error": "clientRef already used"})
                    if result == "session_expired":
                        return self._json(409, {"code": "SESSION_EXPIRED", "error": "session expired"})
                    if result == "replayed" and prior["database_name"] and prior["database_name"] != database:
                        return self._json(409, {"code": "CLIENT_REF_CONFLICT",
                                                "error": "Beads database changed since claim"})
                    if result == "replayed" and prior["state"] == "pending" and (
                            prior["database_name"] == database and prior["request_token"]):
                        try:
                            receipt = server_beads.claim_receipt(database, prior["request_token"])
                        except Exception:
                            return self._json(409, {"code": "CLAIM_UNCERTAIN",
                                                    "error": "prior claim outcome needs reconciliation"})
                        if (receipt and receipt.get("request_id") == prior["request_token"]
                                and receipt.get("actor") == principal.beads_actor
                                and isinstance(receipt.get("issue_id"), str)
                                and receipt["issue_id"]):
                            self.store.coordination_claim_finish(
                                principal.id, payload["clientRef"], "claimed", receipt["issue_id"],
                                clock=self.coord_clock)
                            prior = self.store.coordination_claim(principal.id, payload["clientRef"])
                    if result == "pending" or result == "replayed" and prior["state"] == "pending":
                        return self._json(409, {"code": "CLAIM_UNCERTAIN",
                                                "error": "prior claim outcome needs reconciliation"})
                    if result == "replayed" and prior["state"] == "empty":
                        return self._json(200, {"bead": None, "created": False})
                    if result == "replayed":
                        rows = server_beads.run_existing_json(database, ["show", prior["bead_id"]])
                    else:
                        reservation = self.store.coordination_claim(principal.id, payload["clientRef"])
                        if (not reservation or reservation["database_name"] != database
                                or not reservation["request_token"]):
                            return self._json(503, {"code": "CLAIM_UNCERTAIN",
                                                    "error": "claim reservation unavailable"})
                        raw = server_beads.run_existing(
                            database, ["ready", "--claim", "--exclude-type", "epic", "--exclude-label",
                                       ",".join(server_beads.EXCLUDED_LABELS), "--claim-request-id",
                                       reservation["request_token"], "--json"],
                            actor=principal.beads_actor)
                        # A successful command with no usable reply may have
                        # committed a claim. Only explicit JSON [] means empty.
                        if not raw.strip():
                            return self._json(503, {"code": "CLAIM_UNCERTAIN", "error": "empty claim reply"})
                        rows = json.loads(raw)
                        if not isinstance(rows, list) or len(rows) > 1:
                            return self._json(503, {"code": "CLAIM_UNCERTAIN", "error": "invalid claim result"})
                        row = rows[0] if rows else None
                        if rows and (not isinstance(row, dict) or not isinstance(row.get("id"), str)
                                     or row.get("status") != "in_progress"
                                     or row.get("assignee") != principal.beads_actor):
                            return self._json(503, {"code": "CLAIM_UNCERTAIN", "error": "invalid claim result"})
                        if row is not None:
                            receipt = server_beads.claim_receipt(database, reservation["request_token"])
                            if (not receipt or receipt.get("request_id") != reservation["request_token"]
                                    or receipt.get("actor") != principal.beads_actor
                                    or receipt.get("issue_id") != row["id"]):
                                return self._json(503, {"code": "CLAIM_UNCERTAIN",
                                                        "error": "claim receipt unavailable"})
                        self.store.coordination_claim_finish(
                            principal.id, payload["clientRef"], "claimed" if row else "empty",
                            row["id"] if row else "", clock=self.coord_clock)
                    row = rows[0] if isinstance(rows, list) and rows else None
                    if result == "replayed" and (not isinstance(row, dict) or row.get("id") != prior["bead_id"]
                                                 or row.get("status") != "in_progress"
                                                 or row.get("assignee") != principal.beads_actor):
                        return self._json(409, {"code": "CLAIM_NO_LONGER_HELD", "error": "claim no longer held"})
                    return self._json(200, {"bead": None if row is None else self._coord_bead_view(row),
                                            "created": result == "created"})
                if heartbeat_bead:
                    try:
                        server_beads.run_existing(database, ["heartbeat", bead_match.group(1)],
                                                  actor=principal.beads_actor)
                    except subprocess.CalledProcessError:
                        return self._json(409, {"code": "BEAD_NOT_HELD", "error": "Bead claim not held"})
                    return self._json(200, {"ok": True})
                rows = server_beads.run_existing_json(
                    database, ["ready", "--exclude-type", "epic", "--exclude-label",
                               ",".join(server_beads.EXCLUDED_LABELS)] if ready else ["show", bead_match.group(1)])
            except server_beads.NotEnrolled:
                return self._json(409, {"code": "BEADS_NOT_ENROLLED", "error": "Beads database not enrolled"})
            except Exception:
                return self._json(503, {"code": "CLAIM_UNCERTAIN" if claim_bead else "BEADS_UNAVAILABLE",
                                        "error": "origin Beads unavailable"})
            if not isinstance(rows, list) or any(not isinstance(row, dict) or not isinstance(row.get("id"), str)
                                                  for row in rows):
                return self._json(503, {"code": "BEADS_UNAVAILABLE", "error": "invalid Beads response"})
            if ready:
                return self._json(200, {"beads": [self._coord_bead_view(row) for row in rows]})
            row = rows[0] if rows else None
            if row is None or row["id"] != bead_match.group(1):
                return self._json(404, {"code": "BEAD_UNAVAILABLE", "error": "Bead unavailable"})
            return self._json(200, {"bead": self._coord_bead_view(row)})
        if path == "/api/v1/coordination/delegations" and method == "POST":
            if not principal.allows("delegate:offer") or not principal.beads_actor:
                return self._json(403, {"code": "DELEGATION_NOT_ALLOWED", "error": "delegation not allowed"})
            try:
                payload = json.loads(body or b"null")
            except ValueError:
                return self._json(400, {"error": "invalid JSON"})
            if not isinstance(payload, dict) or set(payload) != {"repository", "beadId", "toSessionId",
                                                                "reason", "clientRef"}:
                return self._json(400, {"error": "invalid delegation offer"})
            bead_id, target_id = payload["beadId"], payload["toSessionId"]
            reason, client_ref = payload["reason"], payload["clientRef"]
            if (not isinstance(bead_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", bead_id)
                    or not isinstance(target_id, str) or not re.fullmatch(r"cs-[0-9a-f]+", target_id)
                    or not isinstance(reason, str) or not reason.strip() or len(reason) > 4000
                    or not isinstance(client_ref, str) or not 1 <= len(client_ref) <= 128
                    or not client_ref.isprintable()):
                return self._json(400, {"error": "invalid delegation offer"})
            repo, error = self._coord_repo(payload["repository"], principal)
            if error:
                return error
            fingerprint = hashlib.sha256(json.dumps([repo, bead_id, target_id, reason.strip()],
                                                    separators=(",", ":")).encode()).hexdigest()
            old = self.store.coordination_delegation_existing(principal.id, client_ref,
                                                              clock=self.coord_clock)
            if old:
                if old["fingerprint"] != fingerprint:
                    return self._json(409, {"code": "CLIENT_REF_CONFLICT", "error": "clientRef already used"})
                return self._json(200, {"created": False, **self._coord_delegation_view(old)})
            target = next((row for row in self.store.coordination_live(at=self.coord_clock())
                           if row["id"] == target_id), None)
            recipient = coordination.principal(target["principal_id"]) if target else None
            if (recipient is None or target_id == session["id"] or not recipient.allows("delegate:accept")
                    or not recipient.beads_actor or not recipient.may_use_repo(repo)
                    or not hmac.compare_digest(recipient.token_sha256, target["credential_hash"])):
                return self._json(404, {"code": "RECIPIENT_UNAVAILABLE", "error": "recipient unavailable"})
            try:
                writable = self.can_write(repo)
            except GiteaError:
                writable = False
            if not writable:
                return self._json(403, {"code": "REPOSITORY_UNAVAILABLE",
                                        "error": "repository unavailable"})
            _, row, error = self._coord_delegation_source(repo, bead_id)
            if error:
                return error
            if row.get("status") != "in_progress" or row.get("assignee") != principal.beads_actor:
                return self._json(409, {"code": "NOT_BEAD_OWNER", "error": "sender does not own Bead"})
            result, offered = self.store.coordination_delegation_offer(
                session, target, repo=repo, bead_id=bead_id, sender_actor=principal.beads_actor,
                receiver_actor=recipient.beads_actor, client_ref=client_ref, fingerprint=fingerprint,
                reason=reason.strip(), clock=self.coord_clock)
            if result != "created" and result != "replayed":
                code = {"conflict": "CLIENT_REF_CONFLICT", "busy": "BEAD_DELEGATION_BUSY",
                        "receiver_expired": "RECIPIENT_UNAVAILABLE",
                        "sender_expired": "SESSION_EXPIRED"}[result]
                return self._json(409, {"code": code, "error": "delegation unavailable"})
            return self._json(201 if result == "created" else 200,
                              {"created": result == "created", **self._coord_delegation_view(offered)})
        match = re.fullmatch(r"/api/v1/coordination/delegations/(cd-[0-9a-f]+)(?:/(accept|decline|publish))?", path)
        if match and (method == "GET" and not match.group(2) or method == "POST" and match.group(2)):
            row = self.store.coordination_delegation(match.group(1), clock=self.coord_clock)
            if (row is None or session["id"] not in (row["sender_session"], row["receiver_session"])
                    or not principal.may_use_repo(row["repo"])):
                return self._json(404, {"error": "delegation unavailable"})
            if method == "GET":
                return self._json(200, {**self._coord_delegation_view(row),
                                        "publication": self._coord_publication_view(
                                            self.store.coordination_handoff_publication(row["id"]))})
            if session["id"] != row["receiver_session"] or not principal.allows("delegate:accept"):
                return self._json(403, {"error": "recipient only"})
            action = match.group(2)
            if action == "publish":
                if self.handoff is None or row["state"] != "released":
                    return self._json(409, {"code": "HANDOFF_NOT_RELEASED",
                                            "error": "recipient handoff is not released"})
                try:
                    publication = self.handoff.request_publication(row)
                except (ValueError, RuntimeError) as exc:
                    return self._json(409, {"code": "PUBLICATION_UNAVAILABLE", "error": str(exc)})
                self.wake.set()
                return self._json(202, {"delegationId": row["id"],
                                        "publication": self._coord_publication_view(publication)})
            if action == "accept":
                if self.handoff is None or not self.handoff.supports(row):
                    return self._json(409, {"code": "UNSUPPORTED_RUNTIME",
                                            "error": "trusted sender checkpoint unavailable"})
                if row["state"] in ("accepted", "preparing", "committed", "released"):
                    return self._json(200 if row["state"] == "released" else 202,
                                      self._coord_delegation_view(row))
                result, changed = self.store.coordination_delegation_transition(
                    row["id"], session["id"], "accepted", clock=self.coord_clock)
                if result in ("missing", "expired", "conflict", "receiver_expired"):
                    return self._json(409, {"code": "OFFER_UNAVAILABLE", "error": "offer unavailable"})
                self.wake.set()
                return self._json(202, self._coord_delegation_view(changed))
            result, changed = self.store.coordination_delegation_transition(
                row["id"], session["id"], "declined", clock=self.coord_clock)
            if result in ("missing", "expired", "conflict", "receiver_expired"):
                return self._json(409, {"code": "OFFER_UNAVAILABLE", "error": "offer unavailable"})
            return self._json(200, self._coord_delegation_view(changed))
        match = re.fullmatch(r"/api/v1/coordination/help/(d-[0-9a-f]+)", path)
        if method == "GET" and match:
            if not principal.allows("spawn:request"):
                return self._json(403, {"error": "managed help not allowed"})
            reservation = self.store.coordination_help_reservation(match.group(1))
            thread = self.store.thread(match.group(1)) if reservation else None
            if (reservation is None or thread is None or reservation["principal_id"] != principal.id
                    or thread["repo"] != session["repo"]):
                return self._json(404, {"error": "help request unavailable"})
            return self._json(200, {"reservationId": reservation["id"], "job": self._job(thread),
                                    "answer": thread["completion_summary"] or None})
        if path == "/api/v1/coordination/help" and method == "POST":
            if not principal.allows("spawn:request") or not session["repo"]:
                return self._json(403, {"code": "HELP_NOT_ALLOWED", "error": "managed help not allowed"})
            try:
                payload = json.loads(body or b"null")
            except ValueError:
                return self._json(400, {"error": "invalid JSON"})
            if not isinstance(payload, dict) or set(payload) - {"contact", "task", "clientRef", "kind"}:
                return self._json(400, {"error": "invalid help request"})
            contact_id, task, client_ref = payload.get("contact"), payload.get("task"), payload.get("clientRef")
            kind = payload.get("kind", "question")
            if (not isinstance(contact_id, str) or contact_id not in principal.contacts
                    or self.cfg.contact(contact_id) is None):
                return self._json(404, {"code": "CONTACT_UNAVAILABLE", "error": "contact unavailable"})
            if (not isinstance(task, str) or not task.strip() or len(task) > 8000
                    or not isinstance(client_ref, str) or not 1 <= len(client_ref) <= 128
                    or not client_ref.isprintable() or kind not in ("question", "review")):
                return self._json(400, {"error": "invalid help request"})
            contact = self.cfg.contact(contact_id)
            if contact.archived or "direct" not in contact.modes:
                return self._json(403, {"code": "CONTACT_UNAVAILABLE", "error": "contact unavailable"})
            repo = session["repo"]
            try:
                writable = principal.may_use_repo(repo) and self.can_write(repo)
            except GiteaError:
                writable = False
            if not writable:
                return self._json(403, {"code": "REPOSITORY_UNAVAILABLE", "error": "repository unavailable"})
            instruction = f"{kind.title()} requested by coordination agent {principal.id}:\n\n{task.strip()}"
            fingerprint = hashlib.sha256(json.dumps(
                [contact_id, repo, instruction], separators=(",", ":")).encode()).hexdigest()
            old = self.store.coordination_help_existing(principal.id, client_ref)
            if old:
                if old["fingerprint"] != fingerprint:
                    return self._json(409, {"code": "CLIENT_REF_CONFLICT", "error": "clientRef already used"})
                return self._json(200, {"created": False, "reservationId": old["id"],
                                        "job": self._job(self.store.thread(old["thread_id"]))})
            with self.engine.lock:
                old = self.store.coordination_help_existing(principal.id, client_ref)
                if old:
                    if old["fingerprint"] != fingerprint:
                        return self._json(409, {"code": "CLIENT_REF_CONFLICT", "error": "clientRef already used"})
                    return self._json(200, {"created": False, "reservationId": old["id"],
                                            "job": self._job(self.store.thread(old["thread_id"]))})
                self.engine.capacity.refresh()
                provider, reason = self.engine.capacity.decide(contact)
                if provider is None:
                    code = "BROKER_UNAVAILABLE" if "broker unavailable" in reason else "FRONTIER_UNAVAILABLE"
                    return self._json(503 if code == "BROKER_UNAVAILABLE" else 409,
                                      {"code": code, "error": reason})
                try:
                    resolved = self.cfg.engine_for(contact_id, provider)
                except ValueError:
                    resolved = None
                if resolved is None:
                    return self._json(503, {"code": "ENGINE_UNAVAILABLE", "error": "contact engine unavailable"})
                local_free, slot_key = None, ""
                if provider in usage.LOCAL_TIERS:
                    try:
                        local_free = self.engine.capacity.strict_local_free(resolved.model, resolved.endpoint)
                    except capacity.CapacityUnavailable as exc:
                        return self._json(503, {"code": "LOCAL_HEALTH_UNKNOWN", "error": str(exc)})
                    slot_key = f"{resolved.endpoint}|{resolved.model}"
                try:
                    outcome, thread_id = self.store.coordination_help_create(
                        session, principal.id, client_ref, fingerprint, contact_id, repo, instruction,
                        provider, slot_key, running_count=self.engine.running_count(contact_id),
                        worker_limit=agents.worker_limit(contact), local_free=local_free, clock=self.coord_clock)
                except JobLimit:
                    return self._json(429, {"code": "REQUEST_LIMIT", "error": "too many open help requests"})
                if outcome == "session_expired":
                    return self._json(409, {"code": "SESSION_EXPIRED", "error": "session expired"})
                if outcome == "conflict":
                    return self._json(409, {"code": "CLIENT_REF_CONFLICT", "error": "clientRef already used"})
                if outcome in ("workers_busy", "local_busy"):
                    code = "WORKER_LIMIT" if outcome == "workers_busy" else "LOCAL_BUSY"
                    return self._json(409, {"code": code, "error": "capacity unavailable"})
                reservation = self.store.coordination_help_reservation(thread_id)
                if outcome == "created":
                    self.wake.set()
                return self._json(201 if outcome == "created" else 200,
                                  {"created": outcome == "created", "reservationId": reservation["id"],
                                   "job": self._job(self.store.thread(thread_id))})
        if path == "/api/v1/coordination/messages" and method == "POST":
            sender_any_repo = bool(self._coord_any_repo([session]))
            if not principal.allows("message") or not (session["repo"] or sender_any_repo):
                return self._json(403, {"error": "messaging not allowed"})
            try:
                payload = json.loads(body or b"null")
            except ValueError:
                return self._json(400, {"error": "invalid JSON"})
            if not isinstance(payload, dict) or set(payload) - {
                    "to", "body", "priority", "clientRef", "threadId", "metadata"}:
                return self._json(400, {"error": "invalid message"})
            target, message = payload.get("to"), payload.get("body")
            priority, client_ref = payload.get("priority", "normal"), payload.get("clientRef")
            thread_id = payload.get("threadId", "")
            metadata = payload.get("metadata")
            if "metadata" in payload and (
                    not isinstance(target, dict) or "sessionId" not in target
                    or not isinstance(metadata, dict) or set(metadata) != {"keyId", "signature", "sentAt", "nonce"}
                    or not isinstance(metadata["keyId"], str)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", metadata["keyId"])
                    or not isinstance(metadata["signature"], str) or not 1 <= len(metadata["signature"]) <= 88
                    or type(metadata["sentAt"]) is not int or not 0 <= metadata["sentAt"] < 2**53
                    or not isinstance(metadata["nonce"], str) or not re.fullmatch(r"[0-9a-f]{32}", metadata["nonce"])):
                return self._json(400, {"error": "invalid signature metadata"})
            try:
                message_bytes = len(message.encode("utf8")) if isinstance(message, str) else 0
            except UnicodeError:
                message_bytes = 16385
            if (not isinstance(target, dict) or set(target) not in ({"agentId"}, {"sessionId"})
                    or not isinstance(message, str) or not message.strip()
                    or message_bytes > 16384 or priority not in ("normal", "urgent")
                    or not isinstance(thread_id, str) or len(thread_id) > 128
                    or (thread_id and not thread_id.isprintable())
                    or not isinstance(client_ref, str) or not 1 <= len(client_ref) <= 128
                    or not client_ref.isprintable()):
                return self._json(400, {"error": "invalid message"})
            recipient_session, recipient_repo = None, session["repo"]
            if "agentId" in target:
                if not session["repo"]:
                    return self._json(403, {"error": "a session with no repository cannot send repository-wide mail"})
                agent_id = target["agentId"]
                other = coordination.principal(agent_id) if isinstance(agent_id, str) else None
                if other is None or not other.allows("message") or not other.may_use_repo(session["repo"]):
                    return self._json(404, {"error": "recipient unavailable"})
                recipient_key = f"p:{agent_id}:{session['repo']}"
            else:
                recipient_session = target["sessionId"]
                if not isinstance(recipient_session, str) or not re.fullmatch(r"cs-[0-9a-f]+", recipient_session):
                    return self._json(400, {"error": "invalid message"})
                visible = next((row for row in self.store.coordination_live(at=self.coord_clock())
                                if row["id"] == recipient_session), None)
                held_key = None
                offline_no_repo = False
                if (visible is None and (gone := self.store.coordination_session_by_id(recipient_session)) is not None
                        and (gone["ended_at"] or gone["expires_at"]) > self.coord_clock() - COORD_OFFLINE_SECONDS):
                    held_key = self._coord_offline_key(session, gone, sender_any_repo)
                    if held_key is None and not gone["repo"] and sender_any_repo:
                        gone_principal = coordination.principal(gone["principal_id"])
                        if (gone_principal is not None and gone_principal.allows("message")
                                and gone_principal.allows("message:any-repo")
                                and hmac.compare_digest(gone_principal.token_sha256, gone["credential_hash"])):
                            offline_no_repo = True
                    # A retried clientRef keeps the recipient its first send had, live or not.
                    first = self.store.coordination_mail_existing(principal.id, client_ref)
                    if first is not None and self.store.coordination_mail_recipient(first) != held_key:
                        held_key = None
                if held_key is not None:
                    # Offline: held for whichever session of that agent next runs in that repository.
                    recipient_session, recipient_repo, recipient_key = None, None, held_key
                else:
                    if visible is not None and sender_any_repo and self._coord_any_repo([visible]):
                        recipient_repo = None  # between the owner's own sessions: any repository, or none
                    elif visible is not None and (not session["repo"] or visible["repo"] != session["repo"]):
                        visible = None
                    other = coordination.principal(visible["principal_id"]) if visible else None
                    if (other is None or not other.allows("message")
                            or not (recipient_repo is None or other.may_use_repo(session["repo"]))
                            or not hmac.compare_digest(other.token_sha256, visible["credential_hash"])):
                        if self.store.coordination_mail_existing(principal.id, client_ref) is None:
                            err = ("recipient offline with no repository; cannot hold mail"
                                   if offline_no_repo else "recipient unavailable")
                            return self._json(404, {"error": err})
                    recipient_key = f"s:{recipient_session}"
            outcome, message_id = self.store.coordination_mail_send(
                session, recipient_key, message, priority, client_ref, thread_id, clock=self.coord_clock,
                recipient_session=recipient_session, recipient_repo=recipient_repo, metadata=metadata)
            if outcome in ("expired", "unavailable"):
                return self._json(409 if outcome == "expired" else 404,
                                  {"error": "session expired" if outcome == "expired" else "recipient unavailable"})
            if outcome == "quota":
                return self._json(429, {"error": "mailbox quota exceeded"})
            if outcome == "conflict":
                return self._json(409, {"error": "clientRef already used"})
            reply = {"messageId": message_id, "created": outcome == "created"}
            if recipient_key.startswith("p:") and "sessionId" in target:
                reply["held"] = True  # the session is offline; its agent's next session reads it
            return self._json(201 if outcome == "created" else 200, reply)
        if path == "/api/v1/coordination/inbox" and method == "GET":
            if not principal.allows("message"):
                return self._json(403, {"error": "messaging not allowed"})
            after = None
            if query and "after" in query:
                raw_after = query["after"][0]
                if not raw_after.isdecimal() or len(raw_after) > 19 or int(raw_after) > 2**63 - 1:
                    return self._json(400, {"error": "invalid cursor"})
                after = int(raw_after)
            keys = (f"s:{session['id']}", f"p:{principal.id}:{session['repo']}") if session["repo"] else (f"s:{session['id']}",)
            rows = self.store.coordination_mail_inbox(session, keys, clock=self.coord_clock, after=after,
                                                      any_repo=bool(self._coord_any_repo([session])))
            if rows is None:
                return self._json(409, {"error": "session expired"})
            messages = [
                {"messageId": row["id"], "eventSeq": row["event_seq"], "from": {
                    # Vapula's own notices (approvals.NOTICE_SENDER) have no sender session.
                    "agentId": row["sender_principal"], "sessionId": row["sender_session"] or None},
                 "repository": row["repo"] or None, "body": row["body"], "priority": row["priority"],
                 "threadId": row["thread_id"] or None,
                 "state": row["state"], "createdAt": row["created_at"], "expiresAt": row["expires_at"],
                 **({"metadata": json.loads(row["metadata_json"])} if row["metadata_json"] else {})}
                for row in rows if row["body"] is not None]
            return self._json(200, {"messages": messages,
                                    "nextCursor": max((row["event_seq"] for row in rows), default=after or 0)})
        match = re.fullmatch(r"/api/v1/coordination/messages/(cm-[0-9a-f]+)/ack", path)
        if method == "POST" and match:
            if not principal.allows("message"):
                return self._json(403, {"error": "messaging not allowed"})
            try:
                payload = json.loads(body or b"null")
            except ValueError:
                return self._json(400, {"error": "invalid JSON"})
            if not isinstance(payload, dict) or payload.get("state") not in ("surfaced", "read"):
                return self._json(400, {"error": "state must be surfaced or read"})
            keys = (f"s:{session['id']}", f"p:{principal.id}:{session['repo']}") if session["repo"] else (f"s:{session['id']}",)
            result = self.store.coordination_mail_ack(session, keys, match.group(1), payload["state"],
                                                      clock=self.coord_clock,
                                                      any_repo=bool(self._coord_any_repo([session])))
            if result == "expired":
                return self._json(409, {"error": "session expired"})
            return self._json(200, result) if result else self._json(404, {"error": "message unavailable"})
        if method == "GET" and path == "/api/v1/coordination/agents":
            if not principal.allows("discover"):
                return self._json(403, {"error": "discovery not allowed"})
            rows = self.store.coordination_live(at=self.coord_clock())
            # The owner's own sessions also see each other in every repository, or with none.
            any_repo = self._coord_any_repo(rows) if session["id"] in self._coord_any_repo([session]) else set()
            visible = [row for row in rows if row["id"] in any_repo or (
                       row["repo"] and principal.may_use_repo(row["repo"])
                       and (other := coordination.principal(row["principal_id"])) is not None
                       and other.may_use_repo(row["repo"])
                       and hmac.compare_digest(other.token_sha256, row["credential_hash"]))]

            def mailable(row):  # what POST /messages would accept as an exact-session recipient
                other = coordination.principal(row["principal_id"])
                return principal.allows("message") and (row["id"] in any_repo or bool(
                    session["repo"] and row["repo"] == session["repo"] and other.allows("message")))
            listed = [{**self._coord_public(row), "mailable": mailable(row)} for row in visible]
            if query and query.get("recent", [""])[0] == "1" and principal.allows("message"):
                # vap-z4yi: sessions gone offline lately that mail can still be held for, newest first.
                at = self.coord_clock()
                sender_any_repo = bool(self._coord_any_repo([session]))
                live_ids = {row["id"] for row in rows}
                offline = [row for row in self.store.coordination_offline(at=at, since=at - COORD_OFFLINE_SECONDS)
                           if row["id"] not in live_ids and self._coord_offline_key(session, row, sender_any_repo)]
                listed += [{**self._coord_public(row), "mailable": True, "online": False,
                            "offlineSince": row["ended_at"] or row["expires_at"]} for row in offline[:200]]
            return self._json(200, listed)
        match = re.fullmatch(r"/api/v1/coordination/sessions/(cs-[0-9a-f]+)/heartbeat", path)
        if method == "POST" and match:
            if match.group(1) != session["id"]:
                return self._json(404, {"error": "session not found"})
            try:
                payload = json.loads(body or b"null")
            except ValueError:
                return self._json(400, {"error": "invalid JSON"})
            if not isinstance(payload, dict):
                return self._json(400, {"error": "body must be an object"})
            status, bead_id = payload.get("status"), payload.get("beadId")
            bad_status = "status" in payload and (not isinstance(status, str) or status not in {
                "idle", "working", "blocked", "awaiting_reply"})
            bad_bead = "beadId" in payload and (not isinstance(bead_id, str) or len(bead_id) > 128
                                                or not bead_id.isprintable())
            if bad_status or bad_bead:
                return self._json(400, {"error": "invalid status or beadId"})
            model = None  # Optional: a session whose model changed mid-session (Claude Code /model) reports it.
            if "model" in payload:
                model = self._coord_model(payload["model"]) if isinstance(payload["model"], dict) else None
                if model is None:
                    return self._json(400, {"error": "invalid model"})
            repo = None
            if "repository" in payload:
                requested_repo = payload["repository"]
                if requested_repo == session["repo"]:
                    repo = session["repo"]
                else:
                    repo, error = self._coord_repo(requested_repo, principal)
                    if error:
                        return error
            ok = self.store.coordination_heartbeat(session["id"], hashlib.sha256(token.encode()).hexdigest(),
                                                   session["generation"], status, repo, bead_id,
                                                   clock=self.coord_clock, lease=coordination.lease_seconds,
                                                   model=model)
            if not ok:
                return self._json(409, {"error": "session expired"})
            reply = {"ok": True}
            if principal.allows("message"):
                # What GET /inbox would now return, in brief: a watcher reads the inbox only when it changes.
                current = {**session, "repo": session["repo"] if repo is None else repo}
                mail_keys = ((f"s:{session['id']}", f"p:{principal.id}:{current['repo']}")
                             if current["repo"] else (f"s:{session['id']}",))
                reply["mail"] = self.store.coordination_mail_summary(
                    mail_keys, current["repo"],
                    any_repo=bool(self._coord_any_repo([current])))
            return self._json(200, reply)
        match = re.fullmatch(r"/api/v1/coordination/sessions/(cs-[0-9a-f]+)", path)
        if method == "DELETE" and match:
            if match.group(1) != session["id"]:
                return self._json(404, {"error": "session not found"})
            ok = self.store.coordination_disconnect(session["id"], hashlib.sha256(token.encode()).hexdigest(),
                                                    clock=self.coord_clock)
            return self._json(200 if ok else 409, {"ok": ok} if ok else {"error": "session expired"})
        return self._json(404, {"error": "not found"})

    def precheck(self, method, path, headers):
        """The refusal for a request that needs no body to be refused, else None.

        serve() asks before it reads the avatar upload's larger body, so a caller
        who is not logged in (or names no agent) cannot make the server read it.
        """
        url = urlsplit(path)
        if method == "POST" and url.path == APPROVAL_IMAGE_UPLOAD:
            # An agent's picture for the owner: the same checks _coord_api makes, before the body.
            if not self.cfg.coordination.enabled:
                return self._json(404, {"error": "not found"})
            h = {k.lower(): v for k, v in headers.items()}
            if (h.get("content-type") or "").lower() != "image/png":
                return self._json(415, {"error": "Content-Type must be image/png"})
            session, principal = self._coord_session(self._coord_bearer(headers))
            if session is None:
                return self.unauthorized()
            if not principal.allows("message"):
                return self._json(403, {"error": "asking the owner not allowed"})
            return None
        if method != "POST" or not AVATAR_UPLOAD.fullmatch(url.path):
            return None
        denied = self._csrf(headers)
        if denied:
            return denied
        if not self.authed(headers):
            return self._json(401, {"error": "login required"})
        if fleet_settings.current(self.settings_path).agent(url.path.split("/")[3]) is None:
            return self._json(404, {"error": "no such agent"})
        return None

    def _csrf(self, headers, login=False):
        """Reject cross-site simple POSTs: JSON content type and same-origin."""
        h = {k.lower(): v for k, v in headers.items()}
        origin = h.get("origin")
        expected = self.public_origin if self.exposure == "proxy" else f"http://{h.get('host') or ''}"
        if origin and origin != expected:
            return self._json(403, {"error": "cross-origin request refused"})
        if not login and not (h.get("content-type") or "").lower().startswith("application/json"):
            return self._json(415, {"error": "Content-Type must be application/json"})
        return None

    def _login(self, body):
        try:
            password = json.loads(body or b"{}").get("password") or ""
        except (ValueError, AttributeError):
            password = ""
        if not isinstance(password, str):
            password = ""  # a non-string is simply a wrong password
        with self.login_lock:
            ok = config.check_password(self.cfg.password_scrypt, password)
            if not ok:
                time.sleep(1)  # slow down guessing
        if not ok:
            return self._json(401, {"error": "wrong password"})
        token = secrets.token_urlsafe(32)
        self.sessions.add(token)
        return self._json(200, {"ok": True}, {
            "Set-Cookie": f"{COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/"
                          + ("; Secure" if self.exposure == "proxy" else "")})

    def _contacts(self, payload=None, query=None):
        self.frontier_models.warm()  # labels read the cache only; this fills it for the next call
        return self._json(200, [{"id": c.id, "name": c.name, "tier": c.tier, "provider": c.provider,
                                 "modes": list(c.modes), "handle": c.handle or c.id,
                                 "avatar": f"/avatars/{c.avatar}" if c.avatar else "",
                                 "engine": c.engine, "archived": c.archived,
                                 "fallback_model": c.fallback_model, "engine_model": c.engine_model,
                                 "past_usage_gate": c.past_gate}
                                for c in self.cfg.all_contacts])

    def _track_record_owner(self, payload=None, query=None):
        """The job API's track-record summary, for the Settings page (vap-ec0r.6)."""
        return self._json(200, self.store.track_record())

    def _alerts(self, payload=None, query=None):
        """Controller alerts, newest first, each linked to its ticket thread when one is named."""
        result = []
        for alert in reversed(view_registry.alerts()):
            item = {**alert, "repo": None, "issue": None, "thread": None, "contact": None}
            match = TICKET_REF.search(alert["text"])
            if match:
                item["repo"], item["issue"] = match.group(1), int(match.group(2))
                try:
                    row = self.store.ticket_for(item["repo"], item["issue"])
                except Exception as exc:  # noqa: BLE001 - still surface alerts when SQLite is degraded
                    if not is_storage_full(exc):
                        raise
                    row = None
                if row is not None:
                    item["thread"] = row["id"]
                    item["contact"] = tickets.ticket_contact(row, self.cfg.all_contacts)
            result.append(item)
        return self._json(200, result)

    def _dismiss_alert(self, payload=None, query=None):
        payload = payload if isinstance(payload, dict) else {}
        if payload.get("all") is True:
            view_registry.clear_alerts()
            return self._json(200, {"ok": True})
        text, at = payload.get("text"), payload.get("time")
        if not isinstance(text, str) or not isinstance(at, str):
            return self._json(400, {"error": "text and time must be strings"})
        if not view_registry.dismiss_alert(text, at):
            return self._json(404, {"error": "no such alert"})
        return self._json(200, {"ok": True})

    def _maintenance_repos(self, payload=None, query=None):
        return self._json(200, {"repos": maintenance_view.list_repos(),
                                "gitea_url": self.gitea_url.rstrip("/")})

    def _maintenance_preview(self, payload=None, query=None):
        values = (query or {}).get("repo") or []
        repo = values[0].strip() if len(values) == 1 else ""
        if not config.REPO.fullmatch(repo):
            raise BadInput("repo", "Enter a repository as owner/name.")
        try:
            checked = maintenance_repos.preview(self.engine.git, repo,
                                                 excluded_org=self.cfg.new_repo_org)
        except maintenance_repos.EnrollmentError as exc:
            raise BadInput("repo", str(exc)) from None
        except GiteaError:
            return self._json(502, {"error": "Could not check the repository in Gitea."})
        return self._json(200, {key: checked[key] for key in (
            "repo", "default_branch", "ecosystem", "ecosystems_available", "verify_command",
            "upstream", "enrolled")})

    def _maintenance_enroll(self, payload=None, query=None):
        if not isinstance(payload, dict) or not isinstance(payload.get("repo"), str):
            raise BadInput("repo", "Enter a repository as owner/name.")
        repo = payload["repo"].strip()
        if not config.REPO.fullmatch(repo):
            raise BadInput("repo", "Enter a repository as owner/name.")
        try:
            pull = maintenance_repos.enroll(self.engine.git, repo, payload.get("settings"),
                                             excluded_org=self.cfg.new_repo_org)
        except maintenance_repos.EnrollmentError as exc:
            raise BadInput("repo", str(exc)) from None
        except GiteaError:
            return self._json(502, {"error": "Could not open the enrollment PR in Gitea. Try again."})
        return self._json(201, {"repo": repo, "pr_number": pull["number"],
                                "pr_url": pull.get("html_url", "")})

    def _maintenance_issues(self, owner, name, payload=None, query=None):
        repo = f"{owner}/{name}"
        if repo not in maintenance_view.list_repos():
            return self._json(404, {"error": "repository is not maintained"})
        try:
            issues = maintenance_repos.open_issues(self.engine.git, repo)
        except maintenance_repos.EnrollmentError as exc:
            return self._json(422, {"error": str(exc)})
        except GiteaError:
            return self._json(502, {"error": "Could not read maintenance issues from Gitea."})
        return self._json(200, {"issues": issues})

    def _maintenance_unenroll(self, owner, name, payload=None, query=None):
        repo = f"{owner}/{name}"
        try:
            pull = maintenance_repos.unenroll(self.engine.git, repo,
                                               excluded_org=self.cfg.new_repo_org)
        except maintenance_repos.EnrollmentError as exc:
            raise BadInput("repo", str(exc)) from None
        except GiteaError:
            return self._json(502, {"error": "Could not open the unenrollment PR in Gitea. Try again."})
        return self._json(200, {"repo": repo, "pr_number": pull["number"],
                                "pr_url": pull.get("html_url", "")})

    def _maintenance_remove(self, owner, name, payload=None, query=None):
        """Remove a repository entry from the Maintained repos list (vap-tg5h)."""
        repo = f"{owner}/{name}"
        if not maintenance_view.remove(repo):
            return self._json(404, {"error": "repository is not in the maintained list"})
        return self._json(200, {"ok": True, "repo": repo})

    def _threads(self, contact_id, payload=None, query=None):
        contact = self.cfg.contact(contact_id)
        if contact is None:
            return self._json(404, {"error": "no such contact"})
        rows = self.store.threads_for(contact_id, tickets.ticket_tiers(contact), ticket_siblings=True)
        return self._json(200, [{**public_thread(r), "beads": [
            {key: bead[key] for key in ("seq", "title", "state", "note")}
            for bead in self.store.plan(r["id"], r.get("followups", 0))
        ]} for r in rows])

    def _create(self, contact_id, payload=None, query=None):
        past_gate = self._past_gate_input(payload)
        goal = self._goal_input(payload, past_gate)
        checked = self._direct_task(contact_id, payload)
        if not isinstance(checked[1], str):
            return checked  # an error response
        repo, instruction = checked
        tid = self.store.create_direct(contact_id, repo, instruction, past_gate=past_gate, goal=goal)
        self.wake.set()
        return self._json(201, public_thread(self.store.thread(tid)))

    def _set_usage_gate(self, thread_id, payload=None, query=None):
        """Change a direct job's "allowed past the usage gate" override from its page."""
        with self.engine.lock:
            row = self.store.thread(thread_id)
            if row is None or row["kind"] != "direct":
                return self._json(404, {"error": "no such direct thread"})
            payload = payload if isinstance(payload, dict) else {}
            if "past_usage_gate" not in payload:
                raise BadInput("past_usage_gate", "past_usage_gate is required.")
            value = self._past_gate_input(payload)
            if row.get("goal_json") and value != "off":
                raise BadInput("past_usage_gate", "A goal job never runs past the usage gate.")
            self.store.set_past_gate(thread_id, value)
        self.wake.set()
        return self._json(200, self._thread_data(self.store.thread(thread_id)))

    # -- team jobs (chats start from a contact; team jobs from these routes)
    def _project_repo(self, payload=None, query=None):
        """One repository's epics and beads on the shared beads server, for the Projects page.

        A repository the page cannot show still answers 200 with a state and the
        enrollment steps, never an empty view: "no-config" (.fleet.json names no beads
        database), "not-enrolled" (the database is not on the server) or "unavailable".
        """
        values = (query or {}).get("repo") or []
        repo = values[0].strip() if len(values) == 1 else ""
        if not config.REPO.fullmatch(repo):
            raise BadInput("repo", "Enter a repository as owner/name.")
        try:
            settings = self.engine.git.settings(repo)
        except GiteaError:
            return self._json(502, {"error": "Could not read the repository's .fleet.json from Gitea."})
        database = project.beads_database(settings) if isinstance(settings, dict) else None
        reply = {"repo": repo, "database": database, "state": "no-config", "view": None,
                 "enroll": projects.enroll_hint(repo, database)}
        if not database:
            return self._json(200, reply)
        try:
            rows = self.project_beads.rows(database)
            links = projects.ticket_links(self.store.ticket_threads(repo), self.cfg.all_contacts)
            view = projects.repo_view(rows, links)
            view["pending_approval"] = projects.standalone_pending(rows, *self._plan_owners(repo))
        except server_beads.NotEnrolled:
            return self._json(200, {**reply, "state": "not-enrolled"})
        except Exception as exc:  # noqa: BLE001 - an outage is shown as one, never as no beads
            print(f"vapula: project view of {repo} failed ({exc})", file=sys.stderr)
            return self._json(200, {**reply, "state": "unavailable"})
        view["integration_pull"] = self._integration_pull(repo, settings)
        return self._json(200, {**reply, "state": "ok", "view": view})

    def _integration_pull(self, repo, settings):
        """The open integration -> default-branch pull request the epic headers link (vap-iriw),
        or None. A Gitea failure only leaves the link out."""
        try:
            found = self.engine.git.open_review_pull(repo, settings.get("integration_branch"))
        except Exception as exc:  # noqa: BLE001 - the page still shows the beads
            print(f"vapula: integration pull request of {repo} not read ({exc})", file=sys.stderr)
            return None
        return found if isinstance(found, dict) else None

    def _plan_owners(self, repo):
        """(bead ids, project ids) of *repo*'s projects not released: the beads their planning
        chats own, which the standalone plan:pending list leaves to the project's own approval."""
        rows = [row for row in self.store.projects(repo) if row["state"] != "released"]
        return {bead for row in rows for bead in row["plan_beads"].values()}, {row["id"] for row in rows}

    PENDING_BEAD = re.compile(r"[A-Za-z][A-Za-z0-9_-]*-[A-Za-z0-9.]+")

    def _pending_bead(self, action, payload=None, query=None):
        """Approve (plan:pending off: the fleet may take it) or dismiss (closed "dismissed by
        owner") a plan:pending bead no planning chat owns, such as a review theme (vap-acjf).
        Owner session only. 409 when it is not one; 502 with the error when bd fails."""
        body = payload if isinstance(payload, dict) else {}
        repo = body.get("repo").strip() if isinstance(body.get("repo"), str) else ""
        if not config.REPO.fullmatch(repo):
            raise BadInput("repo", "Enter a repository as owner/name.")
        bead = body.get("bead")
        if not isinstance(bead, str) or not self.PENDING_BEAD.fullmatch(bead):
            raise BadInput("bead", "bead must be a bead id.")
        database, failed = self._project_database(repo)
        if failed:
            return failed
        owned, live = self._plan_owners(repo)
        state, message = projects.release_pending(database, bead, dismiss=action == "dismiss", owned=owned, live=live)
        self.project_beads.forget(database)
        if state == "refused":
            return self._json(409, {"error": message})
        if state == "failed":
            print(f"vapula: {action} of {bead} in {database} failed ({message})", file=sys.stderr)
            return self._json(502, {"error": message})
        return self._json(200, {"bead": bead, "state": "approved" if action == "approve" else "dismissed"})

    # -- projects from existing epics (vap-a2dx.6 slice C); owner routes only
    def _project_database(self, repo):
        """The beads database .fleet.json names for *repo*; BadInput when none, or a 502 reply."""
        try:
            settings = self.engine.git.settings(repo)
        except GiteaError:
            return None, self._json(502, {"error": "Could not read the repository's .fleet.json from Gitea."})
        database = project.beads_database(settings) if isinstance(settings, dict) else None
        if not database:
            raise BadInput("repo", f"{repo}'s .fleet.json names no beads database; enroll it first.")
        return database, None

    def _project_run(self, row):
        """(beads state, the project's narrowed view or None) from the cached database read."""
        if not row["database"]:
            return "unassigned", None
        try:
            rows = self.project_beads.rows(row["database"])
            links = projects.ticket_links(self.store.ticket_threads(row["repo"]), self.cfg.all_contacts)
            return "ok", projects.project_view(projects.repo_view(rows, links), row["epics"])
        except server_beads.NotEnrolled:
            return "not-enrolled", None
        except Exception as exc:  # noqa: BLE001 - an outage is shown as one
            print(f"vapula: project {row['id']} read failed ({exc})", file=sys.stderr)
            return "unavailable", None

    def _project_reply(self, row, view=None):
        """*row* as the page shows it: writing says a label write is queued or running; a
        planned project's chat is its planning thread's state and messages, oldest first.

        With the project's *view*, a project whose every epic is closed reads lifecycle_stage
        "checking_results" until the owner accepts it (vap-r1nq). Its stored state stays
        "active": that is the owner's record that it was started and not released, which the
        release, hand-off and label routes and the epic hold all go by. Nothing is stored for
        a finished project, so no scan or label write can reopen it."""
        with self._project_guard:
            reply = {**row, "writing": row["id"] in self.project_writes}
        if view is not None and view.get("complete") and not row.get("accepted_at") and row.get("state") == "active":
            reply["lifecycle_stage"] = "checking_results"
        reply["scan"] = self.scan_trigger.status() if self.scan_trigger is not None else ""
        reply["planning"] = self._planning_chat(row) if row["planning_thread"] else None
        reply["usage_budget"] = self.store.project_usage_summary(row["id"])
        return reply

    def _planning_chat(self, row):
        thread = self.store.thread(row["planning_thread"])
        if thread is None:
            return None
        # By turn: a turn's owner messages, then its reply; messages no turn has read yet come last.
        said = []
        for m in self.store.messages(thread["id"]):
            attempt = self.store.attempt(m["attempt_id"]) if m["attempt_id"] is not None else None
            turn = attempt["series"] + 1 if attempt else math.inf
            said.append(((turn, 0, m["created_at"]), {"role": "owner", "text": m["text"], "at": m["created_at"]}))
        said += [((reply["turn"], 1, reply["at"]), {"role": "planner", **reply}) for reply in row["plan_replies"]]
        return {"thread_id": thread["id"], "state": thread["state"], "reason": thread["reason"],
                "resume_at": thread["resume_at"], "messages": [m for _, m in sorted(said, key=lambda x: x[0])]}

    def _projects(self, payload=None, query=None):
        values = (query or {}).get("repo") or []
        repo = values[0].strip() if len(values) == 1 else None
        if repo is not None and not config.REPO.fullmatch(repo):
            raise BadInput("repo", "Enter a repository as owner/name.")
        listed = []
        for row in self.store.projects(repo):
            _, view = self._project_run(row)
            listed.append({**self._project_reply(row, view), "run": None if view is None else {
                "state": view["state"], "usage_wait_until": view["usage_wait_until"],
                "needs_owner": len(view["needs_owner"])}})
        return self._json(200, {"projects": listed})

    def _project(self, project_id, payload=None, query=None):
        row = self.store.project(project_id)
        if row is None:
            return self._json(404, {"error": "no such project"})
        state, view = self._project_run(row)
        return self._json(200, {"project": self._project_reply(row, view), "state": state, "view": view})

    def _project_lock(self, project_id):
        with self._project_guard:
            return self._project_locks.setdefault(project_id, threading.Lock())

    def _queue_project_labels(self, project_id):
        """Write the project's labels in the background: what its stored choices say now.

        At most one write per project is queued or running: a change while one is queued
        needs nothing more (it reads the project when it starts), and a change while one
        runs makes it go once more. Each write holds the project's lock while it reads the
        project, writes the labels and records the outcome. A write whose project changed
        meanwhile records nothing but its labels; the next pass records. A crash leaves
        labels "pending", shown with a retry.
        """
        with self._project_guard:
            if project_id in self.project_writes:
                if self.project_writes[project_id] == "running":
                    self.project_writes[project_id] = "again"
                return
            self.project_writes[project_id] = "queued"
        lock = self._project_lock(project_id)

        def work():
            while True:
                with self._project_guard:
                    self.project_writes[project_id] = "running"
                written = False
                try:
                    with lock:
                        self._write_project_labels(project_id)
                    written = True
                except Exception as exc:  # noqa: BLE001 - labels stay pending and the page offers a retry
                    print(f"vapula: project {project_id}: label write failed ({exc})", file=sys.stderr)
                with self._project_guard:
                    done = self.project_writes.get(project_id) != "again"
                    if done:
                        self.project_writes.pop(project_id, None)
                if done:
                    # The labels say who runs the work now: scan at once, not at the next timer pass.
                    if written:
                        self._request_scan(f"project {project_id} labels written")
                    return

        try:
            self.run_project_write(work)
        except Exception as exc:  # noqa: BLE001 - no thread: labels stay pending, shown with a retry
            with self._project_guard:
                self.project_writes.pop(project_id, None)
            print(f"vapula: project {project_id}: label write not started ({exc})", file=sys.stderr)

    def _request_scan(self, why):
        """Start the fleet's scan now (vap-4l0m); never fails the caller."""
        if self.scan_trigger is None:
            return
        try:
            self.scan_trigger.request(why)
        except Exception as exc:  # noqa: BLE001 - the timer still scans
            print(f"vapula: scan request failed ({exc})", file=sys.stderr)

    def _write_project_labels(self, project_id):
        row = self.store.project(project_id)
        if row is None or row["state"] in ("released", "awaiting-approval", "planning"):
            return
        if row["state"] == "creating":
            self._write_plan_beads(row)
            return
        if row["state"] == "releasing" and row["source"] in self.store.PLAN_SOURCES and (
                not row["approved"] or row["plan_pending"]):
            # Planned and never approved, or approved but released before its pins landed: the
            # fleet never ran it. Its beads (recorded or found by external ref) are closed, not
            # left pending forever.
            dropped = projects.drop_plan_beads(row["database"], project_id, row["plan_beads"])
            self.store.record_plan_dropped(project_id, dropped["kept"])
            result = {"failed": dropped["failed"], "wrote": {}}
            for kept in dropped["kept"]:
                print(f"vapula: project {project_id}: {kept['id']} left open ({kept['why']})", file=sys.stderr)
        elif row["state"] == "releasing":
            # Held first: a bead loses its pin only once the fleet will no longer claim it.
            self.project_beads.forget(row["database"])
            view = projects.repo_view(self.project_beads.rows(row["database"]))
            failed = projects.hold_beads(row["database"], projects.hold_targets(
                view, row["epics"], row["agent"], previous=row["previous_agents"], bead_pins=row["bead_pins"]))
            if not failed:
                # The owner's per-bead pins made through the project come off with the project's own.
                failed = projects.unpin_beads(row["database"], row["bead_pins"])
                if not failed:
                    self.store.record_project_bead_pins_cleared(project_id, list(row["bead_pins"]))
            if failed:
                result = {"failed": failed, "wrote": {}}
            else:
                result = projects.remove_labels(row["database"], row["epics"], row["agent"], row["epic_labels"])
        else:
            result = projects.apply_labels(row["database"], row["epics"], row["agent"], row["past_gate"],
                                           row["epic_labels"])
            if row["unhold_pending"] and not result["failed"]:
                # A start or hand-off gives the held work under its epics back to the fleet, once.
                self.project_beads.forget(row["database"])
                unheld = projects.held_under(projects.repo_view(self.project_beads.rows(row["database"])),
                                             row["epics"])
                result["failed"] = projects.unhold_beads(row["database"], unheld)
                if not result["failed"]:
                    self.store.record_project_unheld(project_id, unheld)
            if row["plan_pending"] and not result["failed"]:
                # An approved plan: its pins are on, so plan:pending comes off and the fleet takes it.
                result["failed"] = projects.clear_plan_pending(row["database"], sorted(set(row["plan_beads"].values())))
                if not result["failed"]:
                    self.store.record_plan_pending_cleared(project_id)
        # What reached the epics is recorded whatever changed since: a cancel takes off only that.
        self.store.record_project_epic_labels(project_id, result["wrote"])
        self.store.set_project_labels(project_id, result["failed"], wrote=(row["state"], row["past_gate"], row["agent"]))
        self.project_beads.forget(row["database"])
        for replaced in result.get("replaced", []):
            print(f"vapula: project {project_id}: {replaced['epic']} taken over from agent {replaced['agent']}",
                  file=sys.stderr)
        for failure in result["failed"]:
            print(f"vapula: project {project_id}: labels on {failure['epic']} not written ({failure['error']})",
                  file=sys.stderr)

    def _write_plan_beads(self, row):
        """Write a creating project's breakdown as beads (projects.write_breakdown) and record
        it: a partial write stays creating with its failures, for a retry; a whole one waits
        for approval, or without approval goes on at once to its pins."""
        project_id = row["id"]
        self.project_beads.forget(row["database"])
        result = projects.write_breakdown(row["database"], project_id, row["breakdown"], row["plan_beads"],
                                          pending=True)
        self.project_beads.forget(row["database"])
        recorded = self.store.record_plan_beads(project_id, result, epics=result["epics"])
        for kept in result["kept"]:
            print(f"vapula: project {project_id}: {kept['id']} not closed ({kept['why']})", file=sys.stderr)
        for failure in result["failed"]:
            print(f"vapula: project {project_id}: bead {failure['epic']} not written ({failure['error']})",
                  file=sys.stderr)
        if recorded and not result["failed"] and self.store.project(project_id)["state"] == "active":
            self._queue_project_labels(project_id)  # no approval asked: the pins follow in this write's next pass

    def _create_project_beads(self, project_id, payload=None, query=None):
        """Write the planned breakdown as beads (vap-a2dx.6 E2), in the background: the planning
        chat must be idle and its breakdown have epics. Each bead is labelled plan:pending until
        its pins are on, so no agent claims it first."""
        row = self.store.project(project_id)
        if row is None:
            return self._json(404, {"error": "no such project"})
        if row["state"] != "planning":
            return self._json(409, {"error": "Only a project that is being planned can create its beads."})
        thread = self.store.thread(row["planning_thread"]) if row["planning_thread"] else None
        if thread is not None and thread["state"] in ("queued", "planning", "usage-wait"):
            return self._json(409, {"error": "The planner is still working on the breakdown; wait for its reply."})
        breakdown = row["breakdown"]
        if not breakdown or not breakdown.get("epics"):
            raise BadInput("breakdown", "There is no breakdown with epics to create yet.")
        if not self.store.start_creating(project_id):
            return self._json(409, {"error": "This project is no longer being planned."})
        self._queue_project_labels(project_id)
        return self._json(202, {"project": self._project_reply(self.store.project(project_id))})

    def _approve_project(self, project_id, payload=None, query=None):
        """The owner approves the created plan: its epics are pinned to the project's agent,
        then plan:pending comes off every bead and the fleet takes the work."""
        row = self.store.project(project_id)
        if row is None:
            return self._json(404, {"error": "no such project"})
        if not self.store.approve_project(project_id):
            return self._json(409, {"error": "Only a plan awaiting approval can be approved."})
        self._queue_project_labels(project_id)
        return self._json(200, {"project": self._project_reply(self.store.project(project_id))})

    def _revise_project(self, project_id, payload=None, query=None):
        """Back to the planning chat from a plan awaiting approval (or a create that failed part
        way), with the owner's message when given. The next create reconciles the beads."""
        row = self.store.project(project_id)
        if row is None:
            return self._json(404, {"error": "no such project"})
        text = payload.get("text") if isinstance(payload, dict) else None
        if text is not None and not isinstance(text, str):
            raise BadInput("text", "text must be a string.")
        if not self.store.revise_project(project_id):
            return self._json(409, {"error": "Only a plan awaiting approval can be revised."})
        if text and text.strip() and row["planning_thread"]:
            try:
                self.engine.post_message(row["planning_thread"], text)
            except (KeyError, PermissionError, ValueError) as exc:
                print(f"vapula: project {project_id}: revision message not posted ({exc})", file=sys.stderr)
            self.wake.set()
        return self._json(200, {"project": self._project_reply(self.store.project(project_id))})

    def _handoff_usage(self, settings, agent, past_gate):
        """Current usage, gate and any over-gate warning for a handoff plan."""
        cap = getattr(self.engine, "capacity", None)
        if not isinstance(cap, capacity.Capacity):
            return None, None
        contact = agents.job_contact(agents.contact(agent), past_gate)
        alternatives = [agents.contact(other) for other in settings.active() if other.id != agent.id]
        return cap.plan_usage(contact, fleet_threshold=settings.fleet.usage_threshold, alternatives=alternatives)

    def _handoff_ci(self, repo):
        """(CI info, warning or None) for a handoff plan: the scanner's pre-launch CI check.

        The scanner fails every ready bead of a repository whose integration branch has no
        usable workflow (vap-rvoz), so the plan says so before anything is started. A Gitea
        outage is reported as unchecked, never as a problem.
        """
        try:
            settings = self.engine.git.settings(repo)
            branch = settings.get("integration_branch") if isinstance(settings, dict) else None
            if not isinstance(branch, str) or not branch:
                return {"checked": False, "branch": None}, None
            problem = self.engine.git.ci_workflow_problem(repo, branch)
        except Exception as exc:  # noqa: BLE001 - an outage never blocks a plan
            print(f"vapula: handoff CI check for {repo} failed ({exc})", file=sys.stderr)
            return {"checked": False, "branch": None}, None
        if not isinstance(problem, str) or not problem:
            return {"checked": True, "branch": branch, "problem": None}, None
        return ({"checked": True, "branch": branch, "problem": problem},
                f"{problem}. The scanner will mark every bead of this project failed before any "
                f"worker runs; add or fix the workflow on {branch} first.")

    SERIAL_LIMIT = 20  # shared files a plan lists; serial_more counts the rest

    def _start_project(self, payload=None, query=None, *, plan_only=False):
        """Start a project from a repository's existing epics: pin them to one agent.

        With *plan_only* (the job MCP's handoff_project before confirm, vap-uxa7) every check
        runs and nothing is stored or written: 200 with the plan, its pins taken over listed.
        epics "all" is every open epic no team holds.

        The project is stored first and its labels are written in the background, so a
        write that fails part way is recorded on it (labels "partial", with each failed
        epic) and shown, never lost; POST .../labels writes what is missing. An epic pinned
        to another agent is taken over only with replace: true; without it, 409 lists them.
        """
        body = payload if isinstance(payload, dict) else {}
        repo = body.get("repo").strip() if isinstance(body.get("repo"), str) else ""
        if not config.REPO.fullmatch(repo):
            raise BadInput("repo", "Enter a repository as owner/name.")
        past_gate = self._past_gate_input(body)
        if body.get("approval") not in (None, False):
            raise BadInput("approval", "Plan approval is for a planned breakdown; existing beads are already your plan.")
        replace = body.get("replace", False)
        if not isinstance(replace, bool):
            raise BadInput("replace", "replace must be true or false.")
        settings = fleet_settings.current(self.settings_path)
        try:
            agent = projects.check_agent(settings, body.get("agent"))
        except projects.StartRefused as exc:
            raise BadInput(exc.field, exc.message)
        database, failed = self._project_database(repo)
        if failed:
            return failed
        try:
            rows = self.project_beads.rows(database)
            view = projects.repo_view(rows)
        except server_beads.NotEnrolled:
            raise BadInput("repo", f"The beads database {database} is not on the shared beads server.")
        except Exception as exc:  # noqa: BLE001 - nothing is stored or written
            print(f"vapula: project start for {repo} could not read beads ({exc})", file=sys.stderr)
            return self._json(503, {"error": "The shared beads server could not be read; nothing was started."})
        wanted = body.get("epics")
        if wanted == "all":
            wanted = [epic["id"] for epic in view["epics"] if not epic["closed"] and not epic["team"]]
        try:
            epics = projects.check_epics(view, wanted)
        except projects.StartRefused as exc:
            raise BadInput(exc.field, exc.message)
        pins = projects.epic_pins(view, epics, agent.id)
        others = projects.other_pins(view, epics, agent.id)
        titles = {epic["id"]: epic["title"] for epic in view["epics"]}
        usage_info, usage_warning = self._handoff_usage(settings, agent, past_gate)
        ci_info, ci_warning = self._handoff_ci(repo)
        plan = {
            "repo": repo, "database": database, "agent": agent.id, "past_usage_gate": past_gate,
            "epics": [{"id": epic, "title": titles.get(epic, "")} for epic in epics],
            "takes_over": pins, "needs_replace": bool(pins and not replace), "other_pins": others,
            "usage": usage_info, "ci": ci_info,
        }
        warnings = [text for text in (usage_warning, ci_warning) if text]
        if warnings:
            plan["warning"] = " ".join(warnings)
        # Information, never a warning (vap-ifxc): siblings that share a file run one after another.
        serial = projects.serial_plan(rows, view, epics)
        plan["serial"] = serial[:self.SERIAL_LIMIT]
        if len(serial) > self.SERIAL_LIMIT:
            plan["serial_more"] = len(serial) - self.SERIAL_LIMIT
        if serial:
            plan["serial_note"] = sibling_order.serial_note(plan["serial"], len(serial))
        if plan_only:
            return self._json(200, {"plan": plan})
        if pins and not replace:
            names = ", ".join(f"{pin['epic']} ({pin['agent']})" for pin in pins)
            return self._json(409, {"error": f"Already pinned to another agent: {names}. Start again to take them over.",
                                    "field": "replace", "pins": pins, "other_pins": others})
        try:
            row = self.store.create_project(repo=repo, database=database, epics=epics, agent=agent.id,
                                            past_gate=past_gate,
                                            replace={pin["epic"]: pin["agent"] for pin in pins} if replace else None)
        except ProjectEpicTaken as exc:
            return self._json(409, {"error": str(exc), "field": "epics", "project": exc.project_id})
        self._queue_project_labels(row["id"])
        return self._json(201, {"project": self._project_reply(self.store.project(row["id"])), "replaced": pins,
                                "other_pins": others, "plan": plan})

    BRIEF_LIMIT = 20000

    def _plan_project(self, payload=None, query=None):
        """Start a project from the owner's spec or concept: a planning chat on the chosen agent
        (vap-a2dx.6 E1). Each turn runs read-only and writes a breakdown that is kept on the
        project; nothing is written to beads until the owner creates them."""
        body = payload if isinstance(payload, dict) else {}
        repo = body.get("repo").strip() if isinstance(body.get("repo"), str) else ""
        if not config.REPO.fullmatch(repo):
            raise BadInput("repo", "Enter a repository as owner/name.")
        kind = body.get("kind")
        if kind not in self.store.PLAN_SOURCES:
            raise BadInput("kind", "kind must be spec or concept.")
        text = body.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > self.BRIEF_LIMIT:
            raise BadInput("text", f"Write the {kind} in 1-{self.BRIEF_LIMIT} characters.")
        approval = body.get("approval", False)
        if not isinstance(approval, bool):
            raise BadInput("approval", "approval must be true or false.")
        past_gate = self._past_gate_input(body)
        try:
            agent = projects.check_agent(fleet_settings.current(self.settings_path), body.get("agent"))
        except projects.StartRefused as exc:
            raise BadInput(exc.field, exc.message)
        database, failed = self._project_database(repo)
        if failed:
            return failed
        row = self.store.create_planning_project(repo=repo, database=database, agent=agent.id, past_gate=past_gate,
                                                 needs_approval=approval, kind=kind, brief=text.strip())
        self.wake.set()
        return self._json(201, {"project": self._project_reply(row)})

    def _validate_project_meta(self, body, *, require_brief=False):
        """Validate additive planning/lifecycle metadata for idea and planned projects."""
        fields = {}
        for key in ("title", "brief", "why", "increment", "next_action"):
            if key in body:
                val = body[key]
                if not isinstance(val, str) or len(val) > self.BRIEF_LIMIT:
                    raise BadInput(key, f"{key} must be a string up to {self.BRIEF_LIMIT} characters.")
                fields[key] = val.strip()
        if require_brief and not fields.get("title") and not fields.get("brief"):
            raise BadInput("brief", "Provide a title or brief for the idea.")
        if "priority" in body:
            pri = body["priority"]
            if not isinstance(pri, int) or isinstance(pri, bool) or not 0 <= pri <= 4:
                raise BadInput("priority", "priority must be an integer 0..4.")
            fields["priority"] = pri
        for key in ("acceptance", "decisions"):
            if key in body:
                if not isinstance(body[key], list):
                    raise BadInput(key, f"{key} must be a list.")
                fields[key] = body[key]
        for key in ("repo_target", "evidence"):
            if key in body:
                if not isinstance(body[key], dict):
                    raise BadInput(key, f"{key} must be an object.")
                fields[key] = body[key]
        if "effort" in body:
            effort = body["effort"]
            if not isinstance(effort, dict):
                raise BadInput("effort", "effort must be an object.")
            if effort:
                unit = effort.get("unit")
                limit = effort.get("limit")
                if not isinstance(unit, str) or not unit.strip():
                    raise BadInput("effort", "effort.unit must be a non-empty string.")
                if isinstance(limit, bool) or not isinstance(limit, (int, float)) or limit <= 0:
                    raise BadInput("effort", "effort.limit must be a positive number.")
            fields["effort"] = effort
        if "repo" in body:
            repo = body["repo"].strip() if isinstance(body["repo"], str) else None
            if repo is None or (repo and not config.REPO.fullmatch(repo)):
                raise BadInput("repo", "Enter a repository as owner/name or leave it empty.")
            fields["repo"] = repo
        if "agent" in body:
            agent_id = body["agent"]
            if agent_id != "":
                try:
                    agent = projects.check_agent(fleet_settings.current(self.settings_path), agent_id)
                except projects.StartRefused as exc:
                    raise BadInput(exc.field, exc.message)
                agent_id = agent.id
            fields["agent"] = agent_id
        if "past_usage_gate" in body:
            fields["past_gate"] = self._past_gate_input(body)
        return fields

    def _create_idea_project(self, payload=None, query=None):
        """Log a durable idea-stage project before repository creation or enrollment (vap-k8y8)."""
        body = payload if isinstance(payload, dict) else {}
        fields = self._validate_project_meta(body, require_brief=True)
        client_ref = body.get("client_ref")
        if client_ref is not None and (not isinstance(client_ref, str) or len(client_ref) > 128):
            raise BadInput("client_ref", "client_ref must be a string up to 128 characters.")
        row = self.store.create_idea_project(client_ref=(client_ref or "").strip(), **fields)
        return self._json(201, {"project": self._project_reply(row)})

    def _update_project_meta(self, project_id, payload=None, query=None):
        """Update planning/lifecycle metadata on an existing non-released project."""
        row = self.store.project(project_id)
        if row is None:
            return self._json(404, {"error": "no such project"})
        if row["state"] == "released":
            return self._json(409, {"error": "Released projects cannot be modified."})
        body = payload if isinstance(payload, dict) else {}
        fields = self._validate_project_meta(body)
        if not fields:
            return self._json(200, {"project": self._project_reply(row)})
        updated = self.store.update_project_plan_meta(project_id, **fields)
        _, view = self._project_run(updated)
        return self._json(200, {"project": self._project_reply(updated, view)})

    def _accept_project(self, project_id, payload=None, query=None):
        """Record explicit operator acceptance of a project (distinct from tasks merging)."""
        row = self.store.project(project_id)
        if row is None:
            return self._json(404, {"error": "no such project"})
        if row["state"] == "released":
            return self._json(409, {"error": "Released projects cannot be accepted."})
        body = payload if isinstance(payload, dict) else {}
        note = body.get("note", "")
        if not isinstance(note, str) or len(note) > self.BRIEF_LIMIT:
            raise BadInput("note", f"note must be a string up to {self.BRIEF_LIMIT} characters.")
        evidence = body.get("evidence")
        if evidence is not None and not isinstance(evidence, dict):
            raise BadInput("evidence", "evidence must be an object.")
        updated = self.store.accept_project(project_id, note=note.strip(), evidence=evidence)
        _, view = self._project_run(updated)
        return self._json(200, {"project": self._project_reply(updated, view)})

    def _project_message(self, project_id, payload=None, query=None):
        """The owner's reply in a planning project's chat; the next turn reads it."""
        row = self.store.project(project_id)
        if row is None:
            return self._json(404, {"error": "no such project"})
        if row["state"] != "planning" or not row["planning_thread"]:
            return self._json(409, {"error": "Only a project that is still being planned has a chat."})
        text = payload.get("text") if isinstance(payload, dict) else None
        try:
            self.engine.post_message(row["planning_thread"], text if isinstance(text, str) else "")
        except KeyError:
            return self._json(404, {"error": "no such project chat"})
        except PermissionError as exc:
            return self._json(409, {"error": str(exc)})
        except ValueError as exc:
            return self._json(400, {"error": str(exc)})
        self.wake.set()
        return self._json(202, {"project": self._project_reply(self.store.project(project_id))})

    def _project_labels(self, project_id, payload=None, query=None):
        """Write the project's labels again: a retry after a partial start or change. For a
        cancelled project, take them off again."""
        row = self.store.project(project_id)
        if row is None:
            return self._json(404, {"error": "no such project"})
        if row["state"] in ("planning", "awaiting-approval"):
            return self._json(409, {"error": "This project's plan is not approved; it has no labels yet."})
        if row["state"] != "released":
            self._queue_project_labels(project_id)
        return self._json(200, {"project": self._project_reply(self.store.project(project_id))})

    def _project_usage_gate(self, project_id, payload=None, query=None):
        """Change the project's usage override (inherit, on, off) on its epics."""
        row = self.store.project(project_id)
        if row is None:
            return self._json(404, {"error": "no such project"})
        if not isinstance(payload, dict) or "past_usage_gate" not in payload:
            raise BadInput("past_usage_gate", "past_usage_gate is required.")
        if not self.store.set_project_past_gate(project_id, self._past_gate_input(payload)):
            return self._json(409, {"error": "This project is cancelled."})
        if row["state"] in ("planning", "awaiting-approval", "creating"):
            self.wake.set()  # its chat is the only thing the override reaches yet
        else:
            self._queue_project_labels(project_id)
        return self._json(200, {"project": self._project_reply(self.store.project(project_id))})

    @staticmethod
    def _budget_pct_input(payload, field, low):
        value = payload.get(field)
        if value is None or value == "":
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise BadInput(field, f"{field} must be a number between {low:g} and 100, or null.")
        value = float(value)
        if not low <= value <= 100.0:
            raise BadInput(field, f"{field} must be between {low:g} and 100.")
        return round(value, 2)

    def _project_usage_budget(self, project_id, payload=None, query=None):
        """Set or clear a project's weekly usage cap (%) and daily pace (%) (vap-fqnz)."""
        row = self.store.project(project_id)
        if row is None:
            return self._json(404, {"error": "no such project"})
        if not isinstance(payload, dict):
            raise BadInput("weekly_budget_pct", "payload must be an object.")
        weekly = self._budget_pct_input(payload, "weekly_budget_pct", 1.0) if "weekly_budget_pct" in payload else row["weekly_budget_pct"]
        daily = self._budget_pct_input(payload, "daily_pace_pct", 0.1) if "daily_pace_pct" in payload else row["daily_pace_pct"]
        if weekly is not None and daily is not None and daily > weekly:
            raise BadInput("daily_pace_pct", "Daily pace cannot exceed the weekly budget.")
        if not self.store.set_project_usage_budget(project_id, weekly_budget_pct=weekly, daily_pace_pct=daily):
            return self._json(409, {"error": "This project is cancelled."})
        return self._json(200, {"project": self._project_reply(self.store.project(project_id))})

    def _release_project(self, project_id, payload=None, query=None):
        """Release a project: give its work back to the owner (vap-a2dx.6 slice D).

        It is releasing while Vapula labels its open work on the project's agent fleet:held
        (the scanner stops each bead, pushes its work to a branch or leaves its pull request
        open, unmerged, and hands the claim back) and then takes off the agent and usage
        labels it added to the epics. Released, its epics free, once all of that is done.
        A project whose labels never applied holds nothing: this is also its cancel.
        """
        before = self.store.project(project_id)
        if before is None:
            return self._json(404, {"error": "no such project"})
        row = self.store.release_project(project_id)
        if row["state"] == "releasing":
            self._queue_project_labels(project_id)
        if before["state"] == "planning" and row["planning_thread"]:
            try:
                self.engine.stop(row["planning_thread"])  # a turn still running is stopped, never recorded
            except (KeyError, ValueError) as exc:
                print(f"vapula: project {project_id}: planning chat not stopped ({exc})", file=sys.stderr)
        return self._json(200, {"project": self._project_reply(row)})

    def _delete_project(self, project_id, payload=None, query=None):
        """Delete a single-agent project record (vap-tg5h)."""
        before = self.store.project(project_id)
        if before is None:
            return self._json(404, {"error": "no such project"})
        if before["state"] == "planning" and before["planning_thread"]:
            try:
                self.engine.stop(before["planning_thread"])
            except (KeyError, ValueError):
                pass
        self.store.delete_project(project_id)
        return 204, {}, b""

    def _hand_off_project(self, project_id, payload=None, query=None):
        """Hand an active project to another agent: its epics are pinned to that agent.
        Queued and paused beads follow at the scanner's next pass; a bead already running
        finishes on the agent it started on."""
        row = self.store.project(project_id)
        if row is None:
            return self._json(404, {"error": "no such project"})
        body = payload if isinstance(payload, dict) else {}
        settings = fleet_settings.current(self.settings_path)
        try:
            agent = projects.check_agent(settings, body.get("agent"))
        except projects.StartRefused as exc:
            raise BadInput(exc.field, exc.message)
        if row["state"] == "planning":
            return self._json(409, {"error": "This project is still being planned; create its beads first."})
        if agent.id == row["agent"]:
            raise BadInput("agent", f"The project already runs on {agent.id}; choose another agent.")
        if not self.store.hand_off_project(project_id, agent.id):
            return self._json(409, {"error": "Only a running project can be handed off."})
        self._queue_project_labels(project_id)
        return self._json(200, {"project": self._project_reply(self.store.project(project_id))})

    def _pin_project_bead(self, project_id, bead_id, payload=None, query=None):
        """Give one bead under an active project's epics to an agent (vap-54fm): Vapula writes
        agent:<id> on that bead alone and records it on the project, so a release holds it and
        takes the pin off. agent null takes the bead's own pin off: it follows its epic again.
        A hand-off of the project moves the epic pins only; this pin stays. 409 for a bead
        that is running, claimed, closed, held, a team's or an epic, or a project not active."""
        row = self.store.project(project_id)
        if row is None:
            return self._json(404, {"error": "no such project"})
        body = payload if isinstance(payload, dict) else {}
        if "agent" not in body:
            raise BadInput("agent", "agent is required: an agent id, or null for the epic's agent.")
        agent_id = None
        if body["agent"] is not None:
            try:
                agent_id = projects.check_agent(fleet_settings.current(self.settings_path), body["agent"]).id
            except projects.StartRefused as exc:
                raise BadInput(exc.field, exc.message)
        with self._project_lock(project_id):
            row = self.store.project(project_id)
            if row["state"] != "active":
                return self._json(409, {"error": "Only a running project's beads can be given to an agent."})
            state, view = self._project_run(row)
            if view is None:
                return self._json(503, {"error": "The shared beads server could not be read; nothing was changed."})
            item = next((b for b in view["beads"] if b["id"] == bead_id), None)
            if item is None or item["id"] == item["epic"]:
                return self._json(409, {"error": f"{bead_id} is not a bead under this project's epics."})
            ours = bead_id in row["bead_pins"]
            try:
                before, retried = projects.pin_bead(row["database"], bead_id, agent_id)
            except projects.StartRefused as exc:
                return self._json(409, {"error": exc.message, "field": exc.field})
            except Exception as exc:  # noqa: BLE001 - the write may still have landed: read back what it did
                print(f"vapula: project {project_id}: pin of {bead_id} failed ({exc})", file=sys.stderr)
                try:
                    landed = projects.own_agent(row["database"], bead_id) == agent_id
                except Exception:  # noqa: BLE001 - unknown: recorded so a release still holds and clears it
                    landed = agent_id is not None
                if landed and agent_id is not None:
                    self.store.set_project_bead_pin(project_id, bead_id, agent_id)
                return self._json(502, {"error": projects._failure(exc)})
            finally:
                self.project_beads.forget(row["database"])
            # The owner's own label already naming this agent is left as theirs: nothing was written.
            if before != agent_id or ours:
                self.store.set_project_bead_pin(project_id, bead_id, agent_id)
            if self.store.project(project_id)["state"] != "active":
                return self._json(409, {"error": "The project was released meanwhile; this bead is held with the rest of its work."})
        print(f"vapula: project {project_id}: {bead_id} pinned to {agent_id or 'its epic'} (was {before or 'its epic'})"
              + ("; retried after the fleet gave up" if retried else ""), file=sys.stderr)
        self._request_scan(f"project {project_id}: {bead_id} pinned")
        return self._json(200, {"project": self._project_reply(self.store.project(project_id)),
                                "bead": bead_id, "agent": agent_id, "before": before, "retried": retried})

    def _resolve_repository(self, payload=None, query=None):
        values = (query or {}).get("q") or []
        name = values[0].strip() if len(values) == 1 else ""
        if not name or len(name) > 100 or not (config.ORG.fullmatch(name) or config.REPO.fullmatch(name)):
            raise BadInput("q", "Enter a repository name or owner/name (up to 100 characters).")
        try:
            matches = self.engine.git.find_writable_repos(name)
        except GiteaError:
            return self._json(502, {"error": "Could not search Gitea repositories. Try again."})
        target = f"{self.cfg.new_repo_org}/{name}" if config.ORG.fullmatch(name) else None
        return self._json(200, {"matches": matches, "create_target": target if not matches else None})

    def _create_repository(self, payload=None, query=None):
        name = (payload or {}).get("name") if isinstance(payload, dict) else None
        if not isinstance(name, str) or not name or len(name) > 100 or not config.ORG.fullmatch(name):
            raise BadInput("name", "Enter a short repository name (up to 100 characters).")
        target = f"{self.cfg.new_repo_org}/{name}"
        try:
            matches = self.engine.git.find_writable_repos(name)
            if matches:
                return self._json(409, {"error": "A matching repository now exists. Search again.",
                                        "matches": matches})
            if self.engine.git.repo_exists(target):
                return self._json(409, {"error": f"{target} already exists. Search again."})
            created = self.engine.git.create_org_repo(self.cfg.new_repo_org, name,
                                                      "Created for a Vapula team job")
        except GiteaError as exc:
            if exc.status in {409, 422}:
                return self._json(409, {"error": "Repository name is already in use. Search again."})
            if exc.status == 403:
                return self._json(403, {"error": f"The bot cannot create a repository in {self.cfg.new_repo_org}."})
            return self._json(502, {"error": "Could not create the repository in Gitea. Try searching again."})
        repo = created.get("full_name") if isinstance(created, dict) else None
        if repo != target or not self.can_write(target):
            return self._json(502, {"error": f"Repository creation needs attention: check {target} in Gitea."})
        return self._json(201, {"repo": target})

    def _list_threads(self, payload=None, query=None):
        if (query or {}).get("kind") != ["team"]:
            raise BadInput("kind", "kind must be team")
        rows = self.store.team_threads()
        counts = self.store.piece_counts([row["id"] for row in rows])
        listed = []
        for row in rows:
            total, merged = counts.get(row["id"], (0, 0))
            listed.append({**public_thread(row), "pieces_total": total, "pieces_merged": merged})
        return self._json(200, {"threads": listed})

    def _inbox(self, payload=None, query=None):
        """Every thread waiting on the owner, newest change first (vap-7al4): chats and team
        jobs that need the owner or stalled, and the newest ticket thread of each repo bead
        whose agent asked the owner a question (vap-kwlc), answered from that thread."""
        items, seen = [], set()
        for row in self.store.waiting_on_owner():
            reason = row.get("reason") or ""
            if orchestrator_reports.is_env_blocked(reason):
                continue
            items.append({"thread": public_thread(row), "why": reason, "bead": None,
                          "updated_at": row.get("updated_at") or ""})
        for row in self.store.bead_ticket_threads():
            match = projects.TICKET_BEAD.match(row.get("title") or "")
            key = (row.get("repo"), match.group(1) if match else None)
            if not match or key in seen:
                continue
            seen.add(key)  # one bead's older runs show the same question
            waiting = self._waiting_ticket(row)
            if waiting:
                items.append({"thread": public_thread(row), "why": waiting[2], "bead": waiting[1],
                              "updated_at": row.get("updated_at") or ""})
        items.sort(key=lambda item: item["updated_at"], reverse=True)
        return self._json(200, {"items": items, "approvals": self._approvals()})

    def _dismiss_thread(self, thread_id, payload=None, query=None):
        """Dismiss a stalled or needs-you thread from the Inbox (vap-btmj)."""
        if not self.store.dismiss_inbox(thread_id):
            return self._json(404, {"error": "thread not found"})
        return self._json(200, {"ok": True, "id": thread_id})

    @staticmethod
    def _approval_item(item):
        return {key: item[key] for key in ("id", "batch_id", "title", "body", "options", "hands", "images",
                                           "answer", "note", "answered_at", "dismissed")} | {
            "acted": item["acted"] if item["acted_at"] is not None else None}

    def _approvals(self):
        """Questions agent sessions queued for the owner (vap-zm2c): batches with one still open,
        each with all its questions, and the most recent answers of the batches that are done."""
        view = self.store.approvals_for_owner()
        return {"open": [{"id": batch["id"], "repo": batch["repo"], "session_label": batch["session_label"],
                          "created_at": batch["created_at"],
                          "items": [self._approval_item(item) for item in batch["items"]]}
                         for batch in view["open"]],
                "answered": [self._approval_item(item) | {"repo": item["repo"],
                                                          "session_label": item["session_label"]}
                             for item in view["answered"]]}

    def _approval_answer(self, item_id, payload=None, query=None):
        """The owner picks an option ("" clears it), writes a note, or dismisses the question
        (dismissed true; false takes it back); a field left out is kept."""
        if not isinstance(payload, dict) or not payload or set(payload) - {"answer", "note", "dismissed"} \
                or not all(isinstance(payload[key], str) for key in payload.keys() & {"answer", "note"}) \
                or not isinstance(payload.get("dismissed", False), bool):
            return self._json(400, {"error": "answer and note must be text and dismissed true or false; "
                                             "give at least one"})
        try:
            result = self.store.approval_answer(item_id, answer=payload.get("answer"), note=payload.get("note"),
                                                dismissed=payload.get("dismissed"), at=self.coord_clock())
        except approvals.ApprovalError as exc:
            return self._json(400, {"error": str(exc)})
        if result == "ok":
            return self._json(200, {"ok": True})
        return self._json(*{"missing": (404, {"error": "no such question"}),
                            "acted": (409, {"error": "the agent has already acted on this answer"}),
                            "invalid": (400, {"error": "answer is not one of the options"})}[result])

    def _approval_image(self, image_id, payload=None, query=None):
        png = self.store.approval_image(image_id)
        if png is None:
            return self._json(404, {"error": "image not found"})
        return 200, {"Content-Type": "image/png", "Cache-Control": "private, no-store",
                     "X-Content-Type-Options": "nosniff"}, png

    def _standing_teams(self, payload=None, query=None):
        return self._json(200, [{"id": row["id"], "team": json.loads(row["team_json"]),
                                 "context_count": len(json.loads(row["context_json"]))}
                                for row in self.store.standing_teams()])

    def _create_thread(self, payload=None, query=None):
        payload = payload if isinstance(payload, dict) else {}
        if payload.get("kind") != "team":
            raise BadInput("kind", "Only team jobs are created here; chats start from an agent.")
        instruction, repos, chosen = self._team_input(payload, allow_new_repo=True)
        epic_mode, standing_team_id = self._orchestration_input(payload)
        try:
            documents, note = spec_uploads.parse(payload.get("spec_uploads"))
        except spec_uploads.InvalidSpecs as exc:
            raise BadInput("spec_uploads", str(exc)) from None
        job = self.store.create_team(repos[0] if repos else "", instruction, chosen, repos, epic_mode=epic_mode,
                                     standing_team_id=standing_team_id,
                                     spec_uploads_json=spec_uploads.stored(documents) if documents else "",
                                     spec_upload_note=note)
        self.wake.set()
        return self._json(201, {"thread": public_thread(self.store.thread(job)), "spec_upload_note": note})

    def _change_team(self, thread_id, payload=None, query=None):
        with self.engine.lock:
            return self._change_team_locked(thread_id, payload, query)

    def _change_team_locked(self, thread_id, payload=None, query=None):
        row = self.store.thread(thread_id)
        if row is None or row["kind"] != "team":
            return self._json(404, {"error": "no such team job"})
        if row["state"] in TEAM_FINISHED:
            return self._json(409, {"error": "this job has finished"})
        payload = payload if isinstance(payload, dict) else {}
        _, repos, chosen = self._team_input({**payload, "instruction": row["instruction"]})
        held = sorted({p["repo"] for p in self.store.pieces(thread_id)
                       if p["state"] not in ("merged", "cancelled") and p["repo"] not in repos})
        if held:
            raise BadInput("repos", f"Keep {', '.join(held)}: pieces there are not finished.")
        try:
            self.store.change_team(thread_id, chosen, repos)
        except PermissionError as exc:
            return self._json(409, {"error": str(exc)})
        self.wake.set()
        return self._json(200, {"thread": public_thread(self.store.thread(thread_id))})

    @staticmethod
    def _orchestration_input(payload):
        epic_mode = payload.get("epic_mode", False)
        team_id = payload.get("standing_team_id", "")
        if not isinstance(epic_mode, bool):
            raise BadInput("epic_mode", "Choose whether this job uses ordered epics.")
        if not isinstance(team_id, str) or (team_id and not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", team_id)):
            raise BadInput("standing_team_id", "Use a team workspace name of up to 32 lowercase letters, digits or hyphens.")
        return epic_mode, team_id

    def _team_input(self, payload, *, scope=None, allow_new_repo=False):
        """(instruction, repos, team) for a valid team job, else BadInput naming the field.

        Shared by the owner's routes and the job API. *scope* is the ApiClient
        whose repository globs (checked before the Gitea write check, as for a
        direct job) and contacts also apply, the default team's agents included;
        the team defaults to the one in fleet settings.
        """
        instruction = payload.get("instruction")
        instruction = instruction.strip() if isinstance(instruction, str) else ""
        if not instruction:
            raise BadInput("instruction", "Describe what the team should build.")
        if len(instruction) > TEAM_INSTRUCTION_LIMIT:
            raise BadInput("instruction", f"Keep the request under {TEAM_INSTRUCTION_LIMIT:,} characters.")
        repos = payload.get("repos")
        if not isinstance(repos, list) or not (0 if allow_new_repo else 1) <= len(repos) <= TEAM_REPOS:
            raise BadInput("repos", f"Choose {'up to' if allow_new_repo else 'between one and'} {TEAM_REPOS} repositories.")
        if not all(isinstance(repo, str) and config.REPO.fullmatch(repo) for repo in repos):
            raise BadInput("repos", "Each repository must look like owner/name.")
        if len(set(repos)) != len(repos):
            raise BadInput("repos", "Name each repository once.")
        for repo in repos:
            if scope is not None and not scope.may_use_repo(repo):
                raise BadInput("repos", f"This client may not work in {repo}.")
        for repo in repos:
            if not self.can_write(repo):
                raise BadInput("repos", f"{repo} is not a repository the fleet can write to.")
        settings = fleet_settings.current(self.settings_path)
        raw = payload.get("team")
        if raw is None and payload.get("standing_team_id"):
            saved = next((r for r in self.store.standing_teams(scope.name if scope else "")
                          if r["id"] == payload["standing_team_id"]), None)
            if saved:
                raw = json.loads(saved["team_json"])
            elif scope is not None:
                # A client's saved teams are its own. A name it never used (a typo, or another
                # client's) must not quietly run the default team. The owner's UI sends "main" on
                # its first team job, so the owner's routes still start one from the default.
                raise BadInput("standing_team_id", "This client has no saved team by that name;"
                                                   " give team to start one.")
        if raw is None:
            document = settings.to_json()
            raw = document.get("team") or fleet_settings.default_team(document["agents"])
        try:
            chosen = team.parse(raw)
        except team.TeamError as exc:
            raise BadInput(exc.field, exc.message) from None
        if scope is not None:
            for field, agent_id in (("team.lead", chosen["lead"]),
                                    *(("team.builders", b) for b in chosen["builders"]),
                                    ("team.piece_reviewer", chosen["piece_reviewer"]),
                                    ("team.final_reviewer", chosen["final_reviewer"])):
                if agent_id not in scope.contacts:
                    raise BadInput(field, f"This client may not use {agent_id}.")
        problems = team.check(chosen, settings)
        if problems:
            raise BadInput(*problems[0])
        return instruction, repos, chosen


    # -- fleet settings (owner only: cookie session; job-API bearer tokens never reach these)
    def _secret_editing_allowed(self):
        return self.exposure == "proxy" or (self.exposure == "local"
                                            and self.browser_bind_host in {"127.0.0.1", "::1"})

    def _credential_status(self, headers):
        return self._json(200, {"editable": self._secret_editing_allowed(),
                                "gitea": operator_tokens.status(self.operator_token_paths)})

    def _credential_action(self, payload, headers):
        if not self._secret_editing_allowed():
            return self._json(403, {"error": "secret changes require the HTTPS proxy or loopback-only mode"})
        if not isinstance(payload, dict):
            return self._json(400, {"error": "credential request must be an object"})
        kind = payload.get("kind")
        if kind in {"fleet", "vapula"}:
            path = self.operator_token_paths.get(kind)
            if path is None:
                return self._json(404, {"error": "Gitea token file unavailable"})
            with self.operator_token_lock:
                try:
                    result = operator_tokens.rotate(path, payload.get("version"), payload.get("token"),
                                                    self.gitea_url)
                except operator_tokens.TokenConflict as exc:
                    return self._json(409, {"error": str(exc)})
                except operator_tokens.TokenError as exc:
                    return self._json(400, {"error": str(exc)})
            return self._json(200, result, {"Cache-Control": "no-store"})
        if self.operator_config_path is None:
            return self._json(404, {"error": "owner configuration unavailable"})
        with self.operator_config_lock:
            try:
                agent_ids = {agent.id for agent in fleet_settings.current(self.settings_path).agents}
                version = payload.get("version")
                if kind == "password":
                    result = {"settings": operator_config.rotate_password(
                        self.operator_config_path, version, payload.get("current_password"),
                        payload.get("new_password"), agent_ids=agent_ids)}
                elif kind == "api-client":
                    result = operator_config.mint_client(
                        self.operator_config_path, version, payload.get("spec"), agent_ids=agent_ids,
                        rotate_secret=payload.get("rotate_secret") is True)
                elif kind == "coordination":
                    result = operator_config.mint_principal(
                        self.operator_config_path, version, payload.get("spec"), agent_ids=agent_ids)
                else:
                    return self._json(400, {"error": "unknown credential action"})
                result["settings"] = operator_config.view(
                    self.operator_config_path, loaded_version=self.operator_config_loaded_version)
            except operator_config.OperatorConfigConflict as exc:
                return self._json(409, {"error": str(exc)})
            except operator_config.OperatorConfigError as exc:
                return self._json(400, {"error": str(exc)})
        return self._json(200, result, {"Cache-Control": "no-store"})

    def _operator_install(self, payload=None, query=None):
        if self.operator_install_path is None:
            return self._json(404, {"error": "host install values unavailable"})
        try:
            return self._json(200, operator_install.view(self.operator_install_path))
        except operator_install.OperatorInstallError as exc:
            return self._json(500, {"error": str(exc)})

    def _put_operator_install(self, payload=None, query=None):
        if self.operator_install_path is None:
            return self._json(404, {"error": "host install values unavailable"})
        if not isinstance(payload, dict) or not isinstance(payload.get("version"), str):
            return self._json(400, {"error": "version must be a string", "field": "version"})
        with self.operator_install_lock:
            try:
                return self._json(200, operator_install.save(
                    self.operator_install_path, payload.get("values"), payload["version"]))
            except operator_install.OperatorInstallConflict as exc:
                return self._json(409, {"error": str(exc)})
            except operator_install.OperatorInstallError as exc:
                return self._json(400, {"error": str(exc)})

    def _operator_config(self, payload=None, query=None):
        if self.operator_config_path is None:
            return self._json(404, {"error": "operator configuration unavailable"})
        try:
            return self._json(200, operator_config.view(
                self.operator_config_path, loaded_version=self.operator_config_loaded_version))
        except operator_config.OperatorConfigError as exc:
            return self._json(500, {"error": str(exc)})

    def _put_operator_config(self, payload=None, query=None):
        if self.operator_config_path is None:
            return self._json(404, {"error": "operator configuration unavailable"})
        if not isinstance(payload, dict) or not isinstance(payload.get("version"), str):
            return self._json(400, {"error": "version must be a string", "field": "version"})
        with self.operator_config_lock:
            try:
                agent_ids = {agent.id for agent in fleet_settings.current(self.settings_path).agents}
                operator_config.save(self.operator_config_path, payload.get("config"), payload["version"],
                                     agent_ids=agent_ids)
                return self._json(200, operator_config.view(
                    self.operator_config_path, loaded_version=self.operator_config_loaded_version))
            except operator_config.OperatorConfigConflict as exc:
                return self._json(409, {"error": str(exc)})
            except operator_config.OperatorConfigError as exc:
                return self._json(400, {"error": str(exc)})

    def _settings(self, payload=None, query=None):
        current = fleet_settings.current(self.settings_path)
        return self._json(200, {"settings": current.to_json(), "version": current.version, "limits": LIMITS,
                                "engine_options": fleet_settings.ui_engine_options(current)})

    def _conflict(self, version):
        return self._json(409, {"error": CONFLICT, "version": version})

    def _saved(self, document, version):
        """Save *document*; the response for a bad document or a lost race, or None when it saved."""
        try:
            return fleet_settings.save(document, version, self.settings_path)
        except fleet_settings.SettingsConflict as exc:
            return self._conflict(exc.current_version)
        except fleet_settings.SettingsError as exc:
            return self._json(400, {"error": exc.message, "field": exc.field})

    def _prepared(self, document, current):
        """The document to save: new agents get ids, avatars stay the server's, none goes missing.

        Pictures change only through the avatar upload, ids never change, and an
        agent leaves only by DELETE, so a stale or hand-made PUT cannot orphan
        threads or borrow another agent's picture.
        """
        items = document.get("agents")
        if not isinstance(items, list):
            raise fleet_settings.SettingsError("agents must be a list", "agents")
        taken = {agent.id for agent in current.agents}
        seen, prepared = set(), []
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                raise fleet_settings.SettingsError("must be an object", f"agents.{index}")
            item = dict(item)
            if isinstance(item.get("name"), str):
                item["name"] = item["name"].strip()
            agent_id = item.get("id")
            if agent_id in (None, ""):
                handle = item.get("handle")
                if not isinstance(handle, str) or not fleet_settings.HANDLE.fullmatch(handle):
                    raise fleet_settings.SettingsError("handle must be 1-24 of a-z, 0-9 and _",
                                                       f"agents.{index}.handle")
                item["id"] = fleet_settings.new_agent_id(handle, taken)
                taken.add(item["id"])
                item["avatar"] = ""
            else:
                existing = current.agent(agent_id) if isinstance(agent_id, str) else None
                if existing is None:
                    raise fleet_settings.SettingsError("unknown agent; ids never change", f"agents.{index}.id")
                item["avatar"] = existing.avatar
            seen.add(item["id"])
            prepared.append(item)
        missing = [agent.name for agent in current.agents if agent.id not in seen]
        if missing:
            raise fleet_settings.SettingsError(f"{missing[0]} is missing; archive or delete it instead", "agents")
        return {**document, "agents": prepared}

    def _put_settings(self, payload=None, query=None):
        payload = payload if isinstance(payload, dict) else {}
        version = payload.get("version")
        if not isinstance(version, int) or isinstance(version, bool):
            return self._json(400, {"error": "version must be an integer", "field": "version"})
        document = payload.get("settings")
        if not isinstance(document, dict):
            return self._json(400, {"error": "settings must be an object", "field": "settings"})
        current = fleet_settings.current(self.settings_path)
        if version != current.version:
            return self._conflict(current.version)
        try:
            prepared = self._prepared(document, current)
        except fleet_settings.SettingsError as exc:
            return self._json(400, {"error": exc.message, "field": exc.field})
        saved = self._saved(prepared, version)
        if not isinstance(saved, fleet_settings.Settings):
            return saved
        self.wake.set()  # a queued task may now fit the new limits
        return self._json(200, {"settings": saved.to_json(), "version": saved.version,
                                "warnings": model_warnings(saved)})

    def _delete_agent(self, agent_id, payload=None, query=None):
        current = fleet_settings.current(self.settings_path)
        agent = current.agent(agent_id)
        if agent is None:
            return self._json(404, {"error": "no such agent"})
        contact = self.cfg.contact(agent_id)
        tiers = tickets.ticket_tiers(contact) if contact is not None else set()
        if self.store.threads_for(agent_id, tiers):
            return self._json(409, {"error": f"{agent.name} has threads; archive it instead"})
        users = [client.name for client in self.cfg.api_clients if agent_id in client.contacts]
        if users:
            return self._json(409, {"error": f"API client {users[0]} uses {agent.name}; "
                                             "change its contacts first"})
        jobs_using = [row for row in self.store.team_threads() if row["state"] not in TEAM_FINISHED
                      and agent_id in _team_agents(Store.team(row))]
        if jobs_using:
            named = "; ".join(f"{row['id']} ({_snippet(row['instruction'])})" for row in jobs_using)
            return self._json(409, {"error": f"open team jobs use {agent.name}: {named}; "
                                             "change their teams or let them finish first"})
        raw = current.to_json()
        raw["agents"] = [item for item in raw["agents"] if item["id"] != agent_id]
        raw["team"] = fleet_settings.scrub_team(raw["team"], agent_id, raw["agents"])
        with self.avatar_lock:
            saved = self._saved(raw, current.version)
            if not isinstance(saved, fleet_settings.Settings):
                return saved
            self._prune_avatars()
        self.wake.set()
        return 204, {"Content-Type": "application/json"}, b""

    def _prune_avatars(self):
        keep = {agent.avatar for agent in fleet_settings.current(self.settings_path).agents if agent.avatar}
        avatars.prune(self.avatars_dir, keep)

    def _avatar(self, agent_id, payload=None, query=None):
        try:
            data = avatars.decode(payload)
        except avatars.AvatarError as exc:
            return self._json(400, {"error": str(exc), "field": "avatar"})
        with self.avatar_lock:
            current = fleet_settings.current(self.settings_path)
            if current.agent(agent_id) is None:
                return self._json(404, {"error": "no such agent"})
            try:
                name = avatars.store(self.avatars_dir, agent_id, data)
            except avatars.AvatarError as exc:
                return self._json(400, {"error": str(exc), "field": "avatar"})
            raw = current.to_json()
            for item in raw["agents"]:
                if item["id"] == agent_id:
                    item["avatar"] = name
            saved = self._saved(raw, current.version)
            self._prune_avatars()  # the old picture, or this one when the save failed
            if not isinstance(saved, fleet_settings.Settings):
                return saved
        return self._json(200, {"avatar": name, "version": saved.version})

    def _avatar_file(self, name):
        found = avatars.read(self.avatars_dir, name)
        if found is None:
            return 404, {"Content-Type": "text/plain"}, b"no such picture"
        data, kind = found
        return 200, {"Content-Type": kind, "Cache-Control": "public, max-age=31536000, immutable",
                     "X-Content-Type-Options": "nosniff"}, data

    def _screenshot(self, thread_id, attempt_id, payload=None, query=None):
        png = self.store.screenshot(thread_id, int(attempt_id))
        if png is None:
            return self._json(404, {"error": "screenshot not found"})
        return 200, {"Content-Type": "image/png", "Cache-Control": "private, no-store",
                     "X-Content-Type-Options": "nosniff"}, png

    def _models(self, payload=None, query=None):
        """The models for ?provider=local (the default), claude, codex, antigravity, or a configured CLI provider.

        Always {"models": [{"id", "name"}], "error": str}.
        """
        values = (query or {}).get("provider") or ["local"]
        if len(values) != 1:
            return self._json(400, {"error": "provider must be local, claude, codex or antigravity",
                                    "field": "provider"})
        provider = values[0]
        if provider == "claude":
            return self._json(200, self.frontier_models.claude())
        if provider == "codex":
            return self._json(200, self.frontier_models.codex())
        if provider == "antigravity":
            return self._json(200, self.frontier_models.antigravity())
        fleet = fleet_settings.current(self.settings_path).fleet
        if provider in fleet_settings.LOCAL_PROVIDERS:
            return self._json(200, self.model_list.get(fleet.endpoint(provider)))
        custom = fleet.cli_provider(provider)
        if custom is not None:
            return self._json(200, self.frontier_models.custom(custom.id, custom.models_command))
        return self._json(400, {"error": "provider must be local, claude, codex or antigravity",
                                "field": "provider"})

    def _direct_task(self, contact_id, payload, *, scope=None):
        """(repo, instruction) for a valid new direct task, else an error response.

        Shared by the owner's form and the job API, so both refuse the same
        things. *scope* is the ApiClient whose limits also apply; they are
        checked before the Gitea write check so a client cannot use it to probe
        repositories outside its scope.
        """
        contact = self.cfg.contact(contact_id)
        if contact is None or scope is not None and contact_id not in scope.contacts:
            return self._json(404, {"error": "no such contact"})
        if contact.archived:
            return self._json(403, {"error": f"{contact.name} is archived"})
        if "direct" not in contact.modes:
            return self._json(403, {"error": f"{contact.name} only works tickets"})
        payload = payload if isinstance(payload, dict) else {}
        if "repo" in payload and not isinstance(payload["repo"], str):
            # A falsy non-string must never read as "create a new repository".
            return self._json(400, {"error": "repository must be a string"})
        instruction = payload.get("instruction", "")
        if not isinstance(instruction, str):
            return self._json(400, {"error": "instruction must be a string"})
        repo = payload.get("repo", "").strip()
        instruction = instruction.strip()
        if repo:
            if not config.REPO.match(repo):
                return self._json(400, {"error": "repository must look like owner/name"})
            if scope is not None and not scope.may_use_repo(repo):
                return self._json(403, {"error": f"this client may not work in {repo}"})
            if not self.can_write(repo):
                return self._json(403, {"error": f"the bot cannot write to {repo}"})
        elif scope is not None and not scope.may_create_repo:
            return self._json(403, {"error": "this client may not create repositories"})
        if not instruction or len(instruction) > 8000:
            return self._json(400, {"error": "instruction must be 1-8000 characters"})
        return repo, instruction

    @staticmethod
    def _goal_input(payload, past_gate):
        """A goal job's validated spec from payload["goal"], or None for a plain chat (vapula.goals.parse).

        A goal loop needs an existing repository to measure, and never runs past the usage gate."""
        if not isinstance(payload, dict) or payload.get("goal") is None:
            return None
        try:
            goal = goals.parse(payload["goal"])
        except goals.GoalError as exc:
            raise BadInput(exc.field, exc.message) from None
        if payload.get("new_repo") or not (isinstance(payload.get("repo"), str) and payload["repo"].strip()):
            raise BadInput("repo", "A goal job works in an existing repository; name one.")
        if past_gate == "on":
            raise BadInput("past_usage_gate", "A goal job never runs past the usage gate.")
        return goal

    @staticmethod
    def _past_gate_input(payload):
        """A direct job's past_usage_gate: inherit (default), on or off; anything else is refused."""
        value = payload.get("past_usage_gate", "inherit") if isinstance(payload, dict) else "inherit"
        if not isinstance(value, str) or value not in config.PAST_GATE:
            raise BadInput("past_usage_gate", "past_usage_gate must be inherit, on or off.")
        return value

    def _thread(self, thread_id, payload=None, query=None):
        row = self.store.thread(thread_id)
        if row is None:
            return self._json(404, {"error": "no such thread"})
        return self._json(200, self._thread_data(row))

    REPO_DATABASE_SECONDS = 300

    def _repo_database(self, repo):
        """*repo*'s beads database from its .fleet.json, cached; None when it has none or Gitea fails."""
        now = time.monotonic()
        with self.repo_databases_lock:
            cached = self.repo_databases.get(repo)
        if cached and now - cached[0] < self.REPO_DATABASE_SECONDS:
            return cached[1]
        try:
            settings = self.engine.git.settings(repo)
            database = project.beads_database(settings) if isinstance(settings, dict) else None
        except Exception:  # noqa: BLE001 - the thread stays read-only; asked again next time
            return None
        with self.repo_databases_lock:
            self.repo_databases[repo] = (now, database)
        return database

    def _waiting_ticket(self, row):
        """(database, bead id, question) when ticket thread *row* is for a bead waiting on
        the owner, whom it lets answer from this thread (vap-kwlc); else None."""
        if row.get("kind") != "ticket" or not row.get("repo") or not projects.TICKET_BEAD.match(row.get("title") or ""):
            return None
        database = self._repo_database(row["repo"])
        if not database:
            return None
        try:
            found = projects.waiting_ticket_bead(row.get("title"), self.project_beads.rows(database))
        except Exception:  # noqa: BLE001 - beads server down: read-only until it answers
            return None
        return (database, *found) if found else None

    def _thread_data(self, row):
        """A public thread with the owner's messages; attempt ids stay private."""
        data = public_thread(row)
        waiting = self._waiting_ticket(row)
        data["owner_question"] = {"bead": waiting[1], "question": waiting[2]} if waiting else None
        data["messages"] = [{"text": m["text"], "created_at": m["created_at"],
                             "delivered": m["attempt_id"] is not None}
                            for m in self.store.messages(row["id"])]
        data["beads"] = [{key: bead[key] for key in ("seq", "title", "state", "note")}
                          for bead in self.store.plan(row["id"], row.get("followups", 0))]
        data["bead_plans"] = [{
            "series": series,
            "beads": [{key: bead[key] for key in ("seq", "title", "state", "note")}
                      for bead in self.store.plan(row["id"], series)],
        } for series in range(row.get("followups", 0) + 1)
            if self.store.plan(row["id"], series)]
        # A team job runs many attempts at once; its pieces and reviews say what each is doing.
        attempt = self.store.current_attempt(row["id"]) if row.get("kind") == "direct" else None
        data["model"] = attempt["model"] if attempt else ""
        if row.get("kind") == "direct":
            # What "inherit" means for this job: its agent's own usage gate setting.
            agent = self.cfg.contact(row["contact"])
            data["agent_past_usage_gate"] = bool(agent and agent.past_gate)
        if row.get("goal_json"):
            series = row.get("followups", 0)
            data["goal_iterations"] = [{
                "seq": it["seq"], "outcome": it["outcome"], "commit_sha": it["commit_sha"],
                "check_result": it["check_result"], "metric": it["metric"],
                "detail": (it["detail"] or "")[-300:], "created_at": it["created_at"],
                "finished_at": it["finished_at"]} for it in self.store.goal_iterations(row["id"], series)]
            data["goal_tokens"] = self.store.goal_tokens_charged(row["id"], series)
        data["stage"] = attempt["stage"] if attempt else ""
        data["verify_command"] = self._verify_command(row, attempt)
        try:
            data["deletable"] = self.store.delete_problem(row["id"]) is None
        except KeyError:  # deleted while this was being built
            data["deletable"] = False
        repo = row.get("repo") or ""
        data["repo_url"] = f"{self.gitea_url.rstrip('/')}/{repo}" if repo and self.gitea_url else None
        data["live_usage"] = self._live_usage(row)
        # The working indicator's liveness: only while a worker is busy on the thread.
        data["activity"] = self.store.activity(row["id"]) if row.get("state") in ACTIVE_STATES else None
        if row.get("kind") == "team":
            epics = self.store.epics(row["id"])
            builder_agents = self.store.builder_agents(row["id"])
            latest_attempts = {}
            for team_attempt in self.store.attempts(row["id"]):
                if team_attempt["role"] in {"lead", "builder", "piece-review", "final-review"} \
                        and team_attempt["model"]:
                    # Every model that built a piece contributed to it, so keep one builder entry
                    # per model; other roles show only their latest attempt.
                    model_key = team_attempt["model"] if team_attempt["role"] == "builder" else None
                    latest_attempts[(team_attempt["role"], team_attempt["piece_id"], model_key)] = team_attempt
            # The agents that actually reviewed (a same-model swap runs as another agent), not the team's choice.
            review_attempts = self.store.review_attempts(row["id"])
            data.update(team=Store.team(row), repos=Store.repos(row), lead_runs=row["lead_runs"],
                        final_rounds=row["final_rounds"],
                        team_attempts=[{key: attempt[key] for key in ("role", "piece_id", "agent", "provider",
                                                                        "model", "status", "created_at")}
                                       for attempt in latest_attempts.values()],
                        epics=[dict(epic, approved=self.store.review_approved(row["id"], epic))
                               for epic in epics],
                        final_approved=self.store.review_approved(row["id"]) if row["epic_mode"] else None,
                        team_context=json.loads(row["context_json"] or "[]"),
                        pieces=[{**{key: p[key] for key in PIECE_KEYS}, "builder_agent": builder_agents.get(p["id"], ""),
                                 "review_attempts": review_attempts.get(p["id"], [])}
                                for p in self.store.pieces(row["id"])],
                        reviews=[{key: r[key] for key in REVIEW_KEYS} for r in self.store.reviews(row["id"])])
        return data

    def _verify_command(self, row, attempt):
        """The command checking the work while publishing has yet to commit it, else "".

        Asked once per attempt (it reads the repository's settings from Gitea);
        the status line only words itself more vaguely when it is unavailable.
        """
        if row.get("state") != "publishing" or not attempt or attempt["stage"] != "launched":
            return ""
        if attempt["id"] not in self.verify_commands:
            try:
                command = self.engine.verify_command(row)
            except Exception as exc:  # noqa: BLE001 - the status line must never fail the thread
                print(f"vapula: verify command unavailable ({type(exc).__name__})", file=sys.stderr)
                return ""
            if len(self.verify_commands) >= 64:
                self.verify_commands.clear()
            self.verify_commands[attempt["id"]] = command if isinstance(command, str) else ""
        return self.verify_commands[attempt["id"]]

    def _live_usage(self, row):
        """The running worker's broker usage so far; None when idle or the broker is unreachable."""
        if row.get("state") not in LIVE_STATES or row.get("kind") == "team":
            return None
        if row.get("kind") == "ticket":
            container = row.get("container")
        else:
            attempt = self.store.current_attempt(row["id"])
            container = attempt["container"] if attempt and not attempt["finished_at"] else None
        try:
            return self.live_usage.get(container)
        except Exception as exc:  # noqa: BLE001 - usage is decoration; the thread must still load
            print(f"vapula: live usage unavailable ({type(exc).__name__})", file=sys.stderr)
            return None

    def _events(self, thread_id, payload=None, query=None):
        if self.store.thread(thread_id) is None:
            return self._json(404, {"error": "no such thread"})
        after = _after(query)
        items = self._tagged(thread_id, self.store.events(thread_id, after=after))
        return self._json(200, {"items": items, "next": items[-1]["seq"] if items else after})

    def _tagged(self, thread_id, items):
        """Mark who wrote each user-role message the agent received.

        Every prompt reaches the agent as a user MessageEvent. One whose text is
        an owner message is that message's echo ("owner"); anything
        else was generated by the controller ("controller").
        """
        users = [item for item in items if _user_text(item["event"]) is not None]
        if not users:
            return items
        # All messages, not only delivered ones: the echo can be read before
        # the engine records the delivery.
        sent = {m["text"].strip() for m in self.store.messages(thread_id)}
        for item in users:
            item["origin"] = "owner" if _user_text(item["event"]) in sent else "controller"
        return items

    def _message(self, thread_id, payload=None, query=None):
        row = self.store.thread(thread_id)
        if row is None:
            return self._json(404, {"error": "no such thread"})
        if row["kind"] == "team" and row["state"] in TEAM_FINISHED:
            return self._json(409, {"error": "this job has finished"})
        text = payload.get("text") if isinstance(payload, dict) else None
        waiting = self._waiting_ticket(row)
        if waiting:
            return self._owner_answer(waiting, text if isinstance(text, str) else "")
        try:
            result = self.engine.post_message(thread_id, text if isinstance(text, str) else "")
        except KeyError:
            return self._json(404, {"error": "no such thread"})
        except PermissionError as exc:
            return self._json(409 if "has finished" in str(exc) else 403, {"error": str(exc)})
        except ValueError as exc:
            return self._json(400, {"error": str(exc)})
        self.wake.set()
        return self._json(202, {"ok": True, "result": result})

    def _owner_answer(self, waiting, text):
        """The owner's answer to a bead's question, kept on the bead for its next run."""
        database, bead_id, _ = waiting
        try:
            server_beads.add_owner_answer(database, bead_id, text, actor="vapula")
        except ValueError as exc:
            return self._json(400, {"error": str(exc)})
        except LookupError as exc:
            return self._json(404, {"error": str(exc)})
        except (server_beads.Unreachable, subprocess.CalledProcessError, OSError) as exc:
            return self._json(502, {"error": f"The beads server did not take the answer: {str(exc)[:200]}"})
        finally:
            self.project_beads.forget(database)
        self._request_scan(f"{bead_id} answered")
        return self._json(202, {"ok": True, "result": "answered"})

    def _agent_message(self, thread_id, payload=None, query=None):
        """The owner's message to one agent of a team job, or to all its builders
        (spec 2026-10-12-team-agent-messaging-design: Owner messages to one agent).

        team_messages.send checks the address, the permission matrix (never the
        lead: that is this job's own message box) and the limits, and stores it
        with sender owner. It never adds a lead checkpoint. *urgent* is stored
        with the message; pushing it into a running worker lands with vap-ggvs.12,
        so until then it waits for read_inbox or the next run like any other."""
        row = self.store.thread(thread_id)
        if row is None or row["kind"] != "team":
            return self._json(404, {"error": "no such team job"})
        body = payload if isinstance(payload, dict) else {}
        to, text, urgent = body.get("to"), body.get("text"), body.get("urgent", False)
        if not isinstance(to, str):
            raise BadInput("to", "Choose who the message is for.")
        if not isinstance(text, str):
            raise BadInput("text", "Write the message.")
        if not isinstance(urgent, bool):
            raise BadInput("urgent", "urgent must be true or false.")
        result = team_messages.send(self.store, self.cfg, thread_id, None, to, text, urgent=urgent)
        if not result["ok"]:
            # A bad address or text, the permission matrix, a finished job or a repeat; anything else is a limit.
            status = {"address": 400, "text": 400, "message_chars": 400, "message_bytes": 400,
                      "not-allowed": 403, "finished": 409, "repeat": 409, "sender": 404}.get(result["refused"], 429)
            if result["refused"] == "repeat":
                minutes = max(1, round((result.get("cap") or 600) / 60))
                result["error"] = (f"you sent this message to that address in the last {minutes} minutes"
                                   if minutes > 1 else "you sent this message to that address in the last minute")
            retry = result.get("retry_after")
            return self._json(status, result, {"Retry-After": str(retry)} if status == 429 and retry else None)
        self.wake.set()
        return self._json(202, result)

    def _retry(self, thread_id, payload=None, query=None):
        row = self.store.thread(thread_id)
        if row is None:
            return self._json(404, {"error": "no such thread"})
        if row["kind"] == "team" and row["state"] in {"stopping", "stopped"}:
            return self._json(409, {"error": "this job was stopped; start a new job to continue"})
        try:
            self.engine.retry(thread_id)
        except ValueError as exc:
            return self._json(409, {"error": str(exc)})
        self.wake.set()
        return self._json(202, {"ok": True})

    def _stop(self, thread_id, payload=None, query=None):
        if self.store.thread(thread_id) is None:
            return self._json(404, {"error": "no such thread"})
        try:
            self.engine.stop(thread_id)
        except ValueError as exc:
            return self._json(409, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001 - a failed stop must leave the chat available to retry
            print(f"vapula: could not stop {thread_id}: {type(exc).__name__}", file=sys.stderr)
            if self.store.thread(thread_id)["state"] == "stopping":
                return self._json(503, {"error": "Job cleanup is still pending. Retry Stop."})
            return self._json(503, {"error": "Could not stop the worker; the chat is still active. Retry Stop."})
        return self._json(200, self._thread_data(self.store.thread(thread_id)))

    def _release(self, thread_id, payload=None, query=None):
        """End a paused, stalled or stopped chat onto a plain branch the owner can pull."""
        if self.store.thread(thread_id) is None:
            return self._json(404, {"error": "no such thread"})
        try:
            self.engine.release(thread_id)
        except KeyError:
            return self._json(404, {"error": "no such thread"})
        except ValueError as exc:
            return self._json(409, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001 - a failed push leaves the chat as it was
            print(f"vapula: could not release {thread_id}: {type(exc).__name__}: {self.engine._clean(exc, 300)}",
                  file=sys.stderr)
            return self._json(503, {"error": "Could not push the work to a branch; nothing changed. Retry Release."})
        return self._json(200, self._thread_data(self.store.thread(thread_id)))

    def _handoff(self, thread_id, payload=None, query=None):
        """Continue a paused, stalled or stopped chat on another agent."""
        if self.store.thread(thread_id) is None:
            return self._json(404, {"error": "no such thread"})
        contact = payload.get("contact") if isinstance(payload, dict) else None
        if not isinstance(contact, str) or not contact.strip():
            raise BadInput("contact", "choose an agent to hand the chat to")
        try:
            self.engine.handoff(thread_id, contact.strip())
        except KeyError:
            return self._json(404, {"error": "no such thread"})
        except ValueError as exc:
            return self._json(409, {"error": str(exc)})
        self.wake.set()
        return self._json(200, self._thread_data(self.store.thread(thread_id)))

    def _delete_thread(self, thread_id, payload=None, query=None):
        if self.store.thread(thread_id) is None:
            return self._json(404, {"error": "no such thread"})
        try:
            self.engine.delete(thread_id)
        except KeyError:  # another delete of the same thread finished first
            return self._json(404, {"error": "no such thread"})
        except ValueError as exc:
            return self._json(409, {"error": str(exc)})
        except (OSError, RuntimeError) as exc:
            print(f"vapula: could not delete {thread_id}: {type(exc).__name__}", file=sys.stderr)
            return self._json(503, {"error": "Could not remove its workspace; it was kept. Retry Delete."})
        return self._json(200, {"ok": True})

    def _static(self, path):
        if self.ui_dir is None:
            return 404, {"Content-Type": "text/plain"}, b"UI not built"
        root = self.ui_dir.resolve()
        target = (root / unquote(path).lstrip("/")).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            target = root / "index.html"  # client-side routes
        if not target.is_file():
            return 404, {"Content-Type": "text/plain"}, b"UI not built"
        kind = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        headers = {"Content-Type": kind}
        if target == root / "index.html":
            headers["Cache-Control"] = "no-cache"  # so a deploy reaches open tabs
        elif target.parent == root / "assets":
            headers["Cache-Control"] = "public, max-age=31536000, immutable"  # hashed names
        return 200, headers, target.read_bytes()

    # -- streaming (used by serve)
    def stream(self, thread_id, after, write, alive):
        """Push new events and thread changes until *alive()* is false.

        A keepalive goes out at once and then every KEEPALIVE_SECONDS: Firefox
        closes an EventSource for good (no reconnect) after about 15 s without
        a byte, which an idle thread would otherwise reach.
        """
        row = self.store.thread(thread_id)
        if row is None:
            return
        version = row["version"]
        write(None)
        write({"type": "thread", "thread": self._thread_data(row)})
        last_ping = time.monotonic()
        while alive():
            for item in self._tagged(thread_id, self.store.events(thread_id, after=after)):
                after = item["seq"]
                write({"type": "event", **item})
            row = self.store.thread(thread_id)
            if row is None:
                return
            if row["version"] != version:
                version = row["version"]
                write({"type": "thread", "thread": self._thread_data(row)})
            if time.monotonic() - last_ping > KEEPALIVE_SECONDS:
                write(None)
                last_ping = time.monotonic()
            time.sleep(1)


def _user_text(event):
    """The stripped text of a user-role MessageEvent, or None for any other event."""
    if not isinstance(event, dict) or event.get("kind") != "MessageEvent":
        return None
    message = event.get("llm_message")
    if not isinstance(message, dict) or message.get("role") != "user":
        return None
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    return "".join(part if isinstance(part, str) else str(part.get("text") or "")
                   if isinstance(part, dict) else "" for part in content).strip()


_STORAGE_FULL_LOG_LOCK = threading.Lock()
_STORAGE_FULL_LAST_LOG = 0.0
_STORAGE_FULL_SUPPRESSED = 0
STORAGE_FULL_LOG_INTERVAL = 60.0


def _storage_full_response(exc, *, label="request"):
    """Log a storage-full error (rate-limited), record an alert, and return a 503 response tuple."""
    global _STORAGE_FULL_LAST_LOG, _STORAGE_FULL_SUPPRESSED
    now_mono = time.monotonic()
    should_log = False
    suppressed = 0
    with _STORAGE_FULL_LOG_LOCK:
        if _STORAGE_FULL_LAST_LOG == 0.0 or now_mono - _STORAGE_FULL_LAST_LOG >= STORAGE_FULL_LOG_INTERVAL:
            should_log = True
            suppressed = _STORAGE_FULL_SUPPRESSED
            _STORAGE_FULL_SUPPRESSED = 0
            _STORAGE_FULL_LAST_LOG = now_mono
        else:
            _STORAGE_FULL_SUPPRESSED += 1
    if should_log:
        extra = f" (+{suppressed} suppressed)" if suppressed else ""
        print(f"vapula: {label} degraded (503 STORAGE_FULL): {type(exc).__name__}: {exc}{extra}",
              file=sys.stderr)
        try:
            view_registry.record_alert("Controller storage is full (SQLite/disk); requests degraded to 503")
        except Exception:  # noqa: BLE001 - alert failure must never break 503 degradation
            pass
    return (503,
            {"Content-Type": "application/json", "Retry-After": str(STORAGE_FULL_RETRY_AFTER)},
            json.dumps({"code": "STORAGE_FULL", "error": STORAGE_FULL_MESSAGE}).encode())


def serve(app, host, port, on_ready=None):
    if app.exposure != "legacy-lan" and host not in ("127.0.0.1", "::1", "localhost"):
        raise ValueError("local and proxy browser profiles must bind loopback")

    class Handler(BaseHTTPRequestHandler):
        def _respond(self, method):
            url = urlsplit(self.path)
            match = re.fullmatch(r"/api/threads/([A-Za-z0-9_.-]+)/stream", url.path)
            if method == "GET" and match:
                refused = app.browser_proxy_refusal(url.path, dict(self.headers))
                if refused:
                    return self._send(*refused)
                return self._stream(match.group(1), url)
            try:
                refused = app.precheck(method, self.path, dict(self.headers))
            except Exception as exc:  # noqa: BLE001
                if is_storage_full(exc):
                    refused = _storage_full_response(exc, label="request")
                else:
                    print(f"vapula: request failed ({type(exc).__name__})", file=sys.stderr)
                    refused = 500, {"Content-Type": "application/json"}, json.dumps({"error": "internal error"}).encode()
            if refused:
                self.close_connection = True  # the unread body must not be parsed as a request
                self._send(*refused)
                return self._drain()
            try:
                body = self.rfile.read(body_length(self.headers, request_limit(method, self.path)) or 0)
            except RequestError as exc:
                self.close_connection = True  # the unread body must not be parsed as a request
                return self._send(exc.status, {"Content-Type": "application/json"},
                                  json.dumps({"error": exc.message}).encode())
            try:
                status, headers, payload = app.handle(method, self.path, dict(self.headers), body,
                                                      connected=self._connected)
            except Exception as exc:  # noqa: BLE001
                if is_storage_full(exc):
                    status, headers, payload = _storage_full_response(exc, label="request")
                else:
                    print(f"vapula: request failed ({type(exc).__name__})", file=sys.stderr)
                    status, headers = 500, {"Content-Type": "application/json"}
                    payload = json.dumps({"error": "internal error"}).encode()
            self._send(status, headers, payload)

        def _connected(self):
            """False once the client has closed the connection (readable, with nothing to read)."""
            import select
            import socket
            try:
                readable, _, _ = select.select([self.connection], [], [], 0)
                return not readable or self.connection.recv(1, socket.MSG_PEEK) != b""
            except (OSError, ValueError):
                return False

        def _drain(self):
            """Read and discard the announced body (avatar-sized at most, briefly) so closing does not reset the reply."""
            try:
                left = min(body_length(self.headers, avatars.MAX_BODY), avatars.MAX_BODY)
            except RequestError:
                return
            old = self.connection.gettimeout()
            self.connection.settimeout(DRAIN_TIMEOUT)
            try:
                while left > 0:
                    chunk = self.rfile.read1(min(left, 65536))
                    if not chunk:
                        break
                    left -= len(chunk)
            except OSError:
                pass
            finally:
                self.connection.settimeout(old)

        def _send(self, status, headers, payload):
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _stream(self, thread_id, url):
            if not app.authed(dict(self.headers)) or app.store.thread(thread_id) is None:
                self.send_error(401 if not app.authed(dict(self.headers)) else 404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            alive = [True]

            def write(item):
                try:
                    line = ": keepalive\n\n" if item is None else f"data: {json.dumps(item)}\n\n"
                    self.wfile.write(line.encode())
                    self.wfile.flush()
                except OSError:
                    alive[0] = False

            app.stream(thread_id, _after(parse_qs(url.query)), write, lambda: alive[0])

        def do_GET(self):
            self._respond("GET")

        def do_POST(self):
            self._respond("POST")

        def do_PUT(self):
            self._respond("PUT")

        def do_DELETE(self):
            self._respond("DELETE")

        def log_message(self, fmt, *args):
            pass  # requests carry cookies; keep them out of the journal

    class Server(ThreadingHTTPServer):
        request_queue_size = SERVE_BACKLOG

    httpd = Server((host, port), Handler)
    if on_ready:
        on_ready(httpd)  # lets a caller shut the server down
    httpd.serve_forever()


def worker_server(host, port, routes, connections=WORKER_CONNECTIONS):
    """The worker-facing listener (FLEET_TEAM_MCP_HOST:FLEET_TEAM_MCP_PORT), bound but not yet serving.

    Only `routes` answer, each an exact path mapped to handle(method, path,
    headers, body, connected) -> (status, headers, payload); every other path
    is 404. *connected*() says whether the client still holds the connection
    open, so a long poll can stop, and keep what it would have sent, once
    nobody is left to answer. A request with more than one Authorization
    header reaches its route with none. The listener shares nothing with
    `serve`'s router, so a worker that reaches it never reaches the UI,
    /api/, /api/v1/ or /mcp. The caller runs serve_forever.

    Workers are untrusted, so an idle connection is dropped after
    WORKER_TIMEOUT seconds and at most `connections` are served at once;
    one more is answered 503 and closed. The timeout bounds each read and
    write on the socket, not a route's run, so a long poll (/team-mcp's
    read_inbox, up to 300 s) is answered whenever it returns.
    """
    import select
    import socket

    class Handler(BaseHTTPRequestHandler):
        timeout = WORKER_TIMEOUT

        def _connected(self):
            """False once the client has closed the connection (readable, with nothing to read)."""
            try:
                readable, _, _ = select.select([self.connection], [], [], 0)
                return not readable or self.connection.recv(1, socket.MSG_PEEK) != b""
            except (OSError, ValueError):
                return False

        def _headers(self):
            headers = dict(self.headers)
            if len(self.headers.get_all("Authorization") or ()) > 1:  # which one counts would be a guess
                headers = {k: v for k, v in headers.items() if k.lower() != "authorization"}
            return headers

        def _respond(self, method):
            if "Transfer-Encoding" in self.headers:
                self.close_connection = True  # a chunked body is never read, so never parsed as a request
                return self._error(411, "Content-Length required")
            try:
                body = self.rfile.read(body_length(self.headers) or 0)
            except RequestError as exc:
                self.close_connection = True  # the unread body must not be parsed as a request
                return self._error(exc.status, exc.message)
            req_path = urlsplit(self.path).path
            route = routes.get(req_path)
            if route is None:
                for prefix, handler in list(routes.items()):
                    if prefix.endswith("/") and req_path.startswith(prefix):
                        route = handler
                        break
            if route is None:
                return self._error(404, "not found")
            try:
                status, headers, payload = route(method, self.path, self._headers(), body, self._connected)
            except Exception as exc:  # noqa: BLE001
                if is_storage_full(exc):
                    status, headers, payload = _storage_full_response(exc, label="worker request")
                    return self._send(status, headers, payload)
                print(f"vapula: worker request failed ({type(exc).__name__})", file=sys.stderr)
                return self._error(500, "internal error")
            self._send(status, headers, payload)

        def _error(self, status, message):
            self._send(status, {"Content-Type": "application/json"}, json.dumps({"error": message}).encode())

        def _send(self, status, headers, payload):
            try:
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except OSError:  # the worker hung up first, as it may during a long poll
                self.close_connection = True

        def do_GET(self):
            self._respond("GET")

        def do_POST(self):
            self._respond("POST")

        def do_PUT(self):
            self._respond("PUT")

        def do_DELETE(self):
            self._respond("DELETE")

        def log_message(self, fmt, *args):
            pass  # requests carry worker tokens; keep them out of the journal

    def linger_close(request):
        """Close without resetting the reply away.

        The client may still be sending (a request after a refusal, or a body
        the handler never read), and bytes that arrive after close() make the
        kernel reset the connection, which the client sees as a broken pipe
        instead of the answer. So the write side is shut, and what the client
        still sends is read and dropped until it hangs up, for at most
        WORKER_LINGER seconds."""
        try:
            request.shutdown(socket.SHUT_WR)
            request.settimeout(WORKER_LINGER)
            deadline = time.monotonic() + WORKER_LINGER
            drained = 0
            while drained < 65536 and time.monotonic() < deadline:
                chunk = request.recv(4096)
                if not chunk:
                    break
                drained += len(chunk)
        except OSError:
            pass
        finally:
            request.close()

    def refuse(request):
        payload = json.dumps({"error": "too many connections"}).encode()
        try:
            request.settimeout(1)
            request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\n"
                            b"Connection: close\r\nContent-Length: %d\r\n\r\n%s" % (len(payload), payload))
        except OSError:
            pass
        linger_close(request)

    class Server(ThreadingHTTPServer):
        slots = threading.BoundedSemaphore(connections)
        # Refusals linger in their own threads, so the accept loop never
        # waits on a slow client; past this many at once, close outright.
        refusals = threading.BoundedSemaphore(WORKER_REFUSALS)

        def process_request(self, request, client_address):
            if not self.slots.acquire(blocking=False):
                if not self.refusals.acquire(blocking=False):
                    request.close()
                    return None

                def run():
                    try:
                        refuse(request)
                    finally:
                        self.refusals.release()

                threading.Thread(target=run, daemon=True).start()
                return None
            try:
                super().process_request(request, client_address)
            except BaseException:
                self.slots.release()
                raise

        def shutdown_request(self, request):
            linger_close(request)

        def process_request_thread(self, request, client_address):
            try:
                super().process_request_thread(request, client_address)
            finally:
                self.slots.release()

    return Server((host, port), Handler)
