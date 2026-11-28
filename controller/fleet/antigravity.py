"""Google Antigravity (the `agy` CLI): its credential home, usage poll and worker home copies.

Antigravity's terms forbid third-party software from using or refreshing its
OAuth token, so nothing here reads, refreshes or forwards that token. Google's
own agy binary does all of it:

* The master home (FLEET_ANTIGRAVITY_HOME, default ~/agent-fleet/antigravity)
  is a HOME directory that one interactive owner sign-in fills
  (scripts/antigravity-login.sh). agy keeps its token in .gemini/ there, in
  its file storage, since neither the sign-in container nor the broker has
  D-Bus.
* The usage poll (usage_window) runs `agy -p /usage --output-format json`
  against the master home. agy answers that without an agent turn and spends no
  quota (agy 1.4.x changelog); it may refresh its own access token there.
* Each worker gets a throwaway copy of the master's .gemini (copy_home), mounted
  read-only and copied into the container's private tmpfs home, so a token agy
  refreshes inside the container never reaches the master. The copy is removed
  when the worker stops (isolation.stop_worker), and sweep_homes removes any a
  crash left behind.

The agent inside an Antigravity worker can read that token, unlike a Claude or
Codex worker, whose broker grant is all it holds (docs/design.md).

Checked on real agy 1.4.12 runs (vap-oq1a, 2026-11-03 and 2026-11-07): the
/usage and /credits JSON shapes (the tests keep both replies), and that a worker
running on a copy of .gemini is signed in. Still unverified: whether
useG1Credits=false overrides the account's own overage setting. The account
holds no credits, so the poll's /credits check gates Antigravity if any appear.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from fleet import subscription

PROVIDER = "antigravity"
HOME = Path(os.environ.get("FLEET_ANTIGRAVITY_HOME", str(Path.home() / "agent-fleet" / "antigravity")))
# Per-worker copies of the master's .gemini, controller-owned, one directory per container.
COPIES = Path(os.environ.get("FLEET_ANTIGRAVITY_COPIES", str(Path.home() / "agent-fleet" / "antigravity-workers")))
# The host's agy, for the usage poll: deploy.sh copies it out of the worker image, so the poll and
# the workers run the same pinned build.
BINARY = os.environ.get("FLEET_AGY_BIN", str(Path.home() / "agent-fleet" / "bin" / "agy"))
POLL_TIMEOUT = int(os.environ.get("FLEET_AGY_USAGE_TIMEOUT", "12"))
# Comma-separated model-name fragments whose quota buckets gate Antigravity work; empty: every
# bucket, so one exhausted bucket gates all of it (conservative). A fragment matches a bucket's
# name or its quota group's name and model list: "flash" watches the "Gemini Models" group
# (Gemini Flash, Gemini Pro) and not the separate Gemini 4 Argon bucket.
QUOTA_MODELS = tuple(part.strip().lower() for part in os.environ.get("FLEET_ANTIGRAVITY_QUOTA_MODELS", "").split(",")
                     if part.strip())
# Antigravity workers allowed at once (a provider cap, separate from the fleet's worker limit).
MAX_WORKERS = int(os.environ.get("FLEET_ANTIGRAVITY_MAX_WORKERS", "1"))
# Settings for every agy the fleet runs: never fall back to paid AI credits when the plan quota
# runs out. Passed with --settings (session-only) and written into each worker's settings.json.
NO_CREDITS = {"useG1Credits": False}
SETTINGS_FILE = Path(".gemini") / "antigravity-cli" / "settings.json"
# The worker's settings again, beside (not inside) the copied .gemini. The worker
# reads it from its read-only mount with --settings, so an agent that edits the
# settings.json in its writable home still runs this turn with credits off and,
# for a read-only role, under these permissions. agy reads it at start only.
SESSION_SETTINGS = "session-settings.json"
WORKSPACE = "/workspace"
# What a worker copy leaves out of the master's .gemini: transcripts and logs nothing needs.
SKIPPED = {"conversations", "brain", "crashes", "log", "tmp"}
COPY_LIMIT = 64 * 1024 * 1024
LIVE_STATES = ("created", "running", "restarting", "paused")
# A copy this young may belong to a worker whose `docker run` has not created its container yet:
# the sweep leaves it alone, and the cap counts it.
SWEEP_GRACE = 120
LOCK_FILE = ".fleet-lock"
# In COPIES: held across the cap's count and a new copy, so two launchers (the scanner
# and Vapula) cannot both see a free slot.
CAP_LOCK = ".fleet-cap-lock"
WORKER_NAME = re.compile(r"fleet-(?:worker|direct)-[0-9a-f]{16}")
_AUTH = ("authentication expired", "authentication required", "authentication failed",
         "please log back in", "to log in", "not signed in", "sign in to continue", "please sign in")


class Busy(RuntimeError):
    """The Antigravity worker cap is full: a launch waits, like one for a busy local slot."""


class NotConfigured(subscription.CredentialMissing):
    """No owner sign-in in the master home: Antigravity is off."""


def signed_in(home: Path | None = None) -> bool:
    return (Path(home or HOME) / ".gemini").is_dir()


def credential_signature(home: Path | None = None):
    """Lightweight stat signature of *home*'s .gemini directory, skipping logs/transcripts.

    Used by the credential broker to avoid re-polling an expired Antigravity login on every
    TTL until the owner signs in again and modifies .gemini."""
    gemini = Path(home or HOME) / ".gemini"
    try:
        root_stat = gemini.stat()
    except OSError:
        return None
    entries = [(".", root_stat.st_ino, root_stat.st_mtime_ns, root_stat.st_size)]
    for dirpath, dirnames, filenames in os.walk(gemini):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIPPED)
        rel_dir = Path(dirpath).relative_to(gemini)
        for name in sorted(filenames):
            if name == LOCK_FILE:
                continue
            path = Path(dirpath) / name
            try:
                st = path.stat()
            except OSError:
                continue
            entries.append((str(rel_dir / name), st.st_ino, st.st_mtime_ns, st.st_size))
    return tuple(entries)


@contextlib.contextmanager
def _locked(home: Path, exclusive: bool):
    """Hold the master home's lock: the poll (which agy may rewrite) excludes every copy."""
    path = Path(home) / LOCK_FILE
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


