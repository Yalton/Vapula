"""Authenticated remote MCP entries shared by the fleet's worker harnesses.

Any environment variable matching ``FLEET_<NAME>_MCP_URL`` (other than the
built-in ``SEARXNG`` and ``TEAM`` endpoints) registers a remote MCP server
named ``<name>`` (lowercased, ``_`` replaced with ``-``).

Authentication uses either a per-agent token
``FLEET_<NAME>_<AGENT_ID>_TOKEN`` (agent ID uppercased, ``-`` replaced with
``_``) or a shared token ``FLEET_<NAME>_MCP_TOKEN``. Per-agent tokens never
fall back to another agent's token.
"""

from __future__ import annotations

import os
import re

_URL_KEY = re.compile(r"^FLEET_([A-Z0-9][A-Z0-9_]*)_MCP_URL$")
# Internal MCP endpoints managed directly by the harnesses (unauthenticated or per-job).
_RESERVED = frozenset({"SEARXNG", "TEAM"})


def servers(agent_id: str | None, *, harness: str) -> dict:
    """Return configured remote servers; never fall back to another agent's token."""
    if harness not in {"opencode", "claude", "antigravity"}:
        raise ValueError(f"unsupported MCP harness: {harness}")
    agent_slug = agent_id.upper().replace("-", "_") if agent_id else ""
    result = {}
    for key in sorted(os.environ):
        match = _URL_KEY.fullmatch(key)
        if not match:
            continue
        raw_name = match.group(1)
        if raw_name in _RESERVED:
            continue
        url = os.environ.get(key, "")
        if not url.startswith(("http://", "https://")):
            continue
        token = ""
        if agent_slug:
            token = os.environ.get(f"FLEET_{raw_name}_{agent_slug}_TOKEN", "")
        if not token:
            token = os.environ.get(f"FLEET_{raw_name}_MCP_TOKEN", "")
        if not token:
            continue
        name = raw_name.lower().replace("_", "-")
        result[name] = _entry(harness, url, token)
    return result


def _entry(harness: str, url: str, token: str) -> dict:
    if harness == "antigravity":
        return antigravity_entry(url, token)
    entry = {"type": "remote" if harness == "opencode" else "http", "url": url,
             "headers": {"Authorization": f"Bearer {token}"}}
    if harness == "opencode":
        entry.update(oauth=False, enabled=True)
    return entry


def antigravity_entry(url: str, token: str) -> dict:
    """An http server in agy's mcp_config.json, as `agy mcp add --header` writes it (agy 1.4.12).

    agy sends the header text as written: a ${VAR} in it is not expanded (checked
    against a fake MCP server), so the token must be in the file itself.
    """
    return {"serverUrl": url, "headers": {"Authorization": f"Bearer {token}"}, "disabled": False}
