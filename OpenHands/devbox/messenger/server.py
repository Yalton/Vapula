"""Fleet Messenger HTTP: login, JSON API, server-sent events, and the UI.

`App.handle` is a pure function of the request so it is tested without
sockets; `serve` adapts it to http.server and adds the streaming route.
"""

from __future__ import annotations

import json
import mimetypes
import re
import secrets
import sys
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from fleet import view_registry
from messenger import capacity, config, tickets

PUBLIC_THREAD = ("id", "kind", "contact", "repo", "title", "issue", "instruction", "state", "reason",
                 "pr_number", "pr_url", "followups", "repo_created", "planner", "bead_seq", "created_at", "updated_at")
COOKIE = "fm_session"
MAX_BODY = 65536
KEEPALIVE_SECONDS = 5
LIVE_STATES = {"starting", "planning", "running"}
TICKET_REF = re.compile(r"\b([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)\b")


class RequestError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status, self.message = status, message


def body_length(headers):
    """Validated Content-Length (0 when absent); raises RequestError(400/413)."""
    raw = headers.get("Content-Length")
    if raw is None or str(raw).strip() == "":
        return 0
    try:
        length = int(str(raw).strip())
    except ValueError:
        raise RequestError(400, "invalid Content-Length") from None
    if length < 0:
        raise RequestError(400, "invalid Content-Length")
    if length > MAX_BODY:
        raise RequestError(413, "request body too large")
    return length


def public_thread(row):
    data = {k: row.get(k) for k in PUBLIC_THREAD}
    data["readonly"] = row.get("kind") != "direct"
    data["repo_created"] = bool(row.get("repo_created"))
    data["planner"] = row.get("planner", "")
    data["bead_seq"] = row.get("bead_seq", 0)
    data["beads"] = []
    return data


def _after(query):
    try:
        return int((query.get("after") or ["0"])[0] or 0)
    except ValueError:
        return 0


