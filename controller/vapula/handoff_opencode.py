"""Start one OpenCode v2 sender with no direct writable project mount."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import time

import httpx

from fleet.opencode_docker import OpenCodeDockerWorker, start_opencode_worker
from vapula.handoff_runner import HandoffRunner, RunnerError, _docker


async def start_sender(runner: HandoffRunner, gate_id: str, workspace: str | Path,
                       image: str, broker_dir: str | Path, token: str,
                       plugin_dir: str | Path, config: dict, *, network: str | None = None,
                       name: str | None = None, password: str | None = None):
    """Return (worker, session_id); retain the gate if initialization fails."""
    if config.get("mcp") or config.get("plugins"):
        raise RunnerError("strict sender needs a reviewed plugin and no MCP tools")
    runner.require_open_workspace(gate_id, workspace)
    image_id = _docker("image", "inspect", "--format", "{{.Id}}", image).stdout.strip()
    if not image_id.startswith("sha256:"):
        raise RunnerError("OpenCode image has no immutable ID")
    worker = await start_opencode_worker(
        workspace, json.dumps(config), image=image_id, handoff_socket_dir=broker_dir,
        handoff_token=token, handoff_plugin=plugin_dir, network=network,
        name=name, password=password)
    try:
        session = await bind_worker(runner, gate_id, worker)
        return worker, session
    except BaseException:
        await worker.stop()
        raise


async def bind_worker(runner: HandoffRunner, gate_id: str, worker: OpenCodeDockerWorker):
    """Verify the reviewed plugin, then bind one real OpenCode session."""
    existing = runner.session(gate_id)
    async with httpx.AsyncClient(auth=("opencode", worker.password), timeout=15) as http:
        params = {"location[directory]": "/workspace"}
        if existing:
            found = await http.get(worker.endpoint + "/api/session/" + existing, params=params)
            found.raise_for_status()
            session = found.json()["data"]
        else:
            created = await http.post(worker.endpoint + "/api/session", params=params, json={})
            created.raise_for_status()
            session = created.json()["data"]
        if session.get("location", {}).get("directory") != "/workspace":
            raise RunnerError("OpenCode session is outside the isolated workspace")
        deadline = time.monotonic() + 10
        while True:
            plugins = await http.get(worker.endpoint + "/api/plugin", params=params)
            plugins.raise_for_status()
            matching = [row for row in plugins.json()["data"]
                        if row.get("id") == "vapula.coordination.server"]
            if len(matching) == 1 and matching[0].get("state", {}).get("status") == "active":
                break
            if matching and matching[0].get("state", {}).get("status") == "error":
                raise RunnerError(f"handoff OpenCode plugin failed: {matching[0]['state']}")
            if time.monotonic() >= deadline:
                raise RunnerError("handoff OpenCode plugin did not become active")
            await asyncio.sleep(.1)
        others = [row.get("id") for row in plugins.json()["data"]
                  if row.get("source", {}).get("type") != "builtin" and
                  row.get("id") != "vapula.coordination.server"]
        if others:
            raise RunnerError(f"unreviewed OpenCode plugins loaded: {others}")
        runner.bind_session(gate_id, session["id"])
        return session["id"]
