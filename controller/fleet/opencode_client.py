"""Small HTTP/SSE client for the OpenCode server in a fleet worker.

Adapted from Open Inspect:
https://github.com/ColeMurray/background-agents/blob/1fdbd907c03fa6e9531f1896b8eb242ddef5fe25/packages/sandbox-runtime/src/sandbox_runtime/harness/opencode_client.py
See OPEN_INSPECT_LICENSE.txt for the upstream MIT notice.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import json
from typing import Any

import httpx


class OpenCodeClient:
    def __init__(self, base_url: str, *, username: str, password: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.http = httpx.AsyncClient(
            auth=httpx.BasicAuth(username, password),
            timeout=httpx.Timeout(30, connect=5),
        )

    async def aclose(self) -> None:
        await self.http.aclose()

    async def create_session(self) -> str:
        response = await self.http.post(f"{self.base_url}/session", json={})
        response.raise_for_status()
        session_id = response.json().get("id")
        if not isinstance(session_id, str) or not session_id:
            raise RuntimeError("OpenCode returned no session ID")
        return session_id

    async def session_exists(self, session_id: str) -> bool:
        response = await self.http.get(f"{self.base_url}/session/{session_id}")
        if response.status_code == 404:
            return False
        response.raise_for_status()
        return True

    async def post_prompt(self, session_id: str, body: dict[str, Any]) -> None:
        response = await self.http.post(
            f"{self.base_url}/session/{session_id}/prompt_async", json=body
        )
        response.raise_for_status()

    async def abort(self, session_id: str) -> None:
        response = await self.http.post(f"{self.base_url}/session/{session_id}/abort")
        response.raise_for_status()

    async def dispose_instance(self) -> None:
        """Drop the server's in-memory state for its directory; stored sessions remain.

        OpenCode rebuilds the instance on the next request. Open event streams
        go silent, so subscribe again afterwards.
        """
        response = await self.http.post(f"{self.base_url}/instance/dispose")
        response.raise_for_status()

    async def reject_permission(self, request_id: str, message: str) -> None:
        """Refuse a pending permission request; *message* reaches the model."""
        response = await self.http.post(f"{self.base_url}/permission/{request_id}/reply",
                                        json={"reply": "reject", "message": message})
        response.raise_for_status()

    async def messages(self, session_id: str) -> list[dict[str, Any]]:
        response = await self.http.get(f"{self.base_url}/session/{session_id}/message")
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, list):
            raise RuntimeError("OpenCode returned invalid messages")
        return result

    async def session_status(self, session_id: str) -> dict[str, Any] | None:
        """OpenCode lists a session only while it is busy or retrying."""
        response = await self.http.get(f"{self.base_url}/session/status")
        response.raise_for_status()
        statuses = response.json()
        if not isinstance(statuses, dict):
            raise RuntimeError("OpenCode returned invalid session statuses")
        status = statuses.get(session_id)
        if status is not None and not isinstance(status, dict):
            raise RuntimeError("OpenCode returned invalid session status")
        return status

    async def events(self, *, inactivity_timeout: float = 60) -> AsyncIterator[dict[str, Any]]:
        """Yield decoded LF-framed SSE data; silence has a bounded timeout."""
        if inactivity_timeout <= 0:
            raise ValueError("inactivity timeout must be positive")
        timeout = httpx.Timeout(None, connect=5)
        stream = self.http.stream("GET", f"{self.base_url}/event", timeout=timeout)
        # Opening the stream includes waiting for response headers. Bound that
        # wait separately so no timeout context remains active across yields.
        async with asyncio.timeout(inactivity_timeout):
            response = await stream.__aenter__()
        try:
            response.raise_for_status()
            buffer = ""
            chunks = response.aiter_text()
            while True:
                # The deadline must end before yield: the caller may await other
                # work between events, and that work is not SSE inactivity.
                try:
                    async with asyncio.timeout(inactivity_timeout):
                        chunk = await anext(chunks)
                except StopAsyncIteration:
                    return
                buffer += chunk
                while "\n\n" in buffer:
                    frame, buffer = buffer.split("\n\n", 1)
                    data = "\n".join(
                        line[5:].lstrip() for line in frame.split("\n") if line.startswith("data:")
                    )
                    if not data:
                        continue
                    try:
                        event = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(event, dict):
                        yield event
        finally:
            await stream.__aexit__(None, None, None)