def poll_env(home: Path) -> dict[str, str]:
    """The whole environment of the usage poll: no D-Bus, so agy uses its file storage."""
    return {"HOME": str(home), "PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
            "AGY_CLI_DISABLE_AUTO_UPDATE": "1"}


def _run(argv, env, cwd, timeout):
    try:
        result = subprocess.run(argv, env=env, cwd=cwd, timeout=timeout, text=True,
                                capture_output=True, check=False, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise subscription.PollError(f"agy /usage timed out after {timeout}s") from None
    except OSError as exc:
        raise subscription.PollError(f"could not run agy: {exc.__class__.__name__}") from None
    return result.returncode, result.stdout, result.stderr


def usage_window(home: Path | None = None, *, run=None, now=None, binary=None, timeout=None, models=None):
    """Antigravity's measured window from `agy -p /usage`, or raise.

    NotConfigured (a CredentialMissing) without a sign-in, before anything runs;
    CredentialMissing when agy says the sign-in expired; PollError otherwise.
    """
    home = Path(home or HOME)
    if not signed_in(home):
        raise NotConfigured(f"no Antigravity sign-in in {home}")
    run = run or _run
    now = time.time() if now is None else now
    argv = [binary or BINARY, "-p", "/usage", "--output-format", "json", "--settings", json.dumps(NO_CREDITS)]
    with _locked(home, exclusive=True):
        code, out, err = run(argv, poll_env(home), str(home), timeout or POLL_TIMEOUT)
    said = f"{out or ''}\n{err or ''}".lower()
    if any(sign in said for sign in _AUTH):
        raise subscription.CredentialMissing("agy says the sign-in expired; the owner must sign in again")
    if code != 0:
        tail = subscription.redact((err or out or "").strip())[-300:]
        raise subscription.PollError(f"agy /usage exited {code}: {tail}")
    window = parse_usage(out, now, models=QUOTA_MODELS if models is None else models)
    # Overage spends only an AI credit balance. With none, a run past the plan quota has nothing
    # to charge, whatever useG1Credits does; so any balance keeps Antigravity gated.
    argv = [binary or BINARY, "-p", "/credits", "--output-format", "json", "--settings", json.dumps(NO_CREDITS)]
    with _locked(home, exclusive=True):
        code, out, err = run(argv, poll_env(home), str(home), timeout or POLL_TIMEOUT)
    if code != 0:
        tail = subscription.redact((err or out or "").strip())[-300:]
        raise subscription.PollError(f"agy /credits exited {code}: {tail}")
    credits = parse_credits(out)
    if credits > 0:
        raise subscription.PollError(
            f"the Google account holds {credits:g} AI credits; Antigravity stays off so overage cannot spend them")
    window["credits"] = credits
    return window


def parse_models(text: str) -> list[dict[str, str]]:
    """Model entries from `agy models` stdout (`<id>\\t<display name>` per line), or raise PollError."""
    seen: set[str] = set()
    models: list[dict[str, str]] = []
    for raw in (text or "").splitlines():
        if "\t" not in raw:
            continue
        model_id, name = (part.strip() for part in raw.split("\t", 1))
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        models.append({"id": model_id, "name": name or model_id})
    if not models:
        raise subscription.PollError("invalid models response: no models in agy models output")
    return models


def list_models(home: Path | None = None, *, run=None, binary=None, timeout=None) -> list[dict[str, str]]:
    """Available Antigravity models from `agy models`, or raise."""
    home = Path(home or HOME)
    if not signed_in(home):
        raise NotConfigured(f"no Antigravity sign-in in {home}")
    run = run or _run
    argv = [binary or BINARY, "models"]
    with _locked(home, exclusive=True):
        code, out, err = run(argv, poll_env(home), str(home), timeout or POLL_TIMEOUT)
    said = f"{out or ''}\n{err or ''}".lower()
    if any(sign in said for sign in _AUTH):
        raise subscription.CredentialMissing("agy says the sign-in expired; the owner must sign in again")
    if code != 0:
        tail = subscription.redact((err or out or "").strip())[-300:]
        raise subscription.PollError(f"agy models exited {code}: {tail}")
    return parse_models(out)


def parse_credits(text) -> float:
    """The AI credit balance from `agy -p /credits --output-format json`, or raise PollError."""
    for document in _json_documents(text):
        data = ((document.get("command") or {}).get("data") or {}) if isinstance(document, dict) else {}
        value = data.get("remaining_credits", data.get("remainingCredits"))
        if subscription_number(value) and value >= 0:
            return float(value)
    raise subscription.PollError("invalid credits response: no remaining_credits in agy /credits output")


def _json_documents(text):
    text = (text or "").strip()
    try:
        yield json.loads(text)
        return
    except ValueError:
        pass
    for line in reversed(text.splitlines()):
        try:
            yield json.loads(line)
            return
        except ValueError:
            continue


def _fraction(entry):
    """Remaining quota of one bucket as 0..1, or None when *entry* is not a bucket."""
    for key in ("remainingFraction", "remaining_fraction"):
        if key in entry:
            value = entry[key]
            if subscription_number(value) and 0 <= value <= 1:
                return float(value)
            raise subscription.PollError(f"invalid usage response: {key} is not a fraction")
    for key in ("remainingPercent", "remaining_percent", "remainingPercentage", "remaining_percentage"):
        if key in entry:
            value = entry[key]
            if subscription_number(value) and 0 <= value <= 100:
                return float(value) / 100
            raise subscription.PollError(f"invalid usage response: {key} is not a percentage")
    return None


def subscription_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _reset(entry, now):
    for key in ("resetTime", "reset_time", "resetAt", "reset_at"):
        if isinstance(entry.get(key), str):
            return subscription._parse_rfc3339(entry[key])
    for key in ("resetInSeconds", "reset_in_seconds"):
        if subscription_number(entry.get(key)):
            return float(now) + float(entry[key])
    return None


def _name(entry, index):
    for key in ("modelId", "model_id", "model", "displayName", "name", "label"):
        if isinstance(entry.get(key), str) and entry[key]:
            return entry[key]
    return f"bucket-{index}"


def _buckets(value, found, group=None):
    """Every quota bucket in *value* as (bucket, group), group being the enclosing quota group.

    agy 1.4.12 groups its buckets: {"name": "Gemini Models", "description": "Models within
    this group: Gemini Flash, Gemini Pro", "buckets": [...]}, and bucket names such as
    "Weekly Limit Remaining" repeat across groups, so a bucket is known by its group too.
    """
    if isinstance(value, dict):
        if _fraction(value) is not None:
            found.append((value, group))
        if isinstance(value.get("buckets"), list) and isinstance(value.get("name"), str):
            group = value
        for nested in value.values():
            if isinstance(nested, (dict, list)):
                _buckets(nested, found, group)
    elif isinstance(value, list):
        for nested in value:
            _buckets(nested, found, group)
    return found


def _group_text(group) -> str:
    if not group:
        return ""
    return " ".join(str(group.get(key) or "") for key in ("name", "description"))


def parse_usage(text, now, *, models=()):
    """`agy -p /usage --output-format json` as {"quota", "resets_at", "buckets"}.

    Tolerant of the unverified shape: every object anywhere in the document that
    carries a remaining fraction (or percentage) is a quota bucket. "quota" is
    the worst watched bucket's used percent; its reset time is advisory.
    """
    buckets = []
    for document in _json_documents(text):
        buckets = _buckets(document, [])
    if not buckets:
        raise subscription.PollError("invalid usage response: no quota buckets in agy /usage output")
    measured = {}
    worst = None
    for index, (entry, group) in enumerate(buckets):
        name = _name(entry, index)
        if group:
            name = f"{group['name']}: {name}"
        used = round(100.0 * (1.0 - _fraction(entry)), 6)
        measured[name] = used
        # A watched model matches its bucket's name or its group's name and model list.
        watched = f"{name} {_group_text(group)}".lower()
        if models and not any(part in watched for part in models):
            continue
        reset = _reset(entry, now)
        if worst is None or used > worst[0] or (used == worst[0] and (reset or 0) > (worst[1] or 0)):
            worst = (used, reset)
    if worst is None:
        raise subscription.PollError("invalid usage response: no quota bucket for the watched models")
    window = {"quota": worst[0], "buckets": measured}
    if worst[1] is not None:
        window["resets_at"] = {"quota": worst[1]}
    return window


def _copy_name(name: str) -> str:
    if not isinstance(name, str) or not WORKER_NAME.fullmatch(name):
        raise ValueError(f"not a fleet worker name: {name!r}")
    return name


def _copy_tree(source: Path, target: Path, budget: list[int]):
    target.mkdir(mode=0o750)
    target.chmod(0o750)
    for entry in sorted(source.iterdir()):
        if entry.name in SKIPPED or entry.name == LOCK_FILE or entry.is_symlink():
            continue
        if entry.is_dir():
            _copy_tree(entry, target / entry.name, budget)
        elif entry.is_file():
            budget[0] -= entry.stat().st_size
            if budget[0] < 0:
                raise RuntimeError(f"the Antigravity home {HOME} holds more than {COPY_LIMIT >> 20} MiB "
                                   "to copy; clear its .gemini caches")
            shutil.copyfile(entry, target / entry.name, follow_symlinks=False)
            (target / entry.name).chmod(0o640)


def worker_settings(current, *, read_only=False, writable=(), team=False):
    """A worker's agy settings.json: credits off, the checkout trusted, and for a read-only
    worker only reads and the named files allowed (headless agy denies anything not allowed).

    *team*: a read-only team worker (a lead, a reviewer) may also call the team endpoint's
    tools, each allowed by name as mcp(<server>/<tool>); every other MCP tool stays denied."""
    settings = dict(current) if isinstance(current, dict) else {}
    settings.update(NO_CREDITS)
    settings["trustedWorkspaces"] = [WORKSPACE]
    if read_only:
        from fleet import launch
        names = launch.writable_names(writable)
        from fleet.opencode_config import TEAM_MCP_NAME, TEAM_TOOLS
        tools = [f"mcp({TEAM_MCP_NAME}/{tool})" for tool in TEAM_TOOLS] if team else []
        settings["permissions"] = {
            "allow": [f"read_file({WORKSPACE})", *(f"write_file({WORKSPACE}/{name})" for name in names), *tools],
            # A blanket mcp(*) deny would also refuse the team tools allowed above.
            "deny": ["command(*)", "read_url(*)", "execute_url(*)", *([] if team else ["mcp(*)"])],
            "ask": []}
    return settings


def copy_home(home: Path | None, copies: Path | None, name: str, *, read_only=False, writable=(),
              team=False) -> Path:
    """A throwaway copy of the master's .gemini for worker *name*, readable by its group.

    Files are 0640 and directories 0750, not 0600/0700: the worker runs as UID 10001, never
    the host account that owns the copy, and reads it only through its group (GID 1000).

    The master is read under its shared lock, never changed, and never mounted.
    """
    home, copies, name = Path(home or HOME), Path(copies or COPIES), _copy_name(name)
    if not signed_in(home):
        raise NotConfigured(f"no Antigravity sign-in in {home}; run scripts/antigravity-login.sh")
    copies.mkdir(mode=0o750, parents=True, exist_ok=True)
    target = copies / name
    remove_home(copies, name)
    target.mkdir(mode=0o750)
    target.chmod(0o750)
    try:
        with _locked(home, exclusive=False):
            _copy_tree(home / ".gemini", target / ".gemini", [COPY_LIMIT])
        path = target / SETTINGS_FILE
        path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
        try:
            current = json.loads(path.read_text())
        except (OSError, ValueError):
            current = {}
        chosen = json.dumps(worker_settings(current, read_only=read_only, writable=writable, team=team), indent=2)
        path.write_text(chosen)
        path.chmod(0o640)
        session = target / SESSION_SETTINGS
        session.write_text(chosen)
        session.chmod(0o440)
    except BaseException:
        remove_home(copies, name)
        raise
    return target


def remove_home(copies: Path | None, name: str) -> None:
    """Remove worker *name*'s copy; a name that is not a worker's is ignored."""
    if not isinstance(name, str) or not WORKER_NAME.fullmatch(name):
        return
    target = Path(copies or COPIES) / name
    if target.is_symlink():
        target.unlink()
    elif target.exists():
        shutil.rmtree(target)


def sweep_homes(copies: Path | None, states, now=None) -> dict[str, str]:
    """Remove copies whose container is gone; return the others' Docker states by name.

    *states*(names) is isolation.container_states, which raises when Docker does not answer:
    then nothing is removed. A copy younger than SWEEP_GRACE without a container yet is
    kept and reported as "created" (its launch is under way).
    """
    copies = Path(copies or COPIES)
    if not copies.is_dir():
        return {}
    names = [entry.name for entry in copies.iterdir() if WORKER_NAME.fullmatch(entry.name)]
    if not names:
        return {}
    known = dict(states(names))
    now = time.time() if now is None else now
    for name in names:
        if known.get(name):
            continue
        try:
            young = now - (copies / name).lstat().st_mtime < SWEEP_GRACE
        except OSError:
            continue
        if young:
            known[name] = "created"
        else:
            remove_home(copies, name)
    return {name: state for name, state in known.items() if state}


def claim_home(home: Path | None, copies: Path | None, name: str, *, limit: int | None = None,
               states=None, read_only=False, writable=(), team=False) -> Path:
    """copy_home for worker *name*, or Busy when *limit* (MAX_WORKERS) other workers hold a copy.

    The count and the copy happen under one exclusive lock; the new copy counts as soon as
    it exists, so a launch on the other side of the lock sees it."""
    copies = Path(copies or COPIES)
    limit = MAX_WORKERS if limit is None else limit
    copies.mkdir(mode=0o750, parents=True, exist_ok=True)
    fd = os.open(copies / CAP_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        live = running(copies, states)
        if live >= limit:
            raise Busy(f"{limit} Antigravity worker(s) already running")
        return copy_home(home, copies, name, read_only=read_only, writable=writable, team=team)
    finally:
        os.close(fd)


def sweep(copies: Path | None = None, states=None) -> list[str]:
    """The reapers' pass (Vapula's reap_orphans, each scan): remove every copy whose
    container is gone, and return their names. A Docker that does not answer removes nothing."""
    copies = Path(copies or COPIES)
    if states is None:
        from fleet import isolation
        states = isolation.container_states
    if not copies.is_dir():
        return []
    before = {entry.name for entry in copies.iterdir() if WORKER_NAME.fullmatch(entry.name)}
    try:
        sweep_homes(copies, states)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return []
    return sorted(name for name in before if not (copies / name).exists())


def running(copies: Path | None = None, states=None) -> int:
    """Antigravity workers now holding a copy and alive (created, running, ...)."""
    if states is None:
        from fleet import isolation
        states = isolation.container_states
    return sum(state in LIVE_STATES for state in sweep_homes(copies, states).values())
