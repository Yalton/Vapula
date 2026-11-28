"""The model names an OpenAI-compatible local endpoint serves, for the settings page."""

from __future__ import annotations

import functools
import json
import shlex
import subprocess
import threading
import time
import urllib.request

FRONTIER_PROVIDERS = ("claude", "codex", "antigravity")  # claude/codex via broker; antigravity via agy CLI
CLAUDE_ALIASES = ("opus", "sonnet", "haiku")  # the claude CLI turns these into a full id
FRONTIER_TTL, FRONTIER_FAILURE_TTL = 300.0, 30.0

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


def parse_cli_models_output(text: str) -> list[dict[str, str]]:
    """Parse stdout of a custom CLI provider's models command (JSON or `<id>\\t<name>` / `<id>` lines)."""
    raw = (text or "").strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None
    if parsed is not None:
        items = parsed if isinstance(parsed, list) else (
            parsed.get("data") or parsed.get("models") if isinstance(parsed, dict) else None
        )
        if isinstance(items, list):
            seen: set[str] = set()
            out: list[dict[str, str]] = []
            for item in items:
                if isinstance(item, str) and item.strip() and item.strip() not in seen:
                    seen.add(item.strip())
                    out.append({"id": item.strip(), "name": item.strip()})
                elif isinstance(item, dict):
                    mid = item.get("id") or item.get("slug") or item.get("model")
                    if isinstance(mid, str) and mid.strip() and mid.strip() not in seen:
                        seen.add(mid.strip())
                        name = item.get("name") or item.get("display_name") or mid
                        out.append({"id": mid.strip(), "name": str(name).strip() or mid.strip()})
            return out
    seen = set()
    out = []
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.endswith("...") or line.lower().startswith("fetching "):
            continue
        if "\t" in line:
            mid, name = (part.strip() for part in line.split("\t", 1))
        else:
            mid, name = line.split()[0], line
        if not mid or mid in seen:
            continue
        seen.add(mid)
        out.append({"id": mid, "name": name or mid})
    return out


def fetch_cli_models(command: str, timeout: float = 15.0) -> list[dict[str, str]]:
    """Run a custom CLI provider's *models_command* without a shell and parse its model list."""
    argv = shlex.split(command)
    if not argv:
        return []
    done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          timeout=timeout, check=False)
    if done.returncode != 0:
        detail = (done.stderr or done.stdout or "").strip()[:200]
        raise RuntimeError(f"{argv[0]} exited {done.returncode}: {detail}")
    return parse_cli_models_output(done.stdout)


def short_name(name):
    """"Claude Opus 5.5" -> "Opus 5.5", for the contact labels."""
    return name.removeprefix("Claude ") or name


class FrontierModels:
    """The claude and codex model lists, and the display names behind the contact labels.

    Both lists come from the broker (fetch), each cached for FRONTIER_TTL and a
    failure for FRONTIER_FAILURE_TTL. label() only ever reads the cache (the
    last good list, however old), so building /api/contacts never waits on
    the network; warm() refreshes due lists on a background thread.
    """

    def __init__(self, fetch=None, clock=time.monotonic):
        self._default_fetch = fetch is None
        self._fetch, self._clock = fetch or self._broker_models, clock
        self._lock = threading.RLock()
        # Per provider: one broker fetch in flight; waiters re-check freshness.
        self._fetching = {provider: threading.Lock() for provider in FRONTIER_PROVIDERS}
        self._good = dict.fromkeys(FRONTIER_PROVIDERS)  # last good list
        self._until = dict.fromkeys(FRONTIER_PROVIDERS, 0.0)  # when the cache (good or failed) is next due
        self._error = dict.fromkeys(FRONTIER_PROVIDERS, "")
        self._warming = False

    @staticmethod
    def _broker_models(provider, socket_path=None):
        if provider == "antigravity":
            from fleet import antigravity
            return antigravity.list_models()
        from fleet import broker_client
        return broker_client.call({"op": "models", "provider": provider}, socket_path, timeout=15)["models"]

    def _ensure_provider(self, provider: str):
        with self._lock:
            self._fetching.setdefault(provider, threading.Lock())
            self._good.setdefault(provider, None)
            self._until.setdefault(provider, 0.0)
            self._error.setdefault(provider, "")

    def _stale(self, provider):
        self._ensure_provider(provider)
        return self._clock() >= self._until[provider]

    def _refresh(self, provider, fetch=None):
        """Fetch if still due once the fetch lock is ours; whoever waited reuses the result."""
        self._ensure_provider(provider)
        with self._fetching[provider]:
            if self._stale(provider):
                self._fetch_now(provider, fetch or self._fetch)

    def _fetch_now(self, provider, fetch):
        try:
            found = [{"id": m["id"], "name": m.get("name") or m["id"]} for m in fetch(provider)]
        except Exception as exc:  # noqa: BLE001 - the page shows the error and a free-text field
            with self._lock:
                self._error[provider] = f"could not list models: {str(exc)[:200]}"
                self._until[provider] = self._clock() + FRONTIER_FAILURE_TTL
            return
        with self._lock:
            self._good[provider], self._error[provider] = found, ""
            self._until[provider] = self._clock() + FRONTIER_TTL

    def _listing(self, provider, decorate=list):
        if self._stale(provider):
            self._refresh(provider)
        with self._lock:
            good, error = self._good[provider], self._error[provider]
        # A failure is reported even when an older list is still known; that list stays usable.
        return {"models": decorate(good) if good else [], "error": error}

    def claude(self):
        """{"models": [...], "error": ""}: the aliases whose family exists, then the broker's models."""
        return self._listing("claude", self._with_aliases)

    def codex(self):
        """{"models": [...], "error": ""}: the models the ChatGPT login offers, from the broker."""
        return self._listing("codex")

    def antigravity(self):
        """{"models": [...], "error": ""}: the models the Antigravity login offers, from `agy models`."""
        return self._listing("antigravity")

    def custom(self, provider: str, models_command: str):
        """{"models": [...], "error": ""}: auto-detected models for an owner-configured CLI provider (vap-3nb1)."""
        if not models_command:
            return {"models": [], "error": ""}
        cache_key = f"cli:{provider}:{models_command}"
        if self._stale(cache_key):
            self._refresh(cache_key, lambda _p: fetch_cli_models(models_command))
        with self._lock:
            good, error = self._good[cache_key], self._error[cache_key]
        return {"models": list(good) if good else [], "error": error}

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

    def warm(self):
        """Refresh the due lists in the background; never blocks the caller."""
        with self._lock:
            if self._warming or not any(self._stale(p) for p in FRONTIER_PROVIDERS):
                return
            self._warming = True

        fetch = self._fetch
        if self._default_fetch:  # a thread that outlives its caller must not read the socket later
            from fleet import broker_client
            fetch = functools.partial(self._broker_models, socket_path=broker_client.SOCKET)

        def run():
            try:
                for provider in FRONTIER_PROVIDERS:
                    self._refresh(provider, fetch)
            finally:
                with self._lock:
                    self._warming = False
        threading.Thread(target=run, daemon=True).start()

    def label(self, provider, model):
        """A short display name for *model* from the cache, or None when it is not known."""
        if provider not in FRONTIER_PROVIDERS:
            return None
        with self._lock:
            good = self._good[provider]
        if not good:
            return None
        if provider == "claude" and model in CLAUDE_ALIASES:
            found = self._family(good, model)
            return f"{short_name(found['name'])} (latest)" if found else None
        found = next((m for m in good if m["id"] == model), None)
        return short_name(found["name"]) if found else None