class App:
    def __init__(self, cfg, store, engine, *, wake, ui_dir, can_write=lambda repo: True, live_usage=None):
        self.cfg, self.store, self.engine, self.wake = cfg, store, engine, wake
        self.live_usage = live_usage or capacity.LiveUsage()
        self.ui_dir = Path(ui_dir) if ui_dir else None
        self.can_write = can_write
        self.sessions = set()
        self.login_lock = threading.Lock()  # one scrypt check at a time

    # -- helpers
    def _json(self, status, body, headers=None):
        return status, {"Content-Type": "application/json", **(headers or {})}, json.dumps(body).encode()

    def authed(self, headers):
        cookie = SimpleCookie(headers.get("Cookie") or "")
        return COOKIE in cookie and cookie[COOKIE].value in self.sessions

    # -- routing
    def handle(self, method, path, headers, body):
        url = urlsplit(path)
        query = parse_qs(url.query)
        if method == "POST":
            denied = self._csrf(headers, login=url.path == "/login")
            if denied:
                return denied
        if method == "POST" and url.path == "/login":
            return self._login(body)
        if not url.path.startswith("/api/"):
            return self._static(url.path)
        if not self.authed(headers):
            return self._json(401, {"error": "login required"})
        try:
            payload = json.loads(body or b"null")
        except ValueError:
            return self._json(400, {"error": "invalid JSON"})
        routes = [
            ("GET", r"/api/contacts", self._contacts),
            ("GET", r"/api/alerts", self._alerts),
            ("POST", r"/api/alerts/dismiss", self._dismiss_alert),
            ("GET", r"/api/contacts/([a-z0-9-]+)/threads", self._threads),
            ("POST", r"/api/contacts/([a-z0-9-]+)/threads", self._create),
            ("GET", r"/api/threads/([A-Za-z0-9_.-]+)", self._thread),
            ("GET", r"/api/threads/([A-Za-z0-9_.-]+)/events", self._events),
            ("POST", r"/api/threads/([A-Za-z0-9_.-]+)/messages", self._message),
            ("POST", r"/api/threads/([A-Za-z0-9_.-]+)/retry", self._retry),
        ]
        for verb, pattern, handler in routes:
            match = re.fullmatch(pattern, url.path)
            if match and verb == method:
                return handler(*match.groups(), payload=payload, query=query)
        return self._json(404, {"error": "not found"})

    def _csrf(self, headers, login=False):
        """Reject cross-site simple POSTs: JSON content type and same-origin."""
        h = {k.lower(): v for k, v in headers.items()}
        origin = h.get("origin")
        if origin and urlsplit(origin).netloc != (h.get("host") or ""):
            return self._json(403, {"error": "cross-origin request refused"})
        if not login and not (h.get("content-type") or "").lower().startswith("application/json"):
            return self._json(415, {"error": "Content-Type must be application/json"})
        return None

    def _login(self, body):
        try:
            password = json.loads(body or b"{}").get("password") or ""
        except (ValueError, AttributeError):
            password = ""
        if not isinstance(password, str):
            password = ""  # a non-string is simply a wrong password
        with self.login_lock:
            ok = config.check_password(self.cfg.password_scrypt, password)
            if not ok:
                time.sleep(1)  # slow down guessing
        if not ok:
            return self._json(401, {"error": "wrong password"})
        token = secrets.token_urlsafe(32)
        self.sessions.add(token)
        return self._json(200, {"ok": True}, {
            "Set-Cookie": f"{COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/"})

    def _contacts(self, payload=None, query=None):
        return self._json(200, [{"id": c.id, "name": c.name, "tier": c.tier, "provider": c.provider,
                                 "modes": list(c.modes)} for c in self.cfg.contacts])

    def _alerts(self, payload=None, query=None):
        """Controller alerts, newest first, each linked to its ticket thread when one is named."""
        result = []
        for alert in reversed(view_registry.alerts()):
            item = {**alert, "repo": None, "issue": None, "thread": None, "contact": None}
            match = TICKET_REF.search(alert["text"])
            if match:
                item["repo"], item["issue"] = match.group(1), int(match.group(2))
                row = self.store.ticket_for(item["repo"], item["issue"])
                if row is not None:
                    item["thread"] = row["id"]
                    item["contact"] = next((c.id for c in self.cfg.contacts
                                            if row.get("tier") in tickets.ticket_tiers(c)), None)
            result.append(item)
        return self._json(200, result)

    def _dismiss_alert(self, payload=None, query=None):
        payload = payload if isinstance(payload, dict) else {}
        if payload.get("all") is True:
            view_registry.clear_alerts()
            return self._json(200, {"ok": True})
        text, at = payload.get("text"), payload.get("time")
        if not isinstance(text, str) or not isinstance(at, str):
            return self._json(400, {"error": "text and time must be strings"})
        if not view_registry.dismiss_alert(text, at):
            return self._json(404, {"error": "no such alert"})
        return self._json(200, {"ok": True})

    def _threads(self, contact_id, payload=None, query=None):
        contact = self.cfg.contact(contact_id)
        if contact is None:
            return self._json(404, {"error": "no such contact"})
        rows = self.store.threads_for(contact_id, tickets.ticket_tiers(contact))
        return self._json(200, [{**public_thread(r), "beads": [
            {key: bead[key] for key in ("seq", "title", "state", "note")}
            for bead in self.store.plan(r["id"], r.get("followups", 0))
        ]} for r in rows])

    def _create(self, contact_id, payload=None, query=None):
        contact = self.cfg.contact(contact_id)
        if contact is None:
            return self._json(404, {"error": "no such contact"})
        if "direct" not in contact.modes:
            return self._json(403, {"error": f"{contact.name} only works tickets"})
        payload = payload if isinstance(payload, dict) else {}
        if "repo" in payload and not isinstance(payload["repo"], str):
            # A falsy non-string must never read as "create a new repository".
            return self._json(400, {"error": "repository must be a string"})
        instruction = payload.get("instruction", "")
        if not isinstance(instruction, str):
            return self._json(400, {"error": "instruction must be a string"})
        repo = payload.get("repo", "").strip()
        instruction = instruction.strip()
        if repo:
            if not config.REPO.match(repo):
                return self._json(400, {"error": "repository must look like owner/name"})
            if not self.can_write(repo):
                return self._json(403, {"error": f"the bot cannot write to {repo}"})
        if not instruction or len(instruction) > 8000:
            return self._json(400, {"error": "instruction must be 1-8000 characters"})
        tid = self.store.create_direct(contact_id, repo, instruction)
        self.wake.set()
        return self._json(201, public_thread(self.store.thread(tid)))

    def _thread(self, thread_id, payload=None, query=None):
        row = self.store.thread(thread_id)
        if row is None:
            return self._json(404, {"error": "no such thread"})
        return self._json(200, self._thread_data(row))

    def _thread_data(self, row):
        """A public thread with the owner's messages; attempt ids stay private."""
        data = public_thread(row)
        data["messages"] = [{"text": m["text"], "created_at": m["created_at"],
                             "delivered": m["attempt_id"] is not None}
                            for m in self.store.messages(row["id"])]
        data["beads"] = [{key: bead[key] for key in ("seq", "title", "state", "note")}
                          for bead in self.store.plan(row["id"], row.get("followups", 0))]
        data["bead_plans"] = [{
            "series": series,
            "beads": [{key: bead[key] for key in ("seq", "title", "state", "note")}
                      for bead in self.store.plan(row["id"], series)],
        } for series in range(row.get("followups", 0) + 1)
            if self.store.plan(row["id"], series)]
        data["live_usage"] = self._live_usage(row)
        return data

    def _live_usage(self, row):
        """The running worker's broker usage so far; None when idle or the broker is unreachable."""
        if row.get("state") not in LIVE_STATES:
            return None
        if row.get("kind") == "ticket":
            container = row.get("container")
        else:
            attempt = self.store.current_attempt(row["id"])
            container = attempt["container"] if attempt and not attempt["finished_at"] else None
        try:
            return self.live_usage.get(container)
        except Exception as exc:  # noqa: BLE001 - usage is decoration; the thread must still load
            print(f"messenger: live usage unavailable ({type(exc).__name__})", file=sys.stderr)
            return None

    def _events(self, thread_id, payload=None, query=None):
        if self.store.thread(thread_id) is None:
            return self._json(404, {"error": "no such thread"})
        after = _after(query)
        items = self._tagged(thread_id, self.store.events(thread_id, after=after))
        return self._json(200, {"items": items, "next": items[-1]["seq"] if items else after})

    def _tagged(self, thread_id, items):
        """Mark who wrote each user-role message the agent received.

        Every prompt reaches the agent as a user MessageEvent. One whose text is
        an owner message is that message's echo ("owner"); anything
        else was generated by the controller ("controller").
        """
        users = [item for item in items if _user_text(item["event"]) is not None]
        if not users:
            return items
        # All messages, not only delivered ones: the echo can be read before
        # the engine records the delivery.
        sent = {m["text"].strip() for m in self.store.messages(thread_id)}
        for item in users:
            item["origin"] = "owner" if _user_text(item["event"]) in sent else "controller"
        return items

    def _message(self, thread_id, payload=None, query=None):
        if self.store.thread(thread_id) is None:
            return self._json(404, {"error": "no such thread"})
        text = payload.get("text") if isinstance(payload, dict) else None
        try:
            result = self.engine.post_message(thread_id, text if isinstance(text, str) else "")
        except PermissionError as exc:
            return self._json(403, {"error": str(exc)})
        except ValueError as exc:
            return self._json(400, {"error": str(exc)})
        self.wake.set()
        return self._json(202, {"ok": True, "result": result})

    def _retry(self, thread_id, payload=None, query=None):
        if self.store.thread(thread_id) is None:
            return self._json(404, {"error": "no such thread"})
        self.engine.retry(thread_id)
        self.wake.set()
        return self._json(202, {"ok": True})

    def _static(self, path):
        if self.ui_dir is None:
            return 404, {"Content-Type": "text/plain"}, b"UI not built"
        root = self.ui_dir.resolve()
        target = (root / unquote(path).lstrip("/")).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            target = root / "index.html"  # client-side routes
        if not target.is_file():
            return 404, {"Content-Type": "text/plain"}, b"UI not built"
        kind = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        return 200, {"Content-Type": kind}, target.read_bytes()

    # -- streaming (used by serve)
    def stream(self, thread_id, after, write, alive):
        """Push new events and thread changes until *alive()* is false.

        A keepalive goes out at once and then every KEEPALIVE_SECONDS: Firefox
        closes an EventSource for good (no reconnect) after about 15 s without
        a byte, which an idle thread would otherwise reach.
        """
        row = self.store.thread(thread_id)
        version = row["version"]
        write(None)
        write({"type": "thread", "thread": self._thread_data(row)})
        last_ping = time.monotonic()
        while alive():
            for item in self._tagged(thread_id, self.store.events(thread_id, after=after)):
                after = item["seq"]
                write({"type": "event", **item})
            row = self.store.thread(thread_id)
            if row["version"] != version:
                version = row["version"]
                write({"type": "thread", "thread": self._thread_data(row)})
            if time.monotonic() - last_ping > KEEPALIVE_SECONDS:
                write(None)
                last_ping = time.monotonic()
            time.sleep(1)


