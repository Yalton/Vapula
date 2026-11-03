"""The scanner's side of the credential broker's admin socket.

The scanner mints a grant just before a frontier worker starts and revokes it
whenever that worker stops. It never sees an OAuth token; the worker token it
receives is handed straight to the container and never stored.
"""

from __future__ import annotations

import json
import os
import socket
from pathlib import Path

SOCKET = Path(os.environ.get("FLEET_BROKER_SOCKET",
                             str(Path.home() / "agent-fleet" / "broker" / "admin.sock")))
BROKER_URL = os.environ.get("FLEET_BROKER_URL", "http://172.17.0.1:8790")


class BrokerUnavailable(RuntimeError):
    """The broker's admin socket could not be reached."""


def call(request: dict, socket_path: Path | None = None, timeout: float = 10) -> dict:
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(timeout)
            client.connect(str(socket_path or SOCKET))
            client.sendall(json.dumps(request).encode() + b"\n")
            reply = json.loads(client.makefile().readline() or "null")
    except (OSError, ValueError) as exc:
        raise BrokerUnavailable(f"{exc.__class__.__name__}: {exc}") from None
    if not reply:
        # The connection closed without an answer: the broker is not serving.
        raise BrokerUnavailable("broker returned no reply")
    if not isinstance(reply, dict) or not reply.get("ok"):
        raise RuntimeError((reply if isinstance(reply, dict) else {}).get("error")
                           or "broker returned an invalid reply")
    return reply


def register(worker: str, provider: str, token_budget: int, deadline_seconds: int) -> str:
    return call({"op": "register", "worker": worker, "provider": provider,
                 "token_budget": token_budget, "deadline_seconds": deadline_seconds})["token"]


def revoke(worker: str) -> dict:
    # The broker waits up to broker.grants.REVOKE_WAIT (5 s) for the worker's
    # in-flight requests to settle, inside call()'s 10 s default timeout.
    return call({"op": "revoke", "worker": worker})["usage"]


def usage(timeout: float = 10) -> dict[str, dict]:
    """Each running worker's usage so far, by worker name (read-only)."""
    return call({"op": "usage"}, timeout=timeout)["grants"]


# A status poll makes up to eight vendor HTTP calls, 15 s timeout each (per
# provider: refresh, usage, refresh after a 401, usage again) -- 120 s at
# worst -- plus Antigravity's agy /usage run (FLEET_AGY_USAGE_TIMEOUT, 45 s).
# A poll that still times out degrades to no frontier capacity.
STATUS_TIMEOUT = 180


def status() -> dict:
    return call({"op": "status"}, timeout=STATUS_TIMEOUT)["providers"]


def forget_usage(provider: str) -> None:
    """Make the broker poll *provider*'s usage afresh: a worker just hit its limit."""
    call({"op": "forget-usage", "provider": provider})


def models(provider: str = "claude", timeout: float = 15) -> list[dict]:
    """The provider's models as [{"id", "name"}], listed by the broker with its own credentials."""
    return call({"op": "models", "provider": provider}, timeout=timeout)["models"]


def worker_env(provider: str, token: str) -> dict[str, str]:
    """The only credential-related environment a Claude Code worker receives.

    Codex workers get the grant inside their OpenCode configuration instead
    (opencode_worker.config).
    """
    if provider != "claude":
        raise ValueError(f"no worker environment for {provider}")
    return {"ANTHROPIC_BASE_URL": BROKER_URL, "ANTHROPIC_AUTH_TOKEN": token}
