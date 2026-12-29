"""Antigravity language-server credential capture helpers for coordination-bridge."""

import json
import os
import subprocess
import time
from datetime import datetime
from pathlib import Path

_TYPED_CACHE = {}  # transcript path: ((size, mtime_ns), time of the newest typed step)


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


def child_entries(owner_pid, proc=Path("/proc")):
    """The /proc entries of *owner_pid*'s children, or None when /proc cannot be read.

    The kernel lists them in /proc/<pid>/task/<tid>/children, so a session costs a few reads
    instead of a pass over every process on the host (vap-aphv). Without that file (a kernel
    built without CONFIG_PROC_CHILDREN) every process is listed; the caller checks the parent.
    """
    try:
        tasks = list((proc / str(owner_pid) / "task").iterdir())
        pids = set()
        for task in tasks:
            pids.update((task / "children").read_text().split())
        return [proc / pid for pid in sorted(pids, key=int)]
    except (OSError, ValueError):
        pass
    try:
        return [entry for entry in proc.iterdir() if entry.name.isdigit()]
    except OSError:
        return None


def capture_antigravity_proc(owner_pid, conv_id, agy_path, save_state):
    """Scan /proc/<child>/environ of *owner_pid* for ANTIGRAVITY_LS_ADDRESS and CSRF token."""
    uid = os.getuid()
    entries = child_entries(owner_pid)
    if entries is None:
        return False
    fallback = None
    for entry in entries:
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


def note_transcript(path, event, save_state):
    """Remember where the conversation's transcript is: it shows which turns the owner typed (vap-91kw)."""
    transcript = event.get("transcriptPath")
    side = path.with_suffix(".transcript")
    if isinstance(transcript, str) and transcript and not side.exists():
        try:
            save_state(side, {"path": transcript, "since": time.time()})
        except OSError:
            pass


def _typed_time(line):
    """The time of a transcript step the owner typed, or None for any other step."""
    if b'"USER_EXPLICIT"' not in line:
        return None
    try:
        step = json.loads(line)
        if step.get("source") != "USER_EXPLICIT":
            return None
        return datetime.fromisoformat(step["created_at"].replace("Z", "+00:00")).timestamp()
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def last_typed_at(transcript, chunk=1 << 20, limit=32 << 20):
    """Unix time of the newest step the owner typed in an Antigravity transcript.

    Steps the owner types have source USER_EXPLICIT; mail Vapula pushes into a
    conversation arrives as a SYSTEM step, so it never counts. Returns 0.0 when
    the last *limit* bytes hold no typed step, and None when the transcript
    cannot be read.
    """
    try:
        info = os.stat(transcript)
    except (OSError, TypeError, ValueError):
        return None
    key = (info.st_size, info.st_mtime_ns)
    cached = _TYPED_CACHE.get(transcript)
    if cached and cached[0] == key:
        return cached[1]
    typed, end, carry = 0.0, info.st_size, b""
    try:
        with open(transcript, "rb") as stream:
            while end > 0 and info.st_size - end < limit and not typed:
                start = max(0, end - chunk)
                stream.seek(start)
                lines = (stream.read(end - start) + carry).split(b"\n")
                carry = lines.pop(0) if start > 0 else b""
                typed = next((t for t in map(_typed_time, reversed(lines)) if t), 0.0)
                end = start
    except OSError:
        return None
    _TYPED_CACHE[transcript] = (key, typed)
    return typed


def transcript_of(path, read_json):
    """The transcript a turn hook recorded, else where Antigravity CLI keeps the conversation's one."""
    noted = read_json(path.with_suffix(".transcript")).get("path")
    if isinstance(noted, str) and noted:
        return noted
    conv = read_json(path.with_suffix(".push")).get("antigravityConversation")
    if not isinstance(conv, str) or not conv or "/" in conv or conv.startswith("."):
        return None
    return str(Path.home() / ".gemini/antigravity-cli/brain" / conv / ".system_generated/logs/transcript.jsonl")


def typed_here(path, read_json):
    """The newest turn the owner typed in this conversation since it registered in this agy process.

    Every agy process on the host shares one language server, so mail pushed into
    a conversation can register it under a process that never showed it. Such a
    copy reads the same transcript; only turns typed after it registered are its
    own. Conversations registered before this record began use the .lock file,
    which is created at registration and kept.
    """
    typed = last_typed_at(transcript_of(path, read_json))
    since = read_json(path.with_suffix(".transcript")).get("since")
    if not isinstance(since, (int, float)):
        try:
            since = path.with_suffix(".lock").stat().st_mtime
        except OSError:
            since = 0.0
    return typed if typed is None or typed >= since else 0.0


def superseded(path, state, read_json):
    """True when another conversation of the same agy process has a newer turn the owner typed.

    agy keeps every conversation it has run open for the life of the process,
    so being open cannot tell the conversation the owner is using from one they
    left; mail pushed into the old one runs turns there too, so recent activity
    cannot either (vap-91kw). An unknown time never expires anything.
    """
    owner = state.get("ownerPid")
    mine = typed_here(path, read_json)
    if not isinstance(owner, int) or mine is None:
        return False
    try:
        siblings = sorted(path.parent.glob(f"antigravity-*-{owner}.json"))
    except OSError:
        return False
    for sibling in siblings:
        if sibling == path or sibling.with_suffix(".stop").exists():
            continue
        if read_json(sibling).get("ownerBirth") != state.get("ownerBirth"):
            continue
        theirs = typed_here(sibling, read_json)
        if theirs is not None and theirs > mine:
            return True
    return False


