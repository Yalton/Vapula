"""End a tool or mail hook that has nothing to do before hook.py loads the rest."""

import json
import os
import sys


def nothing_to_do(argv, raw):
    """Whether a tool or mail hook can stop before the modules below load.

    Both run after every tool call and nearly always have nothing to do, while
    the imports cost far more than this check. It only says yes when the full
    hook would certainly do nothing: a command without "bd", or no unread mail
    for this session under any process id. Anything unusual says no.
    """
    try:
        event = json.loads(raw)
        if len(argv) != 2 or not isinstance(event, dict):
            return False
        if argv[0] == "tool":
            command = (event.get("tool_input") or {}).get("command")
            return isinstance(command, str) and "bd" not in command
        session = event.get("session_id")
        if argv[0] != "mail" or argv[1] not in ("codex", "claude-code") or not isinstance(session, str):
            return False
        from hashlib import sha256
        root = os.environ.get("VAPULA_COORD_STATE_DIR") or os.path.expanduser("~/.local/state/vapula/presence")
        prefix = f"{argv[1]}-{sha256(session.encode()).hexdigest()[:24]}-"
        for name in os.listdir(root):
            if name.startswith(prefix) and name.endswith(".mail"):
                with open(os.path.join(root, name), encoding="utf-8") as flag:
                    if json.load(flag).get("unread") != 0:
                        return False
        return True
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def stop_if_idle(name):
    """Exit when hook.py, run as a program, has nothing to do; else leave the event on stdin."""
    if name != "__main__" or sys.argv[1:2] not in (["tool"], ["mail"]):
        return
    raw = sys.stdin.read()
    if nothing_to_do(sys.argv[1:], raw):
        sys.exit(0)
    import io
    sys.stdin = io.StringIO(raw)
