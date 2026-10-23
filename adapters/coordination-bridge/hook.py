#!/usr/bin/env python3
"""Presence-only lifecycle hook for Codex, Claude Code, and Antigravity.

SessionStart launches a private watcher. The watcher renews its Vapula lease
while the harness process exists; SessionEnd asks it to disconnect promptly.
Antigravity has no SessionEnd hook, so process exit is its cleanup signal.
Turn hooks record working or idle; the watcher reports a change at once.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import bridge


RUNTIMES = {"codex": ("codex",), "claude-code": ("claude",),
            "antigravity": ("agy", "antigravity")}
PROVIDERS = {"codex": "openai", "claude-code": "anthropic", "antigravity": "google"}
DEFAULT_URL = "http://192.168.1.154:8800"
STATUSES = ("idle", "working")


def process_record(pid):
    """Return (parent pid, birth tick, executable name), or None after exit."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
        fields = raw.rsplit(") ", 1)[1].split()
        return int(fields[1]), fields[19], Path(f"/proc/{pid}/comm").read_text().strip().lower()
    except (OSError, ValueError, IndexError):
        return None


def harness_process(runtime):
    pid = os.getppid()
    while pid > 1:
        record = process_record(pid)
        if record is None:
            break
        parent, birth, name = record
        if name in RUNTIMES[runtime] or any(name.startswith(n + "-") for n in RUNTIMES[runtime]):
            return pid, birth
        pid = parent
    return None


def repository(directory):
    if override := os.environ.get("VAPULA_COORD_REPO"):
        return override
    if not isinstance(directory, str) or not directory:
        return None
    try:
        remote = subprocess.run(["git", "remote", "get-url", "origin"], cwd=directory,
                                text=True, capture_output=True, check=True, timeout=2).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    host = re.escape(os.environ.get("VAPULA_GITEA_HOST", "gitea.example"))
    match = re.fullmatch(r"(?:git@" + host + r":|ssh://git@" + host +
                         r"/|https?://" + host + r"/)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?", remote)
    return match.group(1) if match else None


def state_path(runtime, session, pid):
    root = Path(os.environ.get("VAPULA_COORD_STATE_DIR", str(Path.home() / ".local/state/vapula/presence")))
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root.chmod(0o700)
    digest = hashlib.sha256(session.encode()).hexdigest()[:24]
    return root / f"{runtime}-{digest}-{pid}.json"


def session_id(runtime, event):
    value = event.get("conversationId") if runtime == "antigravity" else event.get("session_id")
    return value if isinstance(value, str) and value else None


def token_file(runtime):
    default = Path.home() / ".config/vapula" / f"coordination-{runtime}-token"
    return os.environ.get("VAPULA_COORD_TOKEN_FILE", str(default))


def begin(runtime, event):
    session = session_id(runtime, event)
    owner = harness_process(runtime)
    if not session or not owner:
        return
    pid, birth = owner
    path = state_path(runtime, session, pid)
    stop = path.with_suffix(".stop")
    stop.unlink(missing_ok=True)
    if not path.exists():
        cwd = event.get("cwd") or next(iter(event.get("workspacePaths") or []), None)
        model = event.get("modelName") or event.get("model") or "unknown"
        if not isinstance(model, str) or not model.isprintable():
            model = "unknown"
        bridge.save_state(path, {
            "ownerPid": pid, "ownerBirth": birth, "runtime": runtime,
            "instanceId": f"{runtime}:{pid}:{hashlib.sha256(session.encode()).hexdigest()[:20]}",
            "repository": repository(cwd), "model": model,
        })
    subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "watch", str(path)],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, close_fds=True)


def own_state(runtime, event):
    """Return this harness process's state path, or None for another process."""
    session = session_id(runtime, event)
    owner = harness_process(runtime)
    if not session or not owner:
        return None
    pid, birth = owner
    path = state_path(runtime, session, pid)
    try:
        state = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return path if state.get("ownerBirth") == birth else None


def end(runtime, event):
    if path := own_state(runtime, event):
        path.with_suffix(".stop").touch(mode=0o600)


def mark(runtime, event, status):
    if path := own_state(runtime, event):
        bridge.save_state(path.with_suffix(".status"), {"status": status})


def current_status(path):
    try:
        status = json.loads(path.read_text()).get("status")
    except (OSError, ValueError, AttributeError):
        return "idle"
    return status if status in STATUSES else "idle"


def live(state):
    record = process_record(state["ownerPid"])
    return record is not None and record[1] == state["ownerBirth"]


def watch(path):
    lock_path = path.with_suffix(".lock")
    with lock_path.open("a+") as lock:
        os.chmod(lock_path, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        state = json.loads(path.read_text())
        url = os.environ.get("VAPULA_URL", DEFAULT_URL)
        next_heartbeat = 0.0
        stop = path.with_suffix(".stop")
        status_path = path.with_suffix(".status")
        reported = None
        try:
            while live(state) and not stop.exists():
                status = current_status(status_path)
                if time.monotonic() < next_heartbeat and status == reported:
                    time.sleep(1)
                    continue
                try:
                    if not state.get("sessionToken"):
                        issued = bridge.request(url, "/sessions", bridge.read_secret(token_file(state["runtime"])),
                                                "POST", {
                            "schemaVersion": 1, "instanceId": state["instanceId"],
                            "runtime": state["runtime"], "repository": state["repository"],
                            "model": {"provider": PROVIDERS[state["runtime"]], "id": state["model"]},
                            "capabilities": {"supportsSafePause": False,
                                             "supportsPromptInjection": False,
                                             "supportsWorkspaceSwitch": False},
                        })
                        state.update(issued)
                        bridge.save_state(path, state)
                    else:
                        bridge.request(url, f"/sessions/{state['sessionId']}/heartbeat",
                                       state["sessionToken"], "POST", {"status": status})
                        reported = status
                    interval = state.get("heartbeatIntervalSeconds", 10)
                    next_heartbeat = time.monotonic() + max(1, min(float(interval) / 2, 30))
                except (bridge.BridgeError, OSError, ValueError, KeyError):
                    # Auth failure or a coordinator restart can invalidate a lease.
                    # A fresh registration replaces this instance's old generation.
                    state.pop("sessionId", None)
                    state.pop("sessionToken", None)
                    next_heartbeat = time.monotonic() + 3
            if state.get("sessionToken"):
                try:
                    bridge.request(url, f"/sessions/{state['sessionId']}", state["sessionToken"], "DELETE")
                except (bridge.BridgeError, OSError):
                    pass  # The server lease still expires after an outage.
        finally:
            path.unlink(missing_ok=True)
            stop.unlink(missing_ok=True)
            status_path.unlink(missing_ok=True)


def main(argv=None):
    argv = argv or sys.argv[1:]
    if argv[:1] == ["watch"] and len(argv) == 2:
        watch(Path(argv[1]))
        return
    if argv[:1] == ["status"] and len(argv) == 3 and argv[1] in RUNTIMES and argv[2] in STATUSES:
        action = lambda runtime, event: mark(runtime, event, argv[2])
    elif len(argv) == 2 and argv[0] in ("start", "end") and argv[1] in RUNTIMES:
        action = begin if argv[0] == "start" else end
    else:
        raise SystemExit("usage: hook.py start|end RUNTIME | hook.py status RUNTIME idle|working\n"
                         "RUNTIME: codex|claude-code|antigravity")
    try:
        event = json.load(sys.stdin)
        if isinstance(event, dict):
            action(argv[1], event)
    except (OSError, ValueError, TypeError):
        pass  # Presence cannot stop the harness or leak credentials into prompts.


if __name__ == "__main__":
    main()