def conversation_open(path, read_json, thread_id, agy_bin, timeout):
    """Return True if the Antigravity conversation exists and is not archived, False if archived/deleted,
    or None if the language server is unreachable or credentials are missing (vap-hoos)."""
    target = read_json(path.with_suffix(".push"))
    conv = target.get("antigravityConversation")
    if not isinstance(conv, str) or not thread_id.fullmatch(conv):
        return None
    creds = read_json(path.with_suffix(".agy"))
    address = creds.get("address")
    token = creds.get("token")
    if not isinstance(address, str) or not address or not isinstance(token, str) or not token:
        return None
    env = os.environ.copy()
    env["ANTIGRAVITY_LS_ADDRESS"] = address
    env["ANTIGRAVITY_CSRF_TOKEN"] = token
    try:
        done = subprocess.run(
            [agy_bin(), "agentapi", "get-conversation-metadata", conv],
            env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=timeout, close_fds=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        err = (done.stderr or done.stdout or "").lower()
        if any(phrase in err for phrase in ("not found", "does not exist", "unknown conversation")):
            return False
        return None
    try:
        data = json.loads(done.stdout)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    cm = (data.get("response") or {}).get("conversationMetadata")
    if not isinstance(cm, dict):
        return None
    meta = cm.get("metadata") if isinstance(cm.get("metadata"), dict) else {}
    if cm.get("archived") is True or cm.get("isArchived") is True or meta.get("archived") is True or meta.get("isArchived") is True:
        return False
    # Subagent conversations stay unarchived in the parent's language server after exiting (vap-aag9).
    parent = cm.get("parentConversationId") or meta.get("parentConversationId")
    if isinstance(parent, str) and parent.strip():
        return False
    return True


def live_owner(probe, pid, read_json, process_record):
    """(pid, birth) of another live process holding the conversation, or None.

    Every agy shares one language server, so a hook it runs for a
    conversation (mail pushed into it, say) walks up to whichever agy started
    that server, not the TUI the conversation is open in (vap-ygmw). *probe*
    is the state path the conversation would get under *pid*.
    """
    prefix = probe.name[: -len(f"{pid}.json")]
    for other in sorted(probe.parent.glob(prefix + "*.json")):
        if other == probe or other.with_suffix(".stop").exists():
            continue
        state = read_json(other)
        owner, birth = state.get("ownerPid"), state.get("ownerBirth")
        if not isinstance(owner, int) or owner == pid:
            continue
        record = process_record(owner)
        if record is not None and record[1] == birth:
            return owner, birth
    return None


# Recapturing Antigravity's language-server credentials scans /proc. Right after a turn starts it
# runs every 0.25 s, to catch the short-lived shell child that carries them (vap-hoos); after
# CAPTURE_FAST_SECONDS without success it runs every CAPTURE_SLOW_SECONDS,
# so a session that never exposes them (agy acp, or a status left at working) costs about what an
# idle Claude watcher does (vap-aphv).
CAPTURE_FAST_SECONDS = 120
CAPTURE_SLOW_SECONDS = 15


class AgyCapturePacer:
    """When the watcher loop may try to recapture Antigravity credentials (vap-aphv)."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.turn_mark = None
        self.turn_started = clock()
        self.last_try = None

    def due(self, status, status_mark):
        """Whether to try now, given the status and its file's mtime (a new turn resets the pace)."""
        now = self.clock()
        if (status, status_mark) != self.turn_mark:
            self.turn_mark, self.turn_started, self.last_try = (status, status_mark), now, None
        if self.fast(now) or self.last_try is None or now - self.last_try >= CAPTURE_SLOW_SECONDS:
            self.last_try = now
            return True
        return False

    def fast(self, now=None):
        """Whether the turn is young enough for the 0.25 s pace."""
        now = self.clock() if now is None else now
        return self.turn_mark is not None and self.turn_mark[0] == "working" \
            and now - self.turn_started < CAPTURE_FAST_SECONDS


def status_mark(status_path):
    try:
        return status_path.stat().st_mtime_ns
    except OSError:
        return None


def recapture(state, path, status, pace, read_json, capture_api, capture_sibling):
    """Try to recapture missing language-server credentials when *pace* allows; returns whether
    the watcher should loop at the fast pace while it still lacks them (vap-hoos, vap-aphv)."""
    agy_path = path.with_suffix(".agy")
    status_path = path.with_suffix(".status")
    if agy_path.exists() or not pace.due(status, status_mark(status_path)):
        return False
    if status != "working":
        capture_sibling(state["ownerPid"], agy_path)
        return False
    conv = read_json(path.with_suffix(".push")).get("antigravityConversation")
    return bool(conv) and not capture_api(state["ownerPid"], conv, agy_path) and pace.fast()
