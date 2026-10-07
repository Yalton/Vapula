"""Build OpenCode configuration for the fleet's OpenAI-compatible model proxy.

The configuration shape follows Open Inspect's server setup:
https://github.com/ColeMurray/background-agents/blob/1fdbd907c03fa6e9531f1896b8eb242ddef5fe25/packages/sandbox-runtime/src/sandbox_runtime/opencode_server.py
See OPEN_INSPECT_LICENSE.txt for the upstream MIT notice.
"""

from __future__ import annotations

import json
import os

# Why a permission request was refused; the model reads it as the tool error.
# Replying with a message lets the turn continue instead of stopping it.
REJECT_MESSAGE = ("No one can approve permission requests in this headless worker. "
                  "The request was refused; continue without it.")


def headless_permission() -> dict:
    """OpenCode permission rules that never `ask`.

    OpenCode 1.18 asks before a doom loop (the same tool call three times in
    a row), before reading `*.env`/`*.env.*`, and before touching a path
    outside the working directory. A fleet worker runs `opencode serve` with
    no one to answer, so an `ask` waits until the worker's deadline. Each
    rule is decided up front instead:

    - doom_loop: deny. OpenCode then ends the turn with the denial as the
      reply's error, so a stuck worker reports ERROR at once; allowing it
      would let the model repeat the call until the deadline.
    - read: allow, including `*.env`. The workspace is a throwaway checkout
      of the repository, which the worker can already read in full; the
      broker never writes credentials into it.
    - external_directory: deny. A worker's business is its checkout. OpenCode
      re-adds its own allow for its tool-output directory after these rules.

    These rules come after OpenCode's defaults, and the last matching rule
    wins, so the `"*"` rules replace the default `ask` ones.
    """
    return {"read": "allow", "doom_loop": "deny", "external_directory": "deny"}


# The fleet's self-hosted web search: SearXNG behind an HTTP MCP server on
# devhost (search/compose.yml). deploy.sh writes the URL to search.env once the
# service answers; unset, workers get no search entry at all.
SEARCH_MCP_ENV = "FLEET_SEARXNG_MCP_URL"
SEARCH_MCP_NAME = "searxng"  # OpenCode names its tools searxng_<tool>


def search_mcp() -> dict:
    """OpenCode `mcp` entries for the fleet's web search, or none when unset.

    A remote server, so the worker image needs no Node runtime for it. OAuth
    is off: OpenCode would otherwise probe the URL for an authorization
    server on start.
    """
    url = os.environ.get(SEARCH_MCP_ENV, "")
    if not url.startswith(("http://", "https://")):
        return {}
    return {SEARCH_MCP_NAME: {"type": "remote", "url": url, "oauth": False, "enabled": True}}


def local_mcp(*command: str) -> dict:
    """One OpenCode `mcp` entry for a server the worker starts over stdio."""
    return {"type": "local", "command": list(command), "enabled": True}


def mcp_servers() -> dict:
    """The `mcp` section of a worker that may write its checkout.

    The binaries, their caches and Serena's config (SERENA_HOME) are baked
    into worker-image/Dockerfile, so none needs the network to start.

    - serena: the `ide` context leaves file reads, shell and listing to
      OpenCode's own tools; no-memories and no-onboarding drop the memory
      tools. That leaves 15 tools, which matters on the local tiers' context.
      The image's serena_config.yml keeps Serena's project data out of the
      checkout and caps tool answers.
    - playwright: headless Chrome for Testing with its profile in memory.
      The worker runs without capabilities, so Chromium's sandbox cannot
      start; the container is the sandbox.
    - eyesol8: GUI programs and games in a private headless display. Only
      its xvfb backend runs here (no GPU), so display_start needs
      backend="xvfb", and a Godot game --rendering-driver opengl3.
    """
    return {
        "serena": local_mcp(
            "serena", "start-mcp-server", "--context", "ide", "--project", "/workspace",
            "--mode", "no-memories", "--mode", "no-onboarding",
            "--enable-web-dashboard", "false", "--open-web-dashboard", "false"),
        "playwright": local_mcp(
            "playwright-mcp", "--headless", "--browser", "chromium", "--isolated",
            "--no-sandbox", "--output-dir", "/tmp/playwright-mcp"),
        "eyesol8": local_mcp("eyesol8"),
    }


def local_model_config(
    model_id: str, base_url: str, *, context_tokens: int, output_tokens: int,
    api_key: str | None = None,
) -> str:
    """Return OPENCODE_CONFIG_CONTENT for a model behind Ollama or Headroom."""
    if not model_id or not base_url.startswith(("http://", "https://")):
        raise ValueError("model ID and HTTP model endpoint are required")
    if context_tokens <= 0 or output_tokens <= 0 or output_tokens >= context_tokens:
        raise ValueError("invalid model token limits")
    return json.dumps({
        "model": f"fleet/{model_id}",
        "provider": {
            "fleet": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "Local fleet",
                "options": {"baseURL": base_url.rstrip("/"), **({"apiKey": api_key} if api_key else {})},
                "models": {
                    model_id: {
                        "name": model_id,
                        "limit": {"context": context_tokens, "output": output_tokens},
                    }
                },
            }
        },
        "permission": headless_permission(),
        "mcp": {**mcp_servers(), **search_mcp()},
    })
