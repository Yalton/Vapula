"""One launch contract for fleet workers, shared by the scanner and the messenger.

A frontier worker never holds a credential: it gets a per-worker broker grant
that is revoked whenever the worker stops. A failed launch revokes its grant
immediately and never lets the grant token escape in an error message.
"""

from __future__ import annotations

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


def agent_settings(tier, used=None):
    """The Canvas agent configuration for a tier.

    ACP shapes taken from ~/.openhands/agent-profiles/claude-fleet.json and
    codex-fleet.json, verified 2026-09-11. `frontier` resolves here rather than
    at claim time, so the choice reflects the window as it is at launch. An
    unrecognised tier, or a frontier tier with no capacity left, falls back to
    the local model rather than to a paid one: neither a typo in .fleet.json nor
    a spent subscription should cost money.
    """
    if tier == "frontier":
        tier = usage.choose_provider(used or {}) or "local"
    if tier == "claude":
        return {"agent_kind": "acp", "acp_server": "claude-code", "acp_command": ["claude-agent-acp"],
                "acp_model": "opus", "acp_prompt_timeout": 1800.0,
                "acp_startup_timeout": 90.0}
    if tier == "codex":
        # ChatGPT-plan accounts reject the older *-codex models (probe, 2026-09-23).
        return {"agent_kind": "acp", "acp_server": "codex", "acp_command": ["codex-acp"],
                "acp_model": "gpt-5.6-terra", "acp_prompt_timeout": 1800.0,
                "acp_startup_timeout": 90.0}
    return {
        "agent_kind": "openhands",
        "agent": "CodeActAgent",
        "llm": {"model": MODEL,
                "base_url": LLM_BASE_URL, "api_key": "headroom-local"},
        # Condense on tokens. The default triggers only at 240 events, which
        # never happens before ollama's 32K window is blown and the request
        # is silently truncated.
        "condenser": {"condenser_kind": "llm_summarizing", "enabled": True,
                      "max_tokens": 22000, "max_size": 80, "keep_first": 2},
    }


def worker_payload(prompt, tier, used, max_iterations):
    """Build the request accepted by a disposable worker."""
    if tier == "frontier":
        raise RuntimeError("tier:frontier must be resolved to a provider before launch")
    return {
        "max_iterations": max_iterations,
        "agent_settings": agent_settings(tier, used),
        "initial_message": {"role": "user", "content": [{"type": "text", "text": prompt}], "run": False},
    }


def start(workdir, prompt, tier, *, used, max_iterations, settings, name,
          on_worker=None, on_launch=None):
    """Launch one isolated worker; return it with its broker token ("" for local)."""
    body = worker_payload(prompt, tier, used, max_iterations)
    if tier not in usage.PROVIDERS:
        if on_worker:
            on_worker(name)
        if on_launch:
            on_launch()
        return isolation.start_worker(workdir, body, name=name), ""
    token = broker_client.register(name, tier, settings["broker_budget"],
                                   settings["broker_deadline_seconds"])
    try:
        if on_worker:
            on_worker(name)
        if on_launch:
            on_launch()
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
