"""Worker-facing, read-only view of the repositories the fleet's Gitea bot can see.

Workers hold no credentials, so they cannot search Gitea for reusable code
themselves. This server holds the bot token on the host and answers a fixed
set of GET routes, each mapped to one read-only Gitea API call. Nothing a
worker sends is forwarded as a path, header or method: the token's write
access never reaches a worker.

The token is the owner's, scoped to read:repository (service.py), so every
repository the owner has, including new ones, is in the catalog with no
per-repository setup. The owner is a site admin who can also read other
users' repositories, so only *owners* are served.
"""

from __future__ import annotations

import http.server
import json
import re
import urllib.error
import urllib.request
from urllib.parse import parse_qs, quote, urlencode, urlsplit

REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
REF = re.compile(r"[A-Za-z0-9_./-]{1,200}")
SEARCH_LIMIT = 20
TREE_LIMIT = 5000
FILE_LIMIT = 2 * 1024 * 1024
ARCHIVE_LIMIT = 100 * 1024 * 1024
UPSTREAM_TIMEOUT = 60
CHUNK = 64 * 1024
USAGE = """Read-only catalog of the Gitea repositories the fleet can reuse.
GET /search?q=TEXT                     repositories matching TEXT in name or description
GET /readme?repo=OWNER/NAME            the repository's README
GET /tree?repo=OWNER/NAME[&ref=REF]    every file path at REF (default branch if omitted)
GET /file?repo=OWNER/NAME&path=P[&ref=REF]   one file's raw content
GET /archive?repo=OWNER/NAME[&ref=REF] the source as .tar.gz
"""


class BadRequest(Exception):
    pass


class NotServed(Exception):
    """A repository outside the catalog's owners; answered exactly like a missing one."""


class Upstream:
    """The Gitea API, read with the bot token. GET only."""

    def __init__(self, base: str, token: str):
        self.base = base.rstrip("/") + "/api/v1"
        self.token = token

    def open(self, path: str, query: dict | None = None):
        url = self.base + path + ("?" + urlencode(query) if query else "")
        request = urllib.request.Request(url, headers={"Authorization": f"token {self.token}",
                                                       "Accept": "application/json"})
        return urllib.request.urlopen(request, timeout=UPSTREAM_TIMEOUT)

    def json(self, path: str, query: dict | None = None):
        with self.open(path, query) as response:
            return json.loads(response.read(FILE_LIMIT))


def _repo(query, owners: frozenset[str] | None) -> str:
    repo = (query.get("repo") or [""])[0]
    if not REPO.fullmatch(repo) or ".." in repo:
        raise BadRequest("repo must be OWNER/NAME")
    if not _served(repo, owners):
        raise NotServed(repo)
    return repo


def _served(repo: str, owners: frozenset[str] | None) -> bool:
    return owners is None or repo.split("/", 1)[0].lower() in owners


def _ref(query, upstream: Upstream, repo: str) -> str:
    ref = (query.get("ref") or [""])[0]
    if not ref:
        return upstream.json(f"/repos/{repo}")["default_branch"]
    if not REF.fullmatch(ref) or ".." in ref:
        raise BadRequest("invalid ref")
    return ref


def _path(query) -> str:
    path = (query.get("path") or [""])[0].strip("/")
    if not path or ".." in path.split("/") or "\\" in path or len(path) > 500:
        raise BadRequest("invalid path")
    return path


def search(upstream: Upstream, query, owners: frozenset[str] | None = None) -> list[dict]:
    text = (query.get("q") or [""])[0].strip()
    if not text or len(text) > 100:
        raise BadRequest("q is required (at most 100 characters)")
    found = upstream.json("/repos/search", {"q": text, "includeDesc": "true", "limit": SEARCH_LIMIT,
                                            "sort": "updated", "order": "desc"})
    return [{"repo": r["full_name"], "description": r.get("description") or "",
             "language": r.get("language") or "", "topics": r.get("topics") or [],
             "updated": r.get("updated_at"), "default_branch": r.get("default_branch"),
             "archived": bool(r.get("archived"))}
            for r in found.get("data") or [] if _served(r["full_name"], owners)]


