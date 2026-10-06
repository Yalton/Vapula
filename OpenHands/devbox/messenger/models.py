"""The model names an OpenAI-compatible local endpoint serves, for the settings page."""

from __future__ import annotations

import functools
import json
import threading
import time
import urllib.request

# Codex's list is fixed: no endpoint lists what a ChatGPT-plan login may use. Extend here.
CODEX_MODELS = [{"id": "gpt-5.6-terra", "name": "GPT-5.6 Terra"}]
CLAUDE_ALIASES = ("opus", "sonnet", "haiku")  # the claude CLI turns these into a full id
CLAUDE_TTL, CLAUDE_FAILURE_TTL = 300.0, 30.0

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
            return {"models": [{"id": n, "name": n} for n in cached[1]], "error": ""}
        try:
            names = list(self._fetch(endpoint))
        except Exception as exc:  # noqa: BLE001 - the page shows the error and a free-text field
            return {"models": [], "error": f"could not list models: {str(exc)[:200]}"}
        self._cache[endpoint] = (self._clock(), names)
        return {"models": [{"id": n, "name": n} for n in names], "error": ""}


def short_name(name):
    """"Claude Opus 5.5" -> "Opus 5.5", for the contact labels."""
    return name.removeprefix("Claude ") or name


class FrontierModels:
    """The claude and codex model lists, and the display names behind the contact labels.

    Claude's list comes from the broker (fetch), cached for CLAUDE_TTL and a
    failure for CLAUDE_FAILURE_TTL. label() only ever reads the cache (the
    last good list, however old), so building /api/contacts never waits on
    the network; warm() refreshes it on a background thread.
    """

    def __init__(self, fetch=None, clock=time.monotonic):
        self._default_fetch = fetch is None
        self._fetch, self._clock = fetch or self._broker_models, clock
        self._lock = threading.Lock()
        self._fetching = threading.Lock()  # one broker fetch in flight; waiters re-check freshness
        self._good = None  # last good claude list
        self._until = 0.0  # when the cache (good or failed) is next due
        self._error = ""
        self._warming = False

    @staticmethod
    def _broker_models(provider, socket_path=None):
        from fleet import broker_client
        return broker_client.call({"op": "models", "provider": provider}, socket_path, timeout=15)["models"]

    def _stale(self):
        return self._clock() >= self._until

    def _refresh(self, fetch=None):
        """Fetch if still due once the fetch lock is ours; whoever waited reuses the result."""
        with self._fetching:
            if self._stale():
                self._fetch_now(fetch or self._fetch)

    def _fetch_now(self, fetch):
        try:
            found = [{"id": m["id"], "name": m.get("name") or m["id"]} for m in fetch("claude")]
        except Exception as exc:  # noqa: BLE001 - the page shows the error and a free-text field
            with self._lock:
                self._error, self._until = f"could not list models: {str(exc)[:200]}", self._clock() + CLAUDE_FAILURE_TTL
            return
        with self._lock:
            self._good, self._error, self._until = found, "", self._clock() + CLAUDE_TTL

    def claude(self):
        """{"models": [...], "error": ""}: the aliases whose family exists, then the broker's models."""
        if self._stale():
            self._refresh()
        with self._lock:
            good, error = self._good, self._error
        if error:  # a failure is reported even when an older list is still known; that list stays usable
            return {"models": self._with_aliases(good) if good else [], "error": error}
        return {"models": self._with_aliases(good or []), "error": ""}

    @staticmethod
    def _family(good, alias):
        return next((m for m in good if m["id"].startswith(f"claude-{alias}-")), None)

    def _with_aliases(self, good):
        aliases = []
        for alias in CLAUDE_ALIASES:
            found = self._family(good, alias)
            if found:
                aliases.append({"id": alias, "name": f"Latest {alias.capitalize()} (now {found['name']})"})
        return aliases + list(good)

    def codex(self):
        return {"models": [dict(m) for m in CODEX_MODELS], "error": ""}

    def warm(self):
        """Refresh the claude list in the background if it is due; never blocks the caller."""
        with self._lock:
            if self._warming or not self._stale():
                return
            self._warming = True

        fetch = self._fetch
        if self._default_fetch:  # a thread that outlives its caller must not read the socket later
            from fleet import broker_client
            fetch = functools.partial(self._broker_models, socket_path=broker_client.SOCKET)

        def run():
            try:
                self._refresh(fetch)
            finally:
                with self._lock:
                    self._warming = False
        threading.Thread(target=run, daemon=True).start()

    def label(self, provider, model):
        """A short display name for *model* from the cache, or None when it is not known."""
        if provider == "codex":
            return next((m["name"] for m in CODEX_MODELS if m["id"] == model), None)
        if provider != "claude":
            return None
        with self._lock:
            good = self._good
        if not good:
            return None
        if model in CLAUDE_ALIASES:
            found = self._family(good, model)
            return f"{short_name(found['name'])} (latest)" if found else None
        found = next((m for m in good if m["id"] == model), None)
        return short_name(found["name"]) if found else None
