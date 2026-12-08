"""Antigravity language-server credential capture helpers for coordination-bridge."""

import os
import subprocess
from pathlib import Path


def capture_antigravity_env(agy_path, save_state, conv_id=None):
    """Capture ANTIGRAVITY_LS_ADDRESS and ANTIGRAVITY_CSRF_TOKEN directly from os.environ."""
    if agy_path.exists():
        return False
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS")
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
    env_conv = os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
    if not (addr and token):
        return False
    if conv_id and env_conv and env_conv != conv_id:
        return False
    try:
        save_state(agy_path, {"address": addr, "token": token})
        return True
    except OSError:
        return False


def capture_antigravity_sibling(owner_pid, agy_path, read_json, live, save_state):
    """Reuse cached .agy credentials from another conversation in the same live *owner_pid*."""
    if not isinstance(owner_pid, int) or agy_path.exists():
        return False
    pattern = f"antigravity-*-{owner_pid}.agy"
    try:
        candidates = sorted(agy_path.parent.glob(pattern))
    except OSError:
        return False
    for sibling in candidates:
        if sibling == agy_path:
            continue
        sib_state = read_json(sibling.with_suffix(".json"))
        if sib_state and (sib_state.get("ownerPid") != owner_pid or not live(sib_state)):
            continue
        creds = read_json(sibling)
        addr, token = creds.get("address"), creds.get("token")
        if isinstance(addr, str) and addr and isinstance(token, str) and token:
            try:
                save_state(agy_path, {"address": addr, "token": token})
                return True
            except OSError:
                return False
    return False


def probe_antigravity_conversation(address, token, conv_id, thread_id_re, agy_bin_fn):
    """Return True if the Antigravity language server at *address* recognises *conv_id*."""
    if not isinstance(conv_id, str) or not thread_id_re.fullmatch(conv_id):
        return False
    env = os.environ.copy()
    env["ANTIGRAVITY_LS_ADDRESS"] = address
    env["ANTIGRAVITY_CSRF_TOKEN"] = token
    try:
        done = subprocess.run(
            [agy_bin_fn(), "agentapi", "get-conversation-metadata", conv_id],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=5, close_fds=True,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def capture_antigravity_other_live(owner_pid, conv_id, agy_path, read_json, live, save_state, probe_fn):
    """Fallback for fresh agy CLI tabs with zero shell commands: probe live .agy files from other agy PIDs."""
    if not isinstance(conv_id, str) or not conv_id or agy_path.exists():
        return False
    try:
        candidates = sorted(agy_path.parent.glob("antigravity-*.agy"))
    except OSError:
        return False
    tried = set()
    for sibling in candidates:
        if sibling == agy_path:
            continue
        sib_state = read_json(sibling.with_suffix(".json"))
        if not sib_state or sib_state.get("ownerPid") == owner_pid or not live(sib_state):
            continue
        creds = read_json(sibling)
        addr, token = creds.get("address"), creds.get("token")
        if not (isinstance(addr, str) and addr and isinstance(token, str) and token):
            continue
        key = (addr, token)
        if key in tried:
            continue
        tried.add(key)
        if probe_fn(addr, token, conv_id):
            try:
                save_state(agy_path, {"address": addr, "token": token})
                return True
            except OSError:
                return False
    return False


def capture_antigravity_proc(owner_pid, conv_id, agy_path, save_state):
    """Scan /proc/<child>/environ of *owner_pid* for ANTIGRAVITY_LS_ADDRESS and CSRF token."""
    uid = os.getuid()
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return False
    fallback = None
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid != uid:
                continue
            stat = (entry / "stat").read_text().rsplit(") ", 1)[1].split()
            if int(stat[1]) != owner_pid:
                continue
            raw_env = (entry / "environ").read_bytes()
        except (OSError, ValueError, IndexError):
            continue
        env = {}
        for item in raw_env.split(b"\0"):
            if b"=" in item:
                k, v = item.split(b"=", 1)
                env[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
        addr = env.get("ANTIGRAVITY_LS_ADDRESS")
        token = env.get("ANTIGRAVITY_CSRF_TOKEN")
        child_conv = env.get("ANTIGRAVITY_CONVERSATION_ID")
        if addr and token:
            if not child_conv or child_conv == conv_id:
                try:
                    save_state(agy_path, {"address": addr, "token": token})
                    return True
                except OSError:
                    return False
            if fallback is None:
                fallback = (addr, token)
    if fallback is not None:
        try:
            save_state(agy_path, {"address": fallback[0], "token": fallback[1]})
            return True
        except OSError:
            return False
    return False
