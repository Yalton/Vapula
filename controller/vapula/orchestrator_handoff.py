"""Operation-map orchestrator handoff contract v1.0 (vap-b526.1).

Implements Vapula's side of ``specs/orchestrator-handoff.md`` (owned by ``example-owner/example-repo``):
- Work Order & Cancel Request schema validation and SemVer major-version negotiation.
- Extraction of fenced ```` ```json opmodel-handoff ```` blocks from job instructions.
- Canonical 6-state StatusReport projection (claimed, working, pr_open, done, blocked, cancelled).
- Ed25519 signed orchestrator orders for live sessions via ``adapters/coordination-bridge/mail_signing.py``.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

_SIGNING_LOAD_LOCK = threading.Lock()

CONTRACT_VERSION = "1.0"
SUPPORTED_MAJOR = 1
ORCHESTRATOR_NAME = "vapula"
WORK_ID_LIMIT = 200
BUDGET_CLASSES = frozenset({"local", "standard", "frontier"})
CANCEL_REASONS = frozenset({"approval_withdrawn", "node_removed", "superseded"})
TRACKER_KINDS = frozenset({"bead", "forgejo_issue"})
STATES = ("claimed", "working", "pr_open", "done", "blocked", "cancelled")

_FENCE_RE = re.compile(
    r"```json\s+opmodel-handoff\s*\n(.*?)\n```",
    re.DOTALL,
)
_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)(?:\.(\d+))?$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class HandoffError(ValueError):
    """Raised when a Work Order, Cancel Request, or signing operation violates the handoff contract."""

    def __init__(self, message: str, field: str = "handoff"):
        super().__init__(message)
        self.message = message
        self.field = field


def _check_version(version: Any) -> str:
    if not isinstance(version, str):
        raise HandoffError("contract_version must be a SemVer string", "contract_version")
    match = _SEMVER_RE.fullmatch(version.strip())
    if not match:
        raise HandoffError(f"invalid contract_version {version!r}", "contract_version")
    major = int(match.group(1))
    if major != SUPPORTED_MAJOR:
        raise HandoffError(
            f"unsupported contract_version major {major} (supported: {SUPPORTED_MAJOR}.x)",
            "contract_version",
        )
    return version.strip()


def _check_iso8601(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise HandoffError(f"{field} must be an ISO-8601 timestamp", field)
    try:
        datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise HandoffError(f"{field} is not a valid ISO-8601 timestamp: {exc}", field) from None
    return value.strip()


def _nonempty_str(data: dict[str, Any], field: str) -> str:
    val = data.get(field)
    if not isinstance(val, str) or not val.strip():
        raise HandoffError(f"{field} must be a non-empty string", field)
    return val.strip()


def parse_work_order(raw: dict[str, Any] | str) -> dict[str, Any]:
    """Validate a §3 Work Order dict (or JSON string). Unknown optional fields on 1.x are ignored."""
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise HandoffError(f"invalid work order JSON: {exc}") from None
    else:
        data = raw
    if not isinstance(data, dict):
        raise HandoffError("work order must be a JSON object")

    version = _check_version(data.get("contract_version"))
    work_id = _nonempty_str(data, "work_id")
    if len(work_id) > WORK_ID_LIMIT or not work_id.isprintable():
        raise HandoffError(
            f"work_id must be a printable string of at most {WORK_ID_LIMIT} characters",
            "work_id",
        )
    approval_id = _nonempty_str(data, "approval_id")
    title = _nonempty_str(data, "title")
    description = _nonempty_str(data, "description")
    repo = _nonempty_str(data, "repo")
    if not _REPO_RE.fullmatch(repo):
        raise HandoffError(f"repo must be owner/name, got {repo!r}", "repo")

    repos_raw = data.get("repos")
    if repos_raw is None:
        repos = [repo]
    else:
        if (not isinstance(repos_raw, list) or not repos_raw
                or not all(isinstance(r, str) and _REPO_RE.fullmatch(r) for r in repos_raw)):
            raise HandoffError("repos must be a non-empty list of owner/name strings", "repos")
        repos = list(repos_raw)
        if repo not in repos:
            repos.insert(0, repo)

    tracker_raw = data.get("tracker_ref")
    tracker_ref = None
    if tracker_raw is not None:
        if not isinstance(tracker_raw, dict):
            raise HandoffError("tracker_ref must be an object or null", "tracker_ref")
        kind = tracker_raw.get("kind")
        tid = tracker_raw.get("id")
        if kind not in TRACKER_KINDS or not isinstance(tid, str) or not tid.strip():
            raise HandoffError("tracker_ref needs kind ('bead'|'forgejo_issue') and non-empty id", "tracker_ref")
        tracker_ref = {"kind": kind, "id": tid.strip()}
        if isinstance(tracker_raw.get("url"), str) and tracker_raw["url"].strip():
            tracker_ref["url"] = tracker_raw["url"].strip()

    done_when_raw = data.get("done_when")
    if not isinstance(done_when_raw, dict):
        raise HandoffError("done_when must be an object with command", "done_when")
    command = done_when_raw.get("command")
    if not isinstance(command, str) or not command.strip():
        raise HandoffError("done_when.command must be a non-empty string", "done_when")
    done_when: dict[str, Any] = {"command": command.strip()}
    if isinstance(done_when_raw.get("live_check"), str) and done_when_raw["live_check"].strip():
        done_when["live_check"] = done_when_raw["live_check"].strip()

    goals_raw = data.get("goals")
    if (not isinstance(goals_raw, list) or not goals_raw
            or not all(isinstance(g, str) and g.strip() for g in goals_raw)):
        raise HandoffError("goals must be a non-empty list of strings", "goals")
    goals = [g.strip() for g in goals_raw]

    budget_class = data.get("budget_class")
    if budget_class not in BUDGET_CLASSES:
        raise HandoffError(
            f"budget_class must be one of {sorted(BUDGET_CLASSES)}", "budget_class"
        )

    git_authority_source = data.get("git_authority_source")
    if git_authority_source != ".fleet.json":
        raise HandoffError('git_authority_source must be ".fleet.json"', "git_authority_source")

    created_at = _check_iso8601(data.get("created_at"), "created_at")

    return {
        "contract_version": version,
        "work_id": work_id,
        "approval_id": approval_id,
        "title": title,
        "description": description,
        "repo": repo,
        "repos": repos,
        "tracker_ref": tracker_ref,
        "done_when": done_when,
        "goals": goals,
        "budget_class": budget_class,
        "git_authority_source": git_authority_source,
        "created_at": created_at,
    }


def extract_work_order(instruction: str | None) -> dict[str, Any] | None:
    """Extract and validate a fenced ```` ```json opmodel-handoff ```` block, or return None if absent."""
    if not isinstance(instruction, str):
        return None
    match = _FENCE_RE.search(instruction)
    if not match:
        return None
    return parse_work_order(match.group(1))


def format_work_order_task(work_order: dict[str, Any]) -> str:
    """Format a validated Work Order as a Vapula job instruction carrying the fenced handoff block."""
    order = parse_work_order(work_order)
    payload = json.dumps(order, indent=2, sort_keys=False)
    lines = [
        f"{order['title']}",
        "",
        order["description"],
        "",
        f"Verification command: `{order['done_when']['command']}`",
    ]
    if order["done_when"].get("live_check"):
        lines.append(f"Live check: {order['done_when']['live_check']}")
    lines += ["", "```json opmodel-handoff", payload, "```"]
    return "\n".join(lines)


def parse_cancel_request(raw: dict[str, Any] | str) -> dict[str, Any]:
    """Validate a §3 Cancel Request dict (or JSON string)."""
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise HandoffError(f"invalid cancel request JSON: {exc}") from None
    else:
        data = raw
    if not isinstance(data, dict):
        raise HandoffError("cancel request must be a JSON object")

    version = _check_version(data.get("contract_version"))
    work_id = _nonempty_str(data, "work_id")
    if len(work_id) > WORK_ID_LIMIT or not work_id.isprintable():
        raise HandoffError(
            f"work_id must be a printable string of at most {WORK_ID_LIMIT} characters",
            "work_id",
        )
    approval_id = _nonempty_str(data, "approval_id")
    reason = data.get("reason")
    if reason not in CANCEL_REASONS:
        raise HandoffError(f"reason must be one of {sorted(CANCEL_REASONS)}", "reason")
    requested_at = _check_iso8601(data.get("requested_at"), "requested_at")

    out: dict[str, Any] = {
        "contract_version": version,
        "work_id": work_id,
        "approval_id": approval_id,
        "reason": reason,
        "requested_at": requested_at,
    }
    if isinstance(data.get("note"), str) and data["note"].strip():
        out["note"] = data["note"].strip()
    return out


def map_job_state(job_view: dict[str, Any]) -> str:
    """Map a Vapula ``jobs.view()`` dict to one of the six canonical §5.1 states."""
    raw = (job_view.get("state") or "").strip().lower()
    pr_url = job_view.get("pr_url")
    pr_state = (job_view.get("pr_state") or "").strip().lower()

    if raw == "queued":
        return "claimed"
    if raw in {"starting", "planning", "running", "verifying", "publishing"}:
        return "working"
    if raw == "awaiting-ci":
        return "pr_open" if pr_url else "working"
    if raw == "merged":
        return "done"
    if raw == "done":
        if pr_url and pr_state == "open":
            return "pr_open"
        return "done"
    if raw in {"stopping", "stopped", "cancelled"}:
        return "cancelled"
    if raw in {"stalled", "needs-you", "usage-wait", "failed"}:
        return "blocked"
    return "working"


def _done_when_passed(job_view: dict[str, Any], state: str) -> bool:
    """True only when Vapula actually verified and landed the work (merged PR or met goal)."""
    if state != "done":
        return False
    raw = (job_view.get("state") or "").strip().lower()
    pr_state = (job_view.get("pr_state") or "").strip().lower()
    goal_outcome = (job_view.get("goal_outcome") or "").strip().lower()
    return raw == "merged" or pr_state == "merged" or goal_outcome in {"met", "already met"}


def project_status(
    job_view: dict[str, Any],
    *,
    work_id: str | None = None,
    history: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Project a Vapula ``jobs.view()`` dict into a §5.2 ``StatusReport``."""
    state = map_job_state(job_view)
    resolved_work_id = work_id or job_view.get("client_ref") or job_view.get("id") or ""
    url = job_view.get("url") or ""
    pr_url = job_view.get("pr_url") or None
    updated_at = job_view.get("updated_at") or job_view.get("created_at") or ""
    raw_reason = (job_view.get("reason") or "").strip()

    if state == "blocked":
        reason: str | None = raw_reason or f"job {job_view.get('state') or 'blocked'}"
    elif state == "cancelled":
        reason = raw_reason or "cancelled"
    else:
        reason = None

    done_when_passed = _done_when_passed(job_view, state)

    if history is not None:
        trail = list(history)
    else:
        trail = []
        created_at = job_view.get("created_at") or updated_at
        if created_at and state != "claimed":
            trail.append({"state": "claimed", "at": created_at, "url": url})
        entry_url = pr_url if state == "pr_open" and pr_url else url
        if updated_at:
            trail.append({"state": state, "at": updated_at, "url": entry_url})

    return {
        "contract_version": CONTRACT_VERSION,
        "work_id": resolved_work_id,
        "orchestrator": ORCHESTRATOR_NAME,
        "orchestrator_job_id": job_view["id"],
        "state": state,
        "updated_at": updated_at,
        "url": url,
        "pr_url": pr_url,
        "done_when_passed": done_when_passed,
        "reason": reason,
        "history": trail,
    }


def _load_mail_signing():
    """Import ``adapters/coordination-bridge/mail_signing.py`` by file path without mutating ``sys.path``."""
    adapter_dir = Path(__file__).resolve().parents[2] / "adapters" / "coordination-bridge"
    module_path = adapter_dir / "mail_signing.py"
    bridge_path = adapter_dir / "bridge.py"
    if not module_path.is_file() or not bridge_path.is_file():
        raise HandoffError(f"mail_signing module not found at {module_path}")
    cache_key = "_vapula_adapter_mail_signing"
    with _SIGNING_LOAD_LOCK:
        existing = sys.modules.get(cache_key)
        if existing is not None:
            return existing
        bridge_spec = importlib.util.spec_from_file_location("_vapula_adapter_bridge", bridge_path)
        signing_spec = importlib.util.spec_from_file_location(cache_key, module_path)
        if bridge_spec is None or bridge_spec.loader is None or signing_spec is None or signing_spec.loader is None:
            raise HandoffError("could not load mail_signing module")
        bridge_mod = importlib.util.module_from_spec(bridge_spec)
        bridge_spec.loader.exec_module(bridge_mod)
        prior_bridge = sys.modules.get("bridge")
        sys.modules["bridge"] = bridge_mod
        try:
            module = importlib.util.module_from_spec(signing_spec)
            sys.modules[cache_key] = module
            signing_spec.loader.exec_module(module)
            return module
        except Exception:
            sys.modules.pop(cache_key, None)
            raise
        finally:
            if prior_bridge is None:
                sys.modules.pop("bridge", None)
            else:
                sys.modules["bridge"] = prior_bridge


def sign_orchestrator_order(
    sender_session_id: str,
    recipient_session_id: str,
    order_or_body: dict[str, Any] | str,
    *,
    signer=None,
) -> dict[str, Any]:
    """Sign an orchestrator order for a live session using ``mail_signing.py`` (§6.3).

    Returns ``{"body": <text>, "metadata": {"keyId", "sentAt", "nonce", "signature"}}``
    ready for ``POST /api/v1/coordination/messages``. Fails closed if no Ed25519 signer
    is configured.
    """
    if not isinstance(sender_session_id, str) or not sender_session_id.strip():
        raise HandoffError("sender_session_id is required", "sender_session_id")
    if not isinstance(recipient_session_id, str) or not recipient_session_id.strip():
        raise HandoffError("recipient_session_id is required", "recipient_session_id")
    if isinstance(order_or_body, dict):
        body = format_work_order_task(order_or_body)
    elif isinstance(order_or_body, str) and order_or_body.strip():
        body = order_or_body
    else:
        raise HandoffError("order_or_body must be a Work Order dict or non-empty string", "body")

    if signer is None:
        mail_signing = _load_mail_signing()
        try:
            signer = mail_signing.configured_signer()
        except ValueError as exc:
            raise HandoffError(str(exc), "signing") from None
        if signer is None:
            raise HandoffError(
                "orchestrator mail signing key is not configured "
                "(set VAPULA_MAIL_SIGNING_KEY_FILE and VAPULA_MAIL_SIGNING_KEY_ID)",
                "signing",
            )
    metadata = signer(sender_session_id.strip(), recipient_session_id.strip(), body)
    return {"body": body, "metadata": metadata}
