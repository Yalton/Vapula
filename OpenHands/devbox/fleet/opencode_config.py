"""Build OpenCode configuration for the fleet's OpenAI-compatible model proxy.

The configuration shape follows Open Inspect's server setup:
https://github.com/ColeMurray/background-agents/blob/1fdbd907c03fa6e9531f1896b8eb242ddef5fe25/packages/sandbox-runtime/src/sandbox_runtime/opencode_server.py
See OPEN_INSPECT_LICENSE.txt for the upstream MIT notice.
"""

from __future__ import annotations

import json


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
    })
