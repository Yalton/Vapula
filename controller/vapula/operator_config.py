"""Owner configuration edits from the authenticated Settings page.

The live service keeps using its startup config until it is restarted. A write
validates the whole candidate file first, retains fields outside this form,
and never returns password hashes or client credentials to the browser.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path

from vapula import config

EDITABLE = {"repos", "new_repo_org", "public_url", "team", "mcp_origins", "api_clients", "coordination"}
CLIENT_FIELDS = {"name", "contacts", "repos", "may_create_repo", "may_merge_review", "may_pass_usage_gate",
                 "callback_hosts", "max_open_jobs"}
PRINCIPAL_FIELDS = {"id", "repos", "scopes", "contacts", "beads_actor"}


class OperatorConfigError(ValueError):
    pass


class OperatorConfigConflict(RuntimeError):
    pass


def _read(path: Path):
    try:
        data = path.read_bytes()
        raw = json.loads(data)
    except (OSError, ValueError) as exc:
        raise OperatorConfigError(f"cannot read owner configuration: {exc}") from exc
    if not isinstance(raw, dict):
        raise OperatorConfigError("owner configuration must be an object")
    return raw, hashlib.sha256(data).hexdigest()


def view(path: Path, *, loaded_version: str | None = None):
    raw, version = _read(Path(path))
    coordination = raw.get("coordination") or {}
    public = {"repos": raw.get("repos", []), "new_repo_org": raw.get("new_repo_org", "fleet"),
              "public_url": raw.get("public_url", ""), "team": raw.get("team", {}),
              "mcp_origins": raw.get("mcp_origins", []),
              "api_clients": [{key: value for key, value in client.items() if key in CLIENT_FIELDS}
                              for client in raw.get("api_clients", [])],
              "coordination": {"enabled": coordination.get("enabled", False),
                               "heartbeat_seconds": coordination.get("heartbeat_seconds", 10),
                               "lease_seconds": coordination.get("lease_seconds", 30),
                               "principals": [{key: value for key, value in principal.items()
                                               if key in PRINCIPAL_FIELDS}
                                              for principal in coordination.get("principals", [])]}}
    return {"config": public,
            "version": version, "pending_restart": loaded_version is not None and version != loaded_version,
            "api_clients": [client.get("name") for client in raw.get("api_clients", [])
                            if isinstance(client, dict) and isinstance(client.get("name"), str)],
            "coordination_enabled": bool((raw.get("coordination") or {}).get("enabled")),
            "password_configured": bool(raw.get("password_scrypt")),
            "team_defaults": config.TEAM_LIMITS}


def save(path: Path, document: dict, version: str, *, agent_ids: set[str]):
    path = Path(path)
    if not isinstance(document, dict) or set(document) != EDITABLE:
        raise OperatorConfigError("owner settings must contain exactly the editable owner fields")
    raw, current = _read(path)
    if version != current:
        raise OperatorConfigConflict("owner settings changed elsewhere; reload and reapply")
    clients = document["api_clients"]
    coordination = document["coordination"]
    if not isinstance(clients, list) or not isinstance(coordination, dict) or set(coordination) != {
            "enabled", "heartbeat_seconds", "lease_seconds", "principals"} or not isinstance(
                coordination["principals"], list):
        raise OperatorConfigError("API clients and coordination must have their expected shapes")
    old_clients = {client.get("name"): client for client in raw.get("api_clients", [])}
    prepared_clients = []
    for client in clients:
        if not isinstance(client, dict) or set(client) - CLIENT_FIELDS or client.get("name") not in old_clients:
            raise OperatorConfigError("create API clients with the token action; existing clients must keep their name")
        # Omitted access fields take their documented defaults. Only credentials
        # stay server-owned when an existing client is edited.
        prepared_clients.append({key: value for key, value in old_clients[client["name"]].items()
                                 if key not in CLIENT_FIELDS} | client)
    old_coordination = raw.get("coordination") or {}
    old_principals = {p.get("id"): p for p in old_coordination.get("principals", [])}
    prepared_principals = []
    for principal in coordination["principals"]:
        if (not isinstance(principal, dict) or set(principal) - PRINCIPAL_FIELDS
                or principal.get("id") not in old_principals):
            raise OperatorConfigError("create coordination principals with the token action; existing ids never change")
        prepared_principals.append({key: value for key, value in old_principals[principal["id"]].items()
                                    if key not in PRINCIPAL_FIELDS} | principal)
    candidate = {**raw, **document, "api_clients": prepared_clients,
                 "coordination": {**old_coordination, **coordination, "principals": prepared_principals}}
    return _commit(path, candidate, current, agent_ids)


def _commit(path: Path, candidate: dict, current: str, agent_ids: set[str]):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w") as handle:
            os.fchmod(handle.fileno(), 0o600)
            json.dump(candidate, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        config.load(temporary, agent_ids=agent_ids)
        if _read(path)[1] != current:
            raise OperatorConfigConflict("owner settings changed elsewhere; reload and reapply")
        os.replace(temporary, path)
    except (config.ConfigError, OSError, ValueError) as exc:
        raise OperatorConfigError(str(exc)) from exc
    finally:
        temporary.unlink(missing_ok=True)
    return view(path)


def rotate_password(path: Path, version: str, current_password: str, new_password: str,
                    *, agent_ids: set[str]):
    path = Path(path)
    raw, current = _read(path)
    if version != current:
        raise OperatorConfigConflict("owner settings changed elsewhere; reload and reapply")
    if (not isinstance(current_password, str) or not isinstance(new_password, str)
            or not config.check_password(raw["password_scrypt"], current_password)):
        raise OperatorConfigError("current password is incorrect")
    if len(new_password) < 8 or len(new_password) > 1024:
        raise OperatorConfigError("new password must be 8-1024 characters")
    return _commit(path, {**raw, "password_scrypt": config.hash_password(new_password)}, current, agent_ids)


def mint_client(path: Path, version: str, spec: dict, *, agent_ids: set[str], rotate_secret=False):
    path = Path(path)
    raw, current = _read(path)
    if version != current:
        raise OperatorConfigConflict("owner settings changed elsewhere; reload and reapply")
    if not isinstance(spec, dict) or set(spec) - CLIENT_FIELDS or not isinstance(spec.get("name"), str):
        raise OperatorConfigError("API client needs a name and supported access fields")
    clients = list(raw.get("api_clients", []))
    old = next((c for c in clients if c["name"] == spec["name"]), None)
    token, digest = config.new_token()
    entry = {**(old or {}), **spec, "token_sha256": digest}
    secret = None
    if rotate_secret or not entry.get("callback_secret"):
        secret = entry["callback_secret"] = config.new_callback_secret()
    if old is not None:
        clients[clients.index(old)] = entry
    else:
        clients.append(entry)
    saved = _commit(path, {**raw, "api_clients": clients}, current, agent_ids)
    return {"settings": saved, "token": token, "callback_secret": secret}


def mint_principal(path: Path, version: str, spec: dict, *, agent_ids: set[str]):
    path = Path(path)
    raw, current = _read(path)
    if version != current:
        raise OperatorConfigConflict("owner settings changed elsewhere; reload and reapply")
    if not isinstance(spec, dict) or set(spec) - PRINCIPAL_FIELDS or not isinstance(spec.get("id"), str):
        raise OperatorConfigError("coordination principal needs an id and supported access fields")
    coordination = dict(raw.get("coordination") or {})
    principals = list(coordination.get("principals", []))
    old = next((p for p in principals if p["id"] == spec["id"]), None)
    token, digest = config.new_token()
    entry = {**(old or {}), **spec, "token_sha256": digest}
    if old is not None:
        principals[principals.index(old)] = entry
    else:
        principals.append(entry)
    coordination["principals"] = principals
    saved = _commit(path, {**raw, "coordination": coordination}, current, agent_ids)
    return {"settings": saved, "token": token}
