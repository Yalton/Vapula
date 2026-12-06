"""One launch contract for fleet workers, shared by the scanner and Vapula.

A frontier worker never holds a credential: it gets a per-worker broker grant
that is revoked whenever the worker stops. A failed launch revokes its grant
immediately and never lets the grant token escape in an error message.
"""

from __future__ import annotations

import re
import subprocess
import sys

from fleet import antigravity, broker_client, isolation, usage
from fleet import settings as fleet_settings

# ChatGPT-plan accounts reject the older *-codex models (probe, 2026-09-23).
# The settings file now names each agent's model; this is the default it migrates.
CODEX_MODEL = fleet_settings.CODEX_MODEL


def writable_names(names):
    """Validate the files a read-only worker may still write: plain names at the checkout root.

    Plain names only, so they read the same as an OpenCode permission pattern
    and a Claude Code path rule: no directories, globs or dot-only names.
    """
    names = tuple(names)
    for name in names:
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", name) or set(name) == {"."}:
            raise ValueError(f"not a plain file name at the checkout root: {name!r}")
    return names


class MissingAgentEngine(RuntimeError):
    """A launch with no agent engine: the fleet never runs a runtime's default model."""


def _engine_args(tier, engine):
    """The model (and, for a local provider, its endpoint) keyword arguments for one runtime."""
    if engine is None:
        raise MissingAgentEngine(f"no agent engine for {tier}; no worker runs on a model without an agent")
    known = tier in usage.PROVIDERS or tier in usage.LOCAL_TIERS
    provider = tier if known else "local"
    if engine.provider != provider:
        raise ValueError(f"engine for {engine.provider} cannot launch {provider}")
    if provider in usage.LOCAL_TIERS:
        return {"model": engine.model, "base_url": engine.endpoint}
    return {"model": engine.model}


def launched_model(tier, engine):
    """The model a launch on *tier* runs: its agent engine's."""
    if tier == "frontier":
        raise RuntimeError("tier:frontier must be resolved to a provider before launch")
    return _engine_args(tier, engine)["model"]


# The provider's own worker cap is full (Antigravity: antigravity.MAX_WORKERS). Callers
# wait on it like a busy local slot; it is never a failed launch.
ProviderBusy = antigravity.Busy


def _redact_error(exc: BaseException, *secrets: str | None) -> None:
    text = str(exc)
    leaked = [secret for secret in secrets if secret and secret in text]
    if leaked:
        for secret in leaked:
            text = text.replace(secret, "[redacted]")
        raise RuntimeError(text) from None


def _start_antigravity(workdir, prompt, *, name, models, limits, on_worker, on_launch):
    """An agy worker: no broker grant, since the worker holds its own Antigravity sign-in.

    *models* carries the model and, when set, agent_id, team_token (its MCP servers)
    and compute_env (VAPULA_URL/VAPULA_TOKEN for `vapula run`)."""
    from fleet import antigravity_worker
    # A quick look first, so a full cap records no container; antigravity_worker.start
    # claims the slot for certain, under the cap lock.
    if antigravity.running() >= antigravity.MAX_WORKERS:
        raise ProviderBusy(f"{antigravity.MAX_WORKERS} Antigravity worker(s) already running")
    if on_worker:
        on_worker(name)
    if on_launch:
        on_launch()
    extra = {key: models[key] for key in ("agent_id", "team_token", "state", "compute_env")
             if models.get(key) is not None}
    team_token = extra.get("team_token")
    compute_token = (extra.get("compute_env") or {}).get("VAPULA_TOKEN")
    try:
        return antigravity_worker.start(workdir, prompt, name=name, model=models["model"], **extra, **limits), ""
    except BaseException as exc:
        _redact_error(exc, team_token, compute_token)
        raise


# A grant's deadline when the worker's agent sets no time limit: the broker needs one.
NO_TIME_LIMIT_SECONDS = 30 * 24 * 3600


def grant_deadline(settings, agent_id):
    """Seconds the broker grant lives: the agent's max_runtime_minutes (vap-4vqk.7), else the
    repository's broker_deadline_seconds when the worker has no settings agent."""
    try:
        agent = fleet_settings.agent(agent_id) if agent_id else None
    except Exception:  # noqa: BLE001 - unreadable settings keep the repository's deadline
        agent = None
    if agent is None:
        return settings["broker_deadline_seconds"]
    return agent.max_runtime_minutes * 60 if agent.max_runtime_minutes else NO_TIME_LIMIT_SECONDS


