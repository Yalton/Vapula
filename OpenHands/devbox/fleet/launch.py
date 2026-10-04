"""One launch contract for fleet workers, shared by the scanner and the messenger.

A frontier worker never holds a credential: it gets a per-worker broker grant
that is revoked whenever the worker stops. A failed launch revokes its grant
immediately and never lets the grant token escape in an error message.
"""

from __future__ import annotations

import os
import sys

from fleet import broker_client, isolation, usage

# Nemotron 3.5 Lightning, ggml-org Q4_0 pulled from Hugging Face through ollama.
# Chosen on measurement, 2026-09-10: fastest of five models on the same issue
# (59s), second-lowest prompt tokens, and 524,288 tokens of fully resident
# context against 131,072 for the next best. See devhost-agents-runbook.md.
# The `nemotron-lightning:128k` tag is the same weights with num_ctx 131072 set
# in its Modelfile; the plain tag runs at ollama's default window, because the
# OpenAI-compatible API cannot request one. Switched 2026-10-03 after a spike:
# 3/3 verified on the calculator task, fewer calls and tokens, and it stays
# fully resident on the 4090 (18.2 of 18.2 GiB in VRAM).
MODEL = "openai/nemotron-lightning:128k"
LLM_BASE_URL = "http://172.17.0.1:8787/v1"
# The local tier runs OpenCode over ACP: on a real multi-file Allstotle issue
# (#4) the 2026-10-03 spike gave OpenCode 3/3 against CodeAct 1/3.
OPENCODE_MODEL = "fleet/nemotron-lightning:128k"
# ChatGPT-plan accounts reject the older *-codex models (probe, 2026-09-23).
CODEX_MODEL = "gpt-5.6-terra"


def agent_settings(tier, used=None):
    """The agent configuration for a tier.

    ACP shapes taken from ~/.openhands/agent-profiles/claude-fleet.json and
    codex-fleet.json, verified 2026-09-11. `frontier` resolves here rather than
    at claim time, so the choice reflects the window as it is at launch. An
    unrecognised tier, or a frontier tier with no capacity left, falls back to
    the local harness rather than to a paid one: neither a typo in .fleet.json nor
    a spent subscription should cost money.
    """
    if tier == "frontier":
        tier = usage.choose_provider(used or {}) or "local"
    if tier == "claude":
        return {"agent_kind": "acp", "acp_server": "claude-code", "acp_command": ["claude-agent-acp"],
                "acp_model": "opus", "acp_prompt_timeout": 1800.0,
                "acp_startup_timeout": 90.0}
    if tier == "codex":
        return {"agent_kind": "acp", "acp_server": "codex", "acp_command": ["codex-acp"],
                "acp_model": CODEX_MODEL, "acp_prompt_timeout": 1800.0,
                "acp_startup_timeout": 90.0}
    return {"agent_kind": "acp", "acp_server": "opencode", "acp_command": ["opencode", "acp"],
            "acp_model": OPENCODE_MODEL, "acp_prompt_timeout": 1800.0,
            "acp_startup_timeout": 120.0}


def worker_payload(prompt, tier, used, max_iterations):
    """Build the request accepted by a disposable worker."""
    if tier == "frontier":
        raise RuntimeError("tier:frontier must be resolved to a provider before launch")
    return {
        "max_iterations": max_iterations,
        "agent_settings": agent_settings(tier, used),
        "initial_message": {"role": "user", "content": [{"type": "text", "text": prompt}], "run": False},
    }


def claude_code_direct():
    """Whether claude-tier workers run the Claude Code CLI itself, not agent-server.

    The Claude subscription serves only Claude Code, so this tier cannot join
    FLEET_OPENCODE_TIERS. Read per call, like opencode_tiers.
    """
    return os.environ.get("FLEET_CLAUDE_RUNTIME") == isolation.CLAUDE_CODE


def opencode_tiers():
    """Tiers whose workers serve OpenCode directly instead of behind agent-server.

    "local" covers every non-subscription tier. Read per call so one process
    (the scanner, through its unit) can switch without affecting another that
    shares this module (the messenger).
    """
    return {tier.strip() for tier in os.environ.get("FLEET_OPENCODE_TIERS", "").split(",") if tier.strip()}


def start(workdir, prompt, tier, *, used, max_iterations, settings, name,
          on_worker=None, on_launch=None, claude_state=None):
    """Launch one isolated worker; return it with its broker token ("" for local).

    *claude_state*: a controller-owned directory a Claude Code worker keeps its
    session in, so the caller can resume it later (claude_worker.state_dir).
    """
    body = worker_payload(prompt, tier, used, max_iterations)
    if tier not in usage.PROVIDERS:
        if on_worker:
            on_worker(name)
        if on_launch:
            on_launch()
        if "local" in opencode_tiers():
            from fleet import opencode_worker  # Needs httpx; agent-server launches do not.
            return opencode_worker.start(workdir, prompt, name=name), ""
        return isolation.start_worker(workdir, body, name=name), ""
    token = broker_client.register(name, tier, settings["broker_budget"],
                                   settings["broker_deadline_seconds"])
    try:
        if on_worker:
            on_worker(name)
        if on_launch:
            on_launch()
        if tier in opencode_tiers():
            from fleet import opencode_worker
            worker = opencode_worker.start(workdir, prompt, name=name, provider=tier, token=token)
        elif tier == "claude" and claude_code_direct():
            from fleet import claude_worker
            extra = {"state": claude_state} if claude_state is not None else {}
            worker = claude_worker.start(workdir, prompt, name=name, token=token, **extra)
        else:
            worker = isolation.start_worker(workdir, body, name=name,
                                            env=broker_client.worker_env(tier, token))
    except BaseException as exc:
        try:
            broker_client.revoke(name)
        except (broker_client.BrokerUnavailable, RuntimeError):
            pass
        # A failed `docker run` renders its argv, which carries the token.
        if token in str(exc):
            raise RuntimeError(str(exc).replace(token, "[redacted]")) from None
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


def stop_and_revoke(container, *, stop=None):
    """Stop a worker and end its broker grant; return what it spent, if known.

    *stop* defaults to isolation.stop_worker. If it raises RuntimeError the
    grant is revoked anyway and StopFailed carries the spend.
    """
    stop = stop or isolation.stop_worker
    stop_error = None
    try:
        stop(container)
    except RuntimeError as exc:
        stop_error = exc  # Revoke the grant, but never import an unquiesced checkout.
    spent = None
    try:
        spent = broker_client.revoke(container) or None
    except (broker_client.BrokerUnavailable, RuntimeError) as exc:
        print(f"  broker: could not revoke {container} ({exc})", file=sys.stderr)
    if stop_error:
        raise StopFailed(str(stop_error), spent) from stop_error
    return spent
