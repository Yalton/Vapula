"""Authenticated remote MCP entries shared by the fleet's worker harnesses."""

from __future__ import annotations

import os


def servers(agent_id: str | None, *, harness: str) -> dict:
    """Return configured remote servers; never fall back to another agent's token."""
    if harness not in {"opencode", "claude", "antigravity"}:
        raise ValueError(f"unsupported MCP harness: {harness}")
    result = {}
    mlbox_url = os.environ.get("FLEET_MLBOX_MCP_URL", "")
    mlbox_token = os.environ.get("FLEET_MLBOX_MCP_TOKEN", "")
    if mlbox_url.startswith(("http://", "https://")) and mlbox_token:
        result["mlbox"] = _entry(harness, mlbox_url, mlbox_token)
    beelze_url = os.environ.get("FLEET_BEELZE_MCP_URL", "")
    token_key = f"FLEET_BEELZE_{agent_id.upper().replace('-', '_')}_TOKEN" if agent_id else ""
    beelze_token = os.environ.get(token_key, "") if token_key else ""
    if beelze_url.startswith(("http://", "https://")) and beelze_token:
        result["beelze"] = _entry(harness, beelze_url, beelze_token)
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
    2026-11-07 against a fake MCP server), so the token must be in the file itself.
    """
    return {"serverUrl": url, "headers": {"Authorization": f"Bearer {token}"}, "disabled": False}
