#!/usr/bin/env python3
"""Explicit, standard-library bridge for harnesses without a Vapula plugin."""

import argparse
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


DEFAULT_URL = "http://127.0.0.1:8800"
CLIENT_CONFIG = "~/.config/vapula/client.env"


def client_setting(name, default=""):
    """A client-side setting: the environment, then the client config file, then *default*.

    Client tools run on the user's own machine and never see the server's
    install.env. A non-empty environment variable wins. Otherwise the last
    `NAME=value` line in the client config file ($VAPULA_CLIENT_CONFIG, else
    ~/.config/vapula/client.env) is used; blank lines and lines starting with
    `#` are ignored, the value is stripped, and an empty value counts as unset.
    A missing or unreadable file gives no values. The bin/ scripts carry small
    copies of this; keep them in step.
    """
    value = os.environ.get(name)
    if value:
        return value
    found = ""
    path = Path(os.environ.get("VAPULA_CLIENT_CONFIG") or CLIENT_CONFIG).expanduser()
    try:
        lines = path.read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        lines = []
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, rest = line.partition("=")
        if key.strip() == name:
            found = rest.strip()
    return found or default


class BridgeError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status  # The HTTP status of a refused request, else None.


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def read_secret(path):
    value = Path(path).read_text().strip()
    if not value:
        raise BridgeError(f"empty credential: {path}")
    return value


def load_state(path):
    try:
        state = json.loads(Path(path).read_text())
        if not state.get("sessionId") or not state.get("sessionToken"):
            raise ValueError("missing session credential")
        return state
    except (FileNotFoundError, ValueError) as exc:
        raise BridgeError(f"invalid session state: {exc}") from exc


def save_state(path, state):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(state, stream)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def request(base, path, token, method="GET", body=None, timeout=10, raw=None, content_type=None):
    """*body* is sent as JSON; *raw* bytes with *content_type* instead, for an upload."""
    data = json.dumps(body).encode() if body is not None else raw
    kind = content_type if raw is not None and body is None else "application/json"
    req = urllib.request.Request(base.rstrip("/") + "/api/v1/coordination" + path,
                                 data=data, method=method,
                                 headers={"Authorization": f"Bearer {token}",
                                          **({"Content-Type": kind} if data is not None else {})})
    try:
        # urllib forwards Authorization on redirects, including cross-origin.
        with urllib.request.build_opener(NoRedirect).open(req, timeout=timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        try:
            detail = json.load(exc)
        except (ValueError, OSError):
            detail = {}
        raise BridgeError(f"HTTP {exc.code}: {detail.get('code') or detail.get('error') or exc.reason}",
                          exc.code) from exc
    except urllib.error.URLError as exc:
        raise BridgeError(f"coordinator unavailable: {exc.reason}") from exc


def run(args):
    if args.command == "start":
        if Path(args.state_file).exists():
            raise BridgeError("session state already exists; disconnect or choose another state file")
        registered = request(args.url, "/sessions", read_secret(args.token_file), "POST", {
            "schemaVersion": 1, "instanceId": args.instance_id, "runtime": args.runtime,
            "repository": args.repository,
            "model": {"provider": args.provider, "id": args.model},
            "capabilities": {"supportsSafePause": False, "supportsPromptInjection": False,
                             "supportsWorkspaceSwitch": False},
        })
        save_state(args.state_file, registered)
        return {"sessionId": registered["sessionId"], "heartbeatIntervalSeconds":
                registered["heartbeatIntervalSeconds"]}

    state = load_state(args.state_file)
    token = state["sessionToken"]
    session = state["sessionId"]
    if args.command == "heartbeat":
        return request(args.url, f"/sessions/{session}/heartbeat", token, "POST",
                       {"status": args.status, **({"beadId": args.bead_id} if args.bead_id else {})})
    if args.command == "agents":
        return request(args.url, "/agents", token)
    if args.command == "inbox":
        path = "/inbox" + (f"?after={args.after}" if args.after is not None else "")
        return request(args.url, path, token)
    if args.command == "ack":
        return request(args.url, f"/messages/{args.message_id}/ack", token, "POST", {"state": args.state})
    if args.command == "send":
        if bool(args.to_agent) == bool(args.to_session):
            raise BridgeError("choose exactly one recipient")
        body = Path(args.body_file).read_text() if args.body_file else args.body
        if not body:
            raise BridgeError("message body is empty")
        return request(args.url, "/messages", token, "POST", {
            "to": {"agentId": args.to_agent} if args.to_agent else {"sessionId": args.to_session},
            "body": body, "clientRef": args.client_ref, "priority": args.priority})
    if args.command == "disconnect":
        result = request(args.url, f"/sessions/{session}", token, "DELETE")
        Path(args.state_file).unlink()
        return result
    if args.command == "watch":
        interval = args.interval or max(1, state.get("heartbeatIntervalSeconds", 10) / 2)
        while True:
            request(args.url, f"/sessions/{session}/heartbeat", token, "POST", {"status": args.status})
            inbox = request(args.url, "/inbox", token)
            for message in inbox.get("messages", []):
                print(json.dumps(message), flush=True)
            time.sleep(interval)
    raise BridgeError("unknown command")


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--url", default=client_setting("VAPULA_URL", DEFAULT_URL))
    p.add_argument("--token-file", default=str(Path.home() / ".config/vapula/coordination-token"))
    p.add_argument("--state-file", required=True, help="private per-session JSON state (mode 0600)")
    commands = p.add_subparsers(dest="command", required=True)
    start = commands.add_parser("start")
    for key in ("instance-id", "runtime", "provider", "model"):
        start.add_argument("--" + key, required=True)
    start.add_argument("--repository")
    heartbeat = commands.add_parser("heartbeat")
    heartbeat.add_argument("--status", choices=("idle", "working", "blocked", "awaiting_reply"), default="idle")
    heartbeat.add_argument("--bead-id")
    commands.add_parser("agents")
    inbox = commands.add_parser("inbox")
    inbox.add_argument("--after", type=int)
    ack = commands.add_parser("ack")
    ack.add_argument("message_id")
    ack.add_argument("--state", choices=("surfaced", "read"), default="surfaced")
    send = commands.add_parser("send")
    recipient = send.add_mutually_exclusive_group(required=True)
    recipient.add_argument("--to-agent")
    recipient.add_argument("--to-session")
    content = send.add_mutually_exclusive_group(required=True)
    content.add_argument("--body")
    content.add_argument("--body-file")
    send.add_argument("--client-ref", required=True)
    send.add_argument("--priority", choices=("normal", "urgent"), default="normal")
    commands.add_parser("disconnect")
    watch = commands.add_parser("watch")
    watch.add_argument("--status", choices=("idle", "working", "blocked", "awaiting_reply"), default="idle")
    watch.add_argument("--interval", type=float)
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result = run(args)
        print(json.dumps(result))
        return 0
    except (BridgeError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