def start(workdir, prompt, tier, *, settings, name, on_worker=None, on_launch=None,
          claude_state=None, read_only=False, writable=(), engine=None, team_token=None, agent_id=None,
          compute_env=None):
    """Launch one isolated worker; return it with its broker token ("" for local).

    Local (any non-subscription tier) and codex workers serve OpenCode
    (fleet/opencode_worker.py); claude workers run the Claude Code CLI
    (fleet/claude_worker.py), since the Claude subscription serves only Claude
    Code. antigravity workers run Google's agy (fleet/antigravity_worker.py)
    with no broker grant, at most antigravity.MAX_WORKERS at once (else
    ProviderBusy). ``frontier`` must be resolved to a provider before launch.

    *claude_state*: a controller-owned directory a Claude Code or agy worker keeps its
    session in, so the caller can resume it later (claude_worker.state_dir,
    antigravity_worker.state_dir).

    *read_only*: the worker may read the checkout but not change it, run
    commands or fetch from the web, except that it may write the plain files
    named in *writable* at the checkout root (a planner's plan file). Enforced
    by the agent's own permission system (OpenCode permission rules; Claude
    Code's tool list and dontAsk mode), not just asked for in the prompt.
    Worker launches leave it off and run as before.

    *engine*: the agent's fleet_settings.ResolvedEngine for this provider; its
    model (and, for local, its endpoint) replace the runtime's env defaults.
    Without one the launch is refused (MissingAgentEngine).

    *team_token*: a team worker's bearer token for /team-mcp, passed to its
    configuration builder; never logged, and redacted from a failed launch's error.

    *compute_env*: optional dict with VAPULA_URL and VAPULA_TOKEN for `vapula run`
    (writing workers only); VAPULA_TOKEN is redacted from a failed launch's error.
    """
    if tier == "frontier":
        raise RuntimeError("tier:frontier must be resolved to a provider before launch")
    if writable and not read_only:
        raise ValueError("writable files only narrow a read-only launch")
    # Passed only when set, so worker launches call the runtimes exactly as before.
    limits = {"read_only": True, "writable": writable_names(writable)} if read_only else {}
    models = _engine_args(tier, engine)
    if agent_id:
        models["agent_id"] = agent_id
    if team_token:
        models["team_token"] = team_token
    if compute_env and not read_only:
        models["compute_env"] = compute_env
    compute_token = (compute_env or {}).get("VAPULA_TOKEN") if not read_only else None
    if tier == "antigravity":
        return _start_antigravity(workdir, prompt, name=name, models={**models, "state": claude_state},
                                  limits=limits,
                                  on_worker=on_worker, on_launch=on_launch)
    # Imported per call: opencode_worker imports this module.
    from fleet import claude_worker, opencode_worker
    if tier not in usage.PROVIDERS:
        if on_worker:
            on_worker(name)
        if on_launch:
            on_launch()
        try:
            return opencode_worker.start(workdir, prompt, name=name, **models, **limits), ""
        except BaseException as exc:
            _redact_error(exc, team_token, compute_token)
            raise
    token = broker_client.register(name, tier, settings["broker_budget"], grant_deadline(settings, agent_id))
    try:
        if on_worker:
            on_worker(name)
        if on_launch:
            on_launch()
        if tier == "claude":
            extra = {"state": claude_state} if claude_state is not None else {}
            worker = claude_worker.start(workdir, prompt, name=name, token=token, **extra, **models, **limits)
        else:
            worker = opencode_worker.start(workdir, prompt, name=name, provider=tier, token=token,
                                           **models, **limits)
    except BaseException as exc:
        try:
            broker_client.revoke(name)
        except (broker_client.BrokerUnavailable, RuntimeError):
            pass
        # A failed `docker run` renders its argv, which carries the token.
        _redact_error(exc, token, team_token, compute_token)
        raise
    return worker, token


class StopFailed(RuntimeError):
    """The container could not be proven stopped; the grant was still revoked.

    *spent* is what the broker reported for the revoked grant, or None when the
    broker was unavailable, so a caller can still record the spend.
    """

    def __init__(self, message, spent=None):
        super().__init__(message)
        self.spent = spent


def stop_and_revoke(container, *, stop=None, require_revoke=False):
    """Stop a worker and end its broker grant; return what it spent, if known.

    *stop* defaults to isolation.stop_worker. If it raises RuntimeError the
    grant is revoked anyway and StopFailed carries the spend.
    """
    stop = stop or isolation.stop_worker
    stop_error = None
    try:
        stop(container)
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        stop_error = exc  # Revoke the grant, but never import an unquiesced checkout.
    spent = None
    try:
        spent = broker_client.revoke(container) or None
    except (broker_client.BrokerUnavailable, RuntimeError) as exc:
        print(f"  broker: could not revoke {container} ({exc})", file=sys.stderr)
        if require_revoke and not stop_error:
            raise RuntimeError(f"could not revoke {container}: {exc}") from exc
    if stop_error:
        raise StopFailed(str(stop_error), spent) from stop_error
    return spent
