"""The model names an OpenAI-compatible local endpoint serves, for the settings page."""

from __future__ import annotations

import json
import time
import urllib.request

MAX_LISTING = 1_000_000  # bytes; a model list is a few KB, anything bigger is a bad endpoint


def fetch_models(endpoint, timeout=5):
    """Sorted unique model ids from GET {endpoint}/models; raises on any failure."""
    request = urllib.request.Request(f"{endpoint.rstrip('/')}/models")
    if "8787" in endpoint:
        request.add_header("Authorization", "Bearer headroom-local")  # Headroom's local key
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read(MAX_LISTING + 1)
    if len(body) > MAX_LISTING:
        raise ValueError("model list reply too large")
    data = json.loads(body)
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError("no model list in the reply")
    return sorted({item["id"] for item in items if isinstance(item, dict) and isinstance(item.get("id"), str)})


class ModelList:
    """fetch_models, cached per endpoint for *ttl* seconds; a failure is never cached."""

    def __init__(self, fetch=fetch_models, ttl=60.0, clock=time.monotonic):
        self._fetch, self._ttl, self._clock = fetch, ttl, clock
        self._cache = {}  # endpoint -> (at, models)

    def get(self, endpoint):
        cached = self._cache.get(endpoint)
        if cached and self._clock() - cached[0] < self._ttl:
            return {"models": cached[1], "error": ""}
        try:
            names = list(self._fetch(endpoint))
        except Exception as exc:  # noqa: BLE001 - the page shows the error and a free-text field
            return {"models": [], "error": f"could not list models: {str(exc)[:200]}"}
        self._cache[endpoint] = (self._clock(), names)
        return {"models": names, "error": ""}