def _user_text(event):
    """The stripped text of a user-role MessageEvent, or None for any other event."""
    if not isinstance(event, dict) or event.get("kind") != "MessageEvent":
        return None
    message = event.get("llm_message")
    if not isinstance(message, dict) or message.get("role") != "user":
        return None
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    return "".join(part if isinstance(part, str) else str(part.get("text") or "")
                   if isinstance(part, dict) else "" for part in content).strip()


def serve(app, host, port):
    class Handler(BaseHTTPRequestHandler):
        def _respond(self, method):
            url = urlsplit(self.path)
            match = re.fullmatch(r"/api/threads/([A-Za-z0-9_.-]+)/stream", url.path)
            if method == "GET" and match:
                return self._stream(match.group(1), url)
            try:
                body = self.rfile.read(body_length(self.headers) or 0)
            except RequestError as exc:
                self.close_connection = True  # the unread body must not be parsed as a request
                return self._send(exc.status, {"Content-Type": "application/json"},
                                  json.dumps({"error": exc.message}).encode())
            try:
                status, headers, payload = app.handle(method, self.path, dict(self.headers), body)
            except Exception as exc:  # noqa: BLE001
                print(f"messenger: request failed ({type(exc).__name__})", file=sys.stderr)
                status, headers = 500, {"Content-Type": "application/json"}
                payload = json.dumps({"error": "internal error"}).encode()
            self._send(status, headers, payload)

        def _send(self, status, headers, payload):
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _stream(self, thread_id, url):
            if not app.authed(dict(self.headers)) or app.store.thread(thread_id) is None:
                self.send_error(401 if not app.authed(dict(self.headers)) else 404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            alive = [True]

            def write(item):
                try:
                    line = ": keepalive\n\n" if item is None else f"data: {json.dumps(item)}\n\n"
                    self.wfile.write(line.encode())
                    self.wfile.flush()
                except OSError:
                    alive[0] = False

            app.stream(thread_id, _after(parse_qs(url.query)), write, lambda: alive[0])

        def do_GET(self):
            self._respond("GET")

        def do_POST(self):
            self._respond("POST")

        def log_message(self, fmt, *args):
            pass  # requests carry cookies; keep them out of the journal

    ThreadingHTTPServer((host, port), Handler).serve_forever()