def readme_path(upstream: Upstream, repo: str, ref: str) -> str:
    entries = upstream.json(f"/repos/{repo}/contents", {"ref": ref})
    names = sorted((e["name"] for e in entries if e.get("type") == "file"
                    and e["name"].lower().startswith("readme")),
                   key=lambda name: (name.lower() != "readme.md", name))
    if not names:
        raise FileNotFoundError("no README")
    return names[0]


def tree(upstream: Upstream, repo: str, ref: str) -> dict:
    paths, page = [], 1
    while len(paths) < TREE_LIMIT:
        found = upstream.json(f"/repos/{repo}/git/trees/{quote(ref, safe='')}",
                              {"recursive": "true", "per_page": 1000, "page": page})
        batch = [e["path"] for e in found.get("tree") or [] if e.get("type") == "blob"]
        paths.extend(batch)
        if not found.get("truncated") or not batch:
            break
        page += 1
    return {"repo": repo, "ref": ref, "paths": paths[:TREE_LIMIT], "truncated": len(paths) > TREE_LIMIT}


def make_handler(upstream: Upstream, owners=None, log=print):
    """*owners*, when given, limits the catalog to repositories of those users or orgs."""
    owners = frozenset(owner.lower() for owner in owners) if owners else None

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 60

        def log_message(self, format, *args):  # noqa: A002 - BaseHTTPRequestHandler's name
            log(f"catalog: {self.address_string()} {format % args}")

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, value) -> None:
            self._send(status, json.dumps(value, indent=1).encode() + b"\n", "application/json")

        def _stream(self, response, limit: int, content_type: str) -> None:
            length = response.headers.get("Content-Length")
            if length and int(length) > limit:
                self._json(413, {"error": f"larger than {limit} bytes"})
                return
            data = response.read(limit + 1)
            if len(data) > limit:
                self._json(413, {"error": f"larger than {limit} bytes"})
                return
            self._send(200, data, content_type)

        def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler's name
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            try:
                if url.path in ("/", "/help"):
                    self._send(200, USAGE.encode(), "text/plain; charset=utf-8")
                elif url.path == "/health":
                    self._json(200, {"ok": True})
                elif url.path == "/search":
                    self._json(200, search(upstream, query, owners))
                elif url.path == "/tree":
                    repo = _repo(query, owners)
                    self._json(200, tree(upstream, repo, _ref(query, upstream, repo)))
                elif url.path in ("/readme", "/file"):
                    repo = _repo(query, owners)
                    ref = _ref(query, upstream, repo)
                    path = readme_path(upstream, repo, ref) if url.path == "/readme" else _path(query)
                    with upstream.open(f"/repos/{repo}/raw/{quote(path)}", {"ref": ref}) as response:
                        self._stream(response, FILE_LIMIT, "text/plain; charset=utf-8")
                elif url.path == "/archive":
                    repo = _repo(query, owners)
                    ref = _ref(query, upstream, repo)
                    with upstream.open(f"/repos/{repo}/archive/{quote(ref, safe='')}.tar.gz") as response:
                        self._stream(response, ARCHIVE_LIMIT, "application/gzip")
                else:
                    self._json(404, {"error": "unknown route; GET / for usage"})
            except BadRequest as exc:
                self._json(400, {"error": str(exc)})
            except FileNotFoundError as exc:
                self._json(404, {"error": str(exc)})
            except NotServed:
                self._json(404, {"error": "not found"})
            except urllib.error.HTTPError as exc:
                # A repository the bot cannot read looks the same as a missing one.
                status = 404 if exc.code in (401, 403, 404) else 502
                self._json(status, {"error": "not found" if status == 404 else f"gitea returned {exc.code}"})
            except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as exc:
                self._json(502, {"error": f"gitea unavailable ({exc.__class__.__name__})"})

        def _refuse(self):
            self._json(405, {"error": "read-only: GET only"})

        do_POST = do_PUT = do_PATCH = do_DELETE = _refuse

    return Handler


def serve(address, handler) -> http.server.ThreadingHTTPServer:
    server = http.server.ThreadingHTTPServer(address, handler)
    server.daemon_threads = True
    return server
