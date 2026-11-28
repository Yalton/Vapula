"""`vapula run` (bin/vapula): the compute client of docs/compute-offload.md.

Most tests run the client as a shell would, against two scripted stand-ins on
127.0.0.1: one for Vapula's compute routes (it gives each run an id, a host
and a ticket, as the router does) and one for a runner's data port. They need
neither Docker, nor the runner, nor the controller. RealRunnerTests start the
runner of runner/ in this process behind the stand-in router: once with the
runner tests' stand-in `docker`, and once with real containers from
`run-python:local` (or $RUNNER_TEST_IMAGE), skipped when that image is not
present locally, as in runner/tests. The client against the real router is
tests/test_compute_end_to_end.py.

The client must run on Python 3.9, so this module does too, and it takes
nothing from conftest.py:

    uv run --no-project --python 3.9 --with pytest python -m pytest --noconftest tests/test_vapula_run.py
"""

from __future__ import annotations

import ast
import base64
import gzip
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "bin" / "vapula"
sys.path.insert(0, str(ROOT / "runner"))

from vapula_runner import execute as runner_execute  # noqa: E402
from vapula_runner import server as runner_server  # noqa: E402
from vapula_runner import ticket as runner_ticket  # noqa: E402

SECRET = "ticket-secret-never-printed-0123456789abcdef"     # the runner's; the stand-in router signs with it
TOKEN = "vap_job-api-token-never-printed-0123456789"
IMAGE = os.environ.get("RUNNER_TEST_IMAGE", "run-python:local")

SPEC_FILE = '''\
image    = "gitea.example/fleet/run-dotnet8:latest"   # must be on the controller's allowlist
requires = ["dotnet8"]
cpus     = 8
timeout  = 3600

[cache]                       # named volumes that survive between runs
nuget = "/home/worker/.nuget/packages"

[warm]                        # build directories kept between runs (opt-in, see below)
paths = ["bin", "obj", "tests/Core.Tests/bin", "tests/Core.Tests/obj/"]

[snapshot]
exclude = ["Assets/**/*.png", "*.import"]   # on top of .gitignore

[outputs]                     # copied back into the caller's tree after the run
paths = ["TestResults/**"]
'''


def load_cli():
    loader = importlib.machinery.SourceFileLoader("vapula_cli_run", str(CLI))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("vapula_cli_run", loader))
    with patch.object(sys, "dont_write_bytecode", True):    # no bin/__pycache__ beside the client
        loader.exec_module(module)
    return module


cli = load_cli()
# What `vapula run` asks Vapula for at a time, here: a client that waits longer asks again (vap-oq6f.63).
SPAN_SECONDS = 0.4
SPAN = {"VAPULA_RUN_WAIT_SPAN": str(SPAN_SECONDS)}


def git(repo, *arguments):
    return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                           "-c", "commit.gpgsign=false", "-c", "maintenance.auto=false", "-c", "advice.detachedHead=false",
                           *arguments], cwd=str(repo), check=True, capture_output=True,
                          env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull}).stdout


def frame(kind: bytes, payload=b"") -> bytes:
    if isinstance(payload, dict):
        payload = json.dumps(payload).encode()
    return kind + struct.pack("!I", len(payload)) + payload


def exited(status=0, outcome="exited", outputs=None, **more) -> bytes:
    return frame(b"X", {"run_id": "r", "state": "finished", "detached": False, "exit_status": status,
                        "outcome": outcome, "error": "", "clean": True, "outputs": outputs, **more})


def stream(*parts):
    """An attached run's answer: frames, and callables that are given the handler between them."""
    def answer(handler, request):
        handler.send_response(200)
        handler.send_header("Content-Type", "application/vnd.vapula.run-stream")
        handler.send_header("Connection", "close")
        handler.end_headers()
        for part in parts:
            if callable(part):
                part(handler)
            else:
                handler.wfile.write(part)
                handler.wfile.flush()
    return answer


def answer_json(status, body, headers=()):
    def answer(handler, request):
        data = json.dumps(body).encode()
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(data)))
        for name, value in headers:
            handler.send_header(name, value)
        handler.end_headers()
        handler.wfile.write(data)
    return answer


def answer_bytes(data):
    def answer(handler, request):
        handler.send_response(200)
        handler.send_header("Content-Type", "application/gzip")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)
    return answer


class FakeRunner:
    """A scripted data port on 127.0.0.1. `script[(method, action)]` answers; every request is recorded."""

    def __init__(self):
        self.requests = []
        self.connections = 0
        self.script = {}
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *arguments):
                pass

            def answer(self):
                self.close_connection = True
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                route = re.fullmatch(r"/v1/runs/([^/]+)(/outputs|/cancel)?", self.path)
                encoded = self.headers.get("Vapula-Run", "")
                sent = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)) if encoded else None
                request = {"method": self.command, "run_id": route.group(1), "action": route.group(2) or "",
                           "ticket": self.headers.get("Authorization", "").partition(" ")[2], "body": body,
                           "sent": sent, "run": json.loads(sent) if encoded else None}
                outer.requests.append(request)
                try:
                    outer.script[(self.command, request["action"])](self, request)
                except (OSError, KeyError):
                    pass

            do_GET = do_POST = answer

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def process_request(self, request, address):
                outer.connections += 1
                super().process_request(request, address)

        self.server = Server(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def of(self, method, action=""):
        return [request for request in self.requests if (request["method"], request["action"]) == (method, action)]


class FakeRouter:
    """Vapula's compute routes, scripted. Unless `script[name]` says otherwise it answers as the
    router does: `create` (POST /runs) gives the run an id, the host `testbox`, the data port
    of *runner_port* and a ticket signed with SECRET for the request it was sent; `ticket`
    (POST /runs/ID/ticket) gives a fresh one signed for no request; `stop` (POST /runs/ID/stop),
    `view` (GET /runs/ID) and `pool` (GET /pool) answer 200."""

    def __init__(self, runner_port, secret=SECRET):
        self.runner_port, self.secret = runner_port, secret
        self.requests = []
        self.tickets = []
        self.script = {}
        self.lifetime = 300         # of the ticket that comes with the run
        self.fresh_lifetime = 300   # of one asked for later
        self.pool_facts = {}        # what GET /pool says besides the hosts and the queue
        self.hosts = [{"name": "testbox", "labels": ["linux", "python"], "cores": 16, "free_cores": 12,
                       "memory_mb": 64000, "pressure": 1.5, "running": 1, "enabled": True, "live": True,
                       "runner_version": "0.1", "disk": None}]
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *arguments):
                pass

            def answer(self):
                self.close_connection = True
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                route = re.fullmatch(r"/api/v1/compute/(runs|pool)(?:/([^/]+))?(/stop|/ticket)?",
                                     self.path.partition("?")[0])
                name = {("POST", "runs", False, None): "create", ("POST", "runs", True, "/stop"): "stop",
                        ("POST", "runs", True, "/ticket"): "ticket",
                        ("GET", "runs", True, None): "view", ("GET", "pool", False, None): "pool"}.get(
                    (self.command, route.group(1), bool(route.group(2)), route.group(3))) if route else None
                request = {"name": name, "method": self.command, "path": self.path, "run_id": route and route.group(2),
                           "token": self.headers.get("Authorization", ""), "raw": raw,
                           "body": json.loads(raw) if raw else None}
                outer.requests.append(request)
                try:
                    if self.command == "POST" and self.headers.get("Content-Type") != "application/json":
                        return answer_json(415, {"error": "Content-Type must be application/json"})(self, request)
                    outer.script.get(name, getattr(outer, f"answer_{name}"))(self, request)
                except OSError:
                    pass

            do_GET = do_POST = answer

        class Server(ThreadingHTTPServer):
            daemon_threads = True

        self.server = Server(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def answer_create(self, handler, request):
        run_id = "r-" + uuid.uuid4().hex
        expires = int(time.time()) + self.lifetime
        # As the router: signed for the canonical encoding of the object that arrived.
        ticket = runner_ticket.sign(self.secret, run_id, "tester", expires,
                                    runner_ticket.canonical_request(request["body"]["request"]))
        self.tickets.append(ticket)
        answer_json(201, {"run": {"id": run_id, "state": "running", "host": "testbox"}, "host": "testbox",
                          "data_url": f"http://127.0.0.1:{self.runner_port}", "ticket": ticket,
                          "ticket_expires": expires})(handler, request)

    def answer_ticket(self, handler, request):
        expires = int(time.time()) + self.fresh_lifetime
        ticket = runner_ticket.sign(self.secret, request["run_id"], "tester", expires)   # no request: cannot start
        self.tickets.append(ticket)
        answer_json(200, {"id": request["run_id"], "state": "finished", "host": "testbox",
                          "data_url": f"http://127.0.0.1:{self.runner_port}", "ticket": ticket,
                          "ticket_expires": expires})(handler, request)

    def answer_stop(self, handler, request):
        answer_json(200, {"id": request["run_id"], "state": "running", "stop_requested": True})(handler, request)

    def answer_view(self, handler, request):
        answer_json(200, {"id": request["run_id"], "state": "running", "failure_reason": ""})(handler, request)

    def answer_pool(self, handler, request):
        answer_json(200, {"queue": 0, "hosts": self.hosts, **self.pool_facts})(handler, request)

    def answer_None(self, handler, request):
        answer_json(404, {"error": "not found"})(handler, request)

    def of(self, name):
        return [request for request in self.requests if request["name"] == name]

    def stop(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()


def no_host(wait_for=None):
    """The router's answer when no host was free within the wait."""
    def answer(handler, request):
        if wait_for is not None:
            wait_for.wait(60)
        answer_json(503, {"error": "no host was free within the wait", "reason": "no host free"},
                    [("Retry-After", "30")])(handler, request)
    return answer


class ClientCase(unittest.TestCase):
    """A git working tree, a client.env and a token in a temporary home, and the client run as a shell runs it."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.config = self.home / "client.env"
        self.repo = self.tmp / "tree"
        self.repo.mkdir()
        # In-process calls into the client run git too: keep the owner's git settings out of them.
        isolated = patch.dict(os.environ, {"HOME": str(self.home), "GIT_CONFIG_GLOBAL": os.devnull})
        isolated.start()
        self.addCleanup(isolated.stop)
        git(self.repo, "init", "-q")
        self.write(".gitignore", "ignored.txt\nbuild/\n")
        self.write("tracked.txt", "committed\n")
        self.write("sub/run.sh", "echo run\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "base")

    def write(self, name, text, mtime=None):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text)
        if mtime is not None:
            os.utime(path, ns=(mtime, mtime))
        return path

    def configure(self, port, extra="", token=TOKEN):
        """Point the client at Vapula on *port*, as its other subcommands are: client.env and the token file."""
        self.config.write_text(f"# client tools\nVAPULA_URL = http://127.0.0.1:{port}\n" + extra)
        self.config.chmod(0o644)        # it holds no secret, so it may be as open as the other tools leave it
        self.token_file = self.home / ".config" / "vapula" / "token"
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        if token:
            self.token_file.write_text(token + "\n")
            self.token_file.chmod(0o600)
        elif self.token_file.exists():
            self.token_file.unlink()

    def environment(self, **more):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.home),
               "VAPULA_CLIENT_CONFIG": str(self.config), "GIT_CONFIG_GLOBAL": os.devnull, "TMPDIR": str(self.tmp)}
        env.update(more)
        return env

    def run_cli(self, *arguments, cwd=None, env=None, timeout=60):
        done = subprocess.run([sys.executable, str(CLI), "run", *arguments], cwd=str(cwd or self.repo),
                              env=env or self.environment(), capture_output=True, timeout=timeout)
        self.check_nothing_secret(done.stdout + done.stderr)
        return done

    def check_nothing_secret(self, shown):
        """Neither the token, nor a ticket, nor the runner's secret is ever among what the client prints."""
        self.assertNotIn(TOKEN.encode(), shown, "the token was printed")
        self.assertNotIn(SECRET.encode(), shown, "the secret was printed")
        for router in getattr(self, "routers", ()):
            for ticket in router.tickets:
                self.assertNotIn(ticket.encode(), shown, "a ticket was printed")

    def start_cli(self, *arguments, cwd=None):
        process = subprocess.Popen([sys.executable, str(CLI), "run", *arguments], cwd=str(cwd or self.repo),
                                   env=self.environment(), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        guard = threading.Timer(60, process.kill)
        guard.start()

        def end():
            guard.cancel()
            process.kill()
            process.wait()
            process.stdout.close()
            process.stderr.close()

        self.addCleanup(end)
        return process

    def fake(self, **options):
        """A scripted runner, with the scripted router that sends runs to it as `runner.router`."""
        runner = FakeRunner()
        self.addCleanup(runner.stop)
        runner.router = self.route_to(runner.port, **options)
        return runner

    def route_to(self, port, **options):
        router = FakeRouter(port, **options)
        self.addCleanup(router.stop)
        self.routers = [*getattr(self, "routers", ()), router]
        self.configure(router.port)
        return router

    def snapshot(self, directory="", exclude=(), limit=1 << 30):
        """The snapshot the client would send: ({name: TarInfo}, {name: content}, what was left out)."""
        entries, left_out = cli.snapshot_entries(str(self.repo), exclude)
        packed = io.BytesIO()
        cli.write_snapshot(str(self.repo), entries, directory, packed, limit)
        return (*read_tar(packed.getvalue()), left_out)

    def listing(self, root=None):
        root = root or self.repo
        return sorted(str(path.relative_to(root)) for path in root.rglob("*") if ".git" not in path.parts)


def read_tar(data: bytes):
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        members = {info.name: info for info in archive}
        return members, {name: archive.extractfile(info).read() for name, info in members.items() if info.isreg()}


def tar_of(*members) -> bytes:
    """A gzip tar of (name, content) pairs and ready TarInfo objects."""
    packed = io.BytesIO()
    with gzip.GzipFile(fileobj=packed, mode="wb", mtime=0) as zipped, \
            tarfile.open(fileobj=zipped, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for item in members:
            if isinstance(item, tarfile.TarInfo):
                archive.addfile(item)
                continue
            info = tarfile.TarInfo(item[0])
            info.size, info.mtime, info.mode = len(item[1]), 1_234_567_890, 0o644
            archive.addfile(info, io.BytesIO(item[1]))
    return packed.getvalue()


def special(name, kind, link=""):
    info = tarfile.TarInfo(name)
    info.type, info.linkname = kind, link
    return info


# --- the snapshot ------------------------------------------------------------------

class SnapshotTests(ClientCase):
    def test_it_holds_the_tree_as_it_is_on_disk_and_nothing_git_ignores(self):
        self.write("tracked.txt", "an uncommitted change\n", mtime=1_600_000_000_123_456_789)
        self.write("untracked.txt", "new\n")
        self.write("ignored.txt", "secret\n")
        self.write("build/x.o", "object\n")
        self.write("sub/deep/also new.txt", "deep\n")
        members, content, left_out = self.snapshot()
        self.assertEqual(sorted(members), [".gitignore", "sub/deep/also new.txt", "sub/run.sh", "tracked.txt",
                                           "untracked.txt"])
        self.assertEqual(content["tracked.txt"], b"an uncommitted change\n")
        self.assertEqual(content["untracked.txt"], b"new\n")
        self.assertEqual(left_out, [])
        # Modification times survive to well under a microsecond; owners are not sent.
        self.assertAlmostEqual(members["tracked.txt"].mtime, 1_600_000_000.123456789, places=6)
        self.assertEqual({(info.uid, info.gid, info.uname) for info in members.values()}, {(0, 0, "")})

    def test_excludes_are_taken_out_on_top_of_gitignore(self):
        for name in ("Assets/a.png", "Assets/deep/er/b.png", "Assets/keep.txt", "other/c.png", "x.import",
                     "deep/down/y.import", "logs/one.log", "sub/logs/two.log", "top-only/f", "sub/top-only/f"):
            self.write(name, "x\n")
        members, _, _ = self.snapshot(exclude=["Assets/**/*.png", "*.import", "logs/", "/top-only"])
        self.assertEqual(sorted(members), [".gitignore", "Assets/keep.txt", "other/c.png", "sub/run.sh",
                                           "sub/top-only/f", "tracked.txt"])

    def test_odd_names_links_and_deleted_files(self):
        odd = ["name with space.txt", "new\nline.txt", "-dash.txt", "--help", "tab\there", "ünïcode.txt"]
        for name in odd:
            self.write(name, name + "\n")
        self.write("gone.txt", "soon gone\n")
        self.write("gone-dir/inner.txt", "soon gone\n")
        git(self.repo, "add", "--", "gone.txt", "gone-dir", "-dash.txt")
        os.remove(self.repo / "gone.txt")                   # in the index, not on disk
        shutil.rmtree(self.repo / "gone-dir")
        os.symlink("tracked.txt", self.repo / "link")
        os.symlink("../tracked.txt", self.repo / "sub" / "up")
        os.symlink("nowhere", self.repo / "dangling")
        os.symlink("/etc/hostname", self.repo / "absolute")
        os.symlink("../../outside", self.repo / "sub" / "escapes")
        members, content, left_out = self.snapshot()
        self.assertEqual(sorted(members), sorted([".gitignore", "sub/run.sh", "tracked.txt", "link", "sub/up",
                                                  "dangling", *odd]))
        self.assertEqual(content["new\nline.txt"], b"new\nline.txt\n")
        for name, target in (("link", "tracked.txt"), ("sub/up", "../tracked.txt"), ("dangling", "nowhere")):
            self.assertTrue(members[name].issym(), name)
            self.assertEqual(members[name].linkname, target)
        self.assertEqual(left_out, ["absolute (a link that points outside the tree)",
                                    "sub/escapes (a link that points outside the tree)"])

    def test_a_tracked_file_below_a_directory_that_became_a_link_is_not_read_through_it(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "run.sh").write_text("not this tree's\n")
        shutil.rmtree(self.repo / "sub")
        os.symlink(outside, self.repo / "sub")
        members, content, left_out = self.snapshot()
        self.assertEqual(sorted(members), [".gitignore", "tracked.txt"])
        self.assertEqual(left_out, ["sub (a link that points outside the tree)"])

    def test_a_submodule_and_a_nested_repository_are_left_out_and_reported(self):
        for name in ("module", "nested"):
            inner = self.repo / name
            inner.mkdir()
            git(inner, "init", "-q")
            (inner / "inner.txt").write_text("inner\n")
            git(inner, "add", ".")
            git(inner, "commit", "-qm", "inner")
        git(self.repo, "add", "module")       # a gitlink, as a submodule is
        (self.repo / "module" / "skip.tmp").write_text("skip\n")
        members, _, left_out = self.snapshot(exclude=["module/*.tmp"])
        self.assertEqual(sorted(members), [".gitignore", "module/inner.txt", "sub/run.sh", "tracked.txt"])
        self.assertEqual(left_out, ["nested (a submodule or nested repository)"])

    def test_the_directory_the_command_runs_in_is_in_the_snapshot_even_when_empty(self):
        (self.repo / "empty" / "inside").mkdir(parents=True)
        members, _, _ = self.snapshot(directory="empty/inside")
        self.assertTrue(members["empty"].isdir() and members["empty/inside"].isdir())

    def test_the_runner_unpacks_it_with_the_modification_times(self):
        self.write("tracked.txt", "changed\n", mtime=1_500_000_000_500_000_000)
        os.symlink("tracked.txt", self.repo / "link")
        entries, _ = cli.snapshot_entries(str(self.repo))
        packed = io.BytesIO()
        cli.write_snapshot(str(self.repo), entries, "sub", packed, 1 << 30)
        workspace = self.tmp / "workspace"
        workspace.mkdir()
        packed.seek(0)
        count = runner_server.unpack_snapshot(packed, workspace, max_unpacked_bytes=1 << 20, max_members=100)
        self.assertEqual(count, 5)
        self.assertEqual((workspace / "tracked.txt").stat().st_mtime_ns // 1000, 1_500_000_000_500_000)
        self.assertEqual(os.readlink(workspace / "link"), "tracked.txt")

    def history_snapshot(self, depth, limit=1 << 30, source=None):
        source = str(source or self.repo)
        entries, _ = cli.snapshot_entries(source)
        packed = io.BytesIO()
        cli.write_snapshot(source, entries, "", packed, limit, git_history=depth)
        workspace = self.tmp / "history"
        workspace.mkdir()
        packed.seek(0)
        runner_server.unpack_snapshot(packed, workspace, max_unpacked_bytes=1 << 20, max_members=200)
        return workspace

    def test_shallow_history_in_a_linked_worktree_keeps_only_the_selected_tips_and_disk_changes(self):
        git(self.repo, "commit", "--allow-empty", "-qm", "common")
        common = git(self.repo, "rev-parse", "HEAD")
        linked = self.tmp / "linked worktree"
        git(self.repo, "worktree", "add", "-qb", "topic", str(linked))
        git(self.repo, "update-ref", "refs/remotes/origin/master", "HEAD^")
        git(self.repo, "commit", "--allow-empty", "-qm", "upstream")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        git(self.repo, "remote", "add", "origin", "https://user:test-token@example.test/example/repo")
        git(self.repo, "config", "http.extraHeader", "Authorization: test-token")
        (self.repo / ".git" / "hooks" / "post-checkout").write_text("test-token")
        (linked / "topic.txt").write_text("topic commit\n")
        git(linked, "add", "topic.txt")
        git(linked, "commit", "-qm", "topic")
        (linked / "tracked.txt").write_text("staged version\n")
        git(linked, "add", "tracked.txt")
        (linked / "tracked.txt").write_text("on disk\n")
        (linked / "new.txt").write_text("new\n")
        (linked / "sub" / "run.sh").unlink()

        workspace = self.history_snapshot(2, source=linked)
        self.assertEqual(git(workspace, "log", "--format=%s"), b"topic\ncommon\n")
        self.assertEqual(git(workspace, "log", "--format=%s", "origin/main"), b"upstream\ncommon\n")
        self.assertEqual(git(workspace, "merge-base", "HEAD", "origin/main"), common)
        self.assertEqual(git(workspace, "rev-parse", "--is-shallow-repository"), b"true\n")
        self.assertEqual(git(workspace, "for-each-ref", "--format=%(refname)"), b"refs/remotes/origin/main\n")
        self.assertEqual(git(workspace, "remote", "-v"), b"")
        self.assertEqual(git(workspace, "diff", "--cached"), b"")
        self.assertEqual(git(workspace, "diff", "--name-only", "origin/main"),
                         b"sub/run.sh\ntopic.txt\ntracked.txt\n")
        self.assertEqual(git(workspace, "status", "--porcelain"), b" D sub/run.sh\n M tracked.txt\n?? new.txt\n")
        self.assertIn(b"+on disk", git(workspace, "diff", "HEAD"))
        for directory in ("hooks", "logs", "worktrees"):
            self.assertFalse((workspace / ".git" / directory).exists())
        self.assertNotIn("test-token", (workspace / ".git" / "config").read_text())

    def test_history_refuses_a_missing_upstream_and_a_depth_that_cannot_reach_the_merge_base(self):
        with self.assertRaisesRegex(cli.RunError, "needs a local origin/master or origin/main"):
            self.history_snapshot(1)
        git(self.repo, "update-ref", "refs/remotes/origin/master", "HEAD")
        git(self.repo, "commit", "--allow-empty", "-qm", "topic")
        with self.assertRaisesRegex(cli.RunError, "cannot reproduce the merge base.*origin/master.*git_history = 1"):
            self.history_snapshot(1)

    def test_history_refuses_a_shallow_merge_base_that_differs_from_the_source(self):
        old = git(self.repo, "rev-parse", "HEAD").strip().decode()
        tree = git(self.repo, "rev-parse", "HEAD^{tree}").strip().decode()
        common = git(self.repo, "commit-tree", tree, "-p", old, "-m", "actual base").strip().decode()
        between = git(self.repo, "commit-tree", tree, "-p", common, "-m", "intermediate").strip().decode()
        head = git(self.repo, "commit-tree", tree, "-p", between, "-p", old, "-m", "topic").strip().decode()
        upstream = git(self.repo, "commit-tree", tree, "-p", common, "-p", old, "-m", "upstream").strip().decode()
        git(self.repo, "update-ref", "HEAD", head)
        git(self.repo, "update-ref", "refs/remotes/origin/master", upstream)

        # Depth 2 preserves both direct edges to old, but drops topic's path to common.
        with self.assertRaisesRegex(cli.RunError, "cannot reproduce the merge base.*git_history = 2"):
            self.history_snapshot(2)
        workspace = self.history_snapshot(4)
        self.assertEqual(git(workspace, "merge-base", "HEAD", "origin/master").strip().decode(), common)

    def test_history_counts_towards_the_compressed_limit(self):
        self.write("old.bin", os.urandom(16 << 10))
        git(self.repo, "add", "old.bin")
        git(self.repo, "commit", "-qm", "old blob")
        git(self.repo, "update-ref", "refs/remotes/origin/master", "HEAD")
        git(self.repo, "rm", "old.bin")
        git(self.repo, "commit", "-qm", "removed blob")
        self.snapshot(limit=4 << 10)
        with self.assertRaisesRegex(cli.RunError, "larger than 4096 bytes compressed.*reduce git_history"):
            self.history_snapshot(2, limit=4 << 10)

    def test_a_snapshot_over_the_limit_is_refused_with_the_ten_largest_paths(self):
        runner = self.fake()
        for index in range(12):
            self.write(f"data/blob-{index:02}.bin", os.urandom(2000 + 100 * index))
        self.configure(runner.router.port, extra="VAPULA_RUN_MAX_SNAPSHOT=20k\n")
        done = self.run_cli("--requires", "python", "--", "true")
        self.assertEqual(done.returncode, 64, done.stderr)
        lines = done.stderr.decode().splitlines()
        self.assertIn("larger than 20480 bytes compressed", lines[0])
        self.assertTrue(lines[0].startswith("vapula run: "))
        self.assertEqual([line.split() for line in lines[1:]],
                         [[str(2000 + 100 * index), f"data/blob-{index:02}.bin"] for index in range(11, 1, -1)])
        self.assertEqual((done.stdout, runner.connections), (b"", 0))
        self.assertEqual(self.run_cli("--requires", "python", "--dry-run", "--", "true").returncode, 64)
        self.assertEqual(runner.router.requests, [])        # refused here, before Vapula is asked for anything


# --- the repository file ---------------------------------------------------------------

class RunFileTests(ClientCase):
    EXPECTED = {"image": "gitea.example/fleet/run-dotnet8:latest", "requires": ["dotnet8"], "cpus": 8,
                "timeout": 3600, "cache": {"nuget": "/home/worker/.nuget/packages"},
                "warm": {"paths": ["bin", "obj", "tests/Core.Tests/bin", "tests/Core.Tests/obj/"]},
                "snapshot": {"exclude": ["Assets/**/*.png", "*.import"]}, "outputs": {"paths": ["TestResults/**"]}}

    def test_the_file_of_the_spec_reads_the_same_with_and_without_tomllib(self):
        self.assertEqual(cli._Toml(SPEC_FILE).parse(), self.EXPECTED)
        self.assertEqual(cli.parse_toml(SPEC_FILE), self.EXPECTED)
        more = ('a = [\n  "x",  # why\n  \'y\\z\',\n]\nb = "q\\"\\t\\u00e9"\nc = -1_000\nd = 2.5\ne = true\n'
                '"f g" = false\r\n[ t ]\nk = []\n')
        expected = {"a": ["x", "y\\z"], "b": 'q"\t\u00e9', "c": -1000, "d": 2.5, "e": True, "f g": False,
                    "t": {"k": []}}
        self.assertEqual(cli._Toml(more).parse(), expected)
        try:
            import tomllib
        except ImportError:
            return
        self.assertEqual(tomllib.loads(more), expected)

    def test_toml_outside_the_supported_part_is_refused_by_line_without_tomllib(self):
        for text in ('a.b = 1\n', 'x = """\nlong\n"""\n', '[[t]]\n', 'd = 1979-05-27\n', 'p = { x = 1 }\n',
                     '[a.b]\n', 'a = 1\na = 2\n', 'a = "open\n', 'a = 1 2\n', 'a = [1 2]\n', 'a = "\\q"\n', '= 1\n'):
            with self.assertRaises(ValueError, msg=text) as caught:
                cli._Toml("ok = 1\n" + text).parse()
            self.assertRegex(str(caught.exception), r"^line [23]: ", text)

    def test_the_file_is_read_into_what_the_run_needs(self):
        self.write(".vapula/run.toml", SPEC_FILE + '\n')
        found = cli.load_run_file(str(self.repo))
        self.assertEqual(found, {"image": "gitea.example/fleet/run-dotnet8:latest", "requires": ["dotnet8"],
                                 "cpus": 8, "memory": "", "timeout": 3600, "network": "",
                                 "cache": {"nuget": "/home/worker/.nuget/packages"},
                                 "warm": ["bin", "obj", "tests/Core.Tests/bin", "tests/Core.Tests/obj"],
                                 "exclude": ["Assets/**/*.png", "*.import"], "git_history": 0,
                                 "outputs": ["TestResults/**"], "env": {}, "services": {}})
        os.remove(self.repo / ".vapula" / "run.toml")
        self.assertIsNone(cli.load_run_file(str(self.repo)))

    def test_a_file_that_cannot_be_used_is_refused_with_78(self):
        for text, reason in (('imge = "x"\n', "unknown key imge"), ('[outputs]\npath = ["x"]\n', "unknown key path"),
                             ('cpus = "many"\n', "cpus must be a number"), ('cpus = 0\n', "cpus must be a number"),
                             ('requires = "gpu"\n', "requires must be a list"), ('requires = ["a b"]\n', "host label"),
                             ('[outputs]\npaths = ["../x"]\n', "stay inside the tree"),
                             ('[outputs]\npaths = ["/etc"]\n', "stay inside the tree"),
                             ('[snapshot]\nexclude = ["a//b"]\n', "stay inside the tree"),
                             ('[snapshot]\ngit_history = true\n', "git_history must be an integer"),
                             ('[snapshot]\ngit_history = -1\n', "git_history must be an integer"),
                             ('[snapshot]\ngit_history = 1.5\n', "git_history must be an integer"),
                             ('[snapshot]\ngit_history = 2147483647\n', "git_history must be an integer"),
                             ('network = "host"\n', "network must be"), ('[cache]\nnuget = 3\n', "names to paths"),
                             ('[warm]\npaths = ["tests/*"]\n', "wildcards in its last segment"),
                             ('[warm]\npaths = ["../obj"]\n', "stay inside the tree"),
                             ('[warm]\npaths = ["/obj"]\n', "plain names"),
                             ('[warm]\npaths = ["my obj"]\n', "plain names"),
                             ('[warm]\npaths = ["a,b"]\n', "plain names"),
                             ('[warm]\npaths = ["sub/.git/x"]\n', "inside .git"),
                             ('[warm]\npaths = ["obj", "obj/"]\n', "listed twice"),
                             ('[warm]\npaths = ["obj", "obj/x"]\n', "inside another warm path"),
                             ('[warm]\npaths = [%s]\n' % ", ".join('"d%d"' % n for n in range(129)), "at most 128"),
                             ('[warm]\npath = ["obj"]\n', "unknown key path"),
                             ('image = \n', "run.toml: ")):
            self.write(".vapula/run.toml", text)
            with self.assertRaises(cli.RunError, msg=text) as caught:
                cli.load_run_file(str(self.repo))
            self.assertEqual(caught.exception.code, 78)
            self.assertIn(reason, str(caught.exception))

    def test_warm_wildcard_paths_are_expanded_against_snapshot_directories(self):
        self.write("tests/A/a.cs", "class A {}\n")
        self.write("tests/deep/B/b.cs", "class B {}\n")
        self.write("src/Core/c.cs", "class C {}\n")
        entries, _ = cli.snapshot_entries(str(self.repo))
        expanded = cli.expand_warm_paths(["tests/**/obj", "src/*/bin", "dist"], entries)
        self.assertEqual(expanded, [
            "dist",
            "src/Core/bin",
            "tests/A/obj",
            "tests/deep/B/obj",
            "tests/deep/obj",
        ])

    def test_declared_paths_mean_what_they_mean_to_the_runner(self):
        for pattern in ("TestResults/**", "tests/**/bin", "coverage.xml", "a/*/b?.txt", "out/", "**", "we[i]rd/+.x"):
            self.assertEqual(cli.path_pattern(pattern).pattern, runner_server.output_pattern(pattern).pattern, pattern)
        for pattern in ("/abs", "a/../b", "./a", "a//b", "", "a\nb", 5):
            with self.assertRaises(ValueError, msg=pattern):
                cli.path_pattern(pattern)
            with self.assertRaises(ValueError, msg=pattern):
                runner_server.output_pattern(pattern)


# --- the ticket and the configuration ------------------------------------------------------

class TicketAndConfigTests(ClientCase):
    def test_the_client_signs_nothing_and_holds_no_runner_setting(self):
        """A client machine has the job API token and Vapula's address; a runner's secret never."""
        source = CLI.read_text()
        for gone in ("sign_ticket", "hmac", "VAPULA_RUN_URL", "VAPULA_RUN_HOST", "VAPULA_RUN_LABELS",
                     "VAPULA_RUN_CLIENT"):
            self.assertNotIn(gone, source)
        self.assertFalse(hasattr(cli, "sign_ticket") or hasattr(cli, "run_settings"))

    def test_every_request_carries_the_ticket_and_the_run_id_vapula_gave(self):
        runner = self.fake()
        runner.script[("POST", "")] = stream(exited(0))
        self.assertEqual(self.run_cli("--requires", "python", "--", "true").returncode, 0)
        request, = runner.requests
        asked, = runner.router.requests
        self.assertEqual((asked["name"], asked["token"]), ("create", f"Bearer {TOKEN}"))
        self.assertEqual(request["ticket"], runner.router.tickets[0])
        found = runner_ticket.verify(SECRET, request["ticket"], request["run_id"])
        self.assertEqual(found.client, "tester")
        # Signed for exactly the bytes that were sent, and those are the canonical encoding.
        runner_ticket.check_request(found, request["sent"])
        self.assertEqual(request["sent"], runner_ticket.canonical_request(request["run"]))

    def test_the_request_sent_is_the_canonical_one_whatever_the_options(self):
        runner = self.fake()
        runner.script[("POST", "")] = stream(exited(0))
        (self.repo / ".vapula").mkdir(exist_ok=True)
        (self.repo / ".vapula" / "run.toml").write_text(
            'image = "run-python:local"\nrequires = ["python"]\ncpus = 2\ntimeout = 90.5\nnetwork = "none"\n'
            '[cache]\nnuget = "/home/worker/.nuget/packages"\na = "/home/worker/a"\n[outputs]\npaths = ["Résultats/**"]\n')
        for arguments in (("--", "sh", "-c", "echo 'é 中 \U0001f600' \"q\""), ("--cpus", "3", "--timeout", "7", "--", "true"),
                          ("--cpus", "1.5", "--", "true")):
            done = self.run_cli(*arguments)
            self.assertEqual(done.returncode, 0, done.stderr)
            request, asked = runner.requests[-1], runner.router.requests[-1]
            self.assertEqual(request["sent"], runner_ticket.canonical_request(request["run"]))
            # What Vapula was sent to approve and sign is, byte for byte, what the runner is then sent.
            self.assertTrue(asked["raw"].startswith(b'{"request":' + request["sent"] + b","), asked["raw"])
            self.assertEqual(runner_ticket.canonical_request(asked["body"]["request"]), request["sent"])
            runner_ticket.check_request(runner_ticket.verify(SECRET, request["ticket"], request["run_id"]),
                                        request["sent"])
        self.assertIn(b'"cpus":3,', runner.requests[-2]["sent"])        # --cpus 3 is the number 3, not 3.0
        self.assertIn(b'"cpus":1.5,', runner.requests[-1]["sent"])
        self.assertIn('"outputs":["Résultats/**"]'.encode(), runner.requests[0]["sent"])

    def test_cpus_is_always_in_the_request(self):
        """Vapula refuses a request without it: the option, else the repository file, else 4."""
        runner = self.fake()
        runner.script[("POST", "")] = stream(exited(0))
        self.assertEqual(self.run_cli("--requires", "python", "--", "true").returncode, 0)
        self.write(".vapula/run.toml", 'requires = ["python"]\n')
        self.assertEqual(self.run_cli("--", "true").returncode, 0)
        self.write(".vapula/run.toml", 'requires = ["python"]\ncpus = 2\n')
        self.assertEqual(self.run_cli("--", "true").returncode, 0)
        self.assertEqual(self.run_cli("--cpus", "0.5", "--", "true").returncode, 0)
        self.assertEqual([request["run"]["cpus"] for request in runner.requests], [4, 4, 2, 0.5])
        self.assertEqual([asked["body"]["request"]["cpus"] for asked in runner.router.of("create")], [4, 4, 2, 0.5])

    def test_a_command_word_that_is_not_text_is_refused_before_anything_is_sent(self):
        runner = self.fake()
        done = self.run_cli("--requires", "python", "--", "printf", b"\xff\xfe")
        self.assertEqual(done.returncode, 64, done.stderr)
        self.assertIn(b"the run request cannot be sent: a run request must be valid Unicode", done.stderr)
        self.assertEqual((runner.connections, runner.router.requests), (0, []))

    def test_the_canonical_request_is_the_runners_byte_for_byte(self):
        """bin/vapula repeats the runner's encoding; one difference and the runner would refuse every run."""
        full = {"command": ["dotnet", "test", "--filter", "Name~é中\U0001f600"], "image": "gitea.example/fleet/run-dotnet8:latest",
                "workdir": "src/Tests", "cpus": 8, "memory": "4g", "timeout": 1800, "network": "none",
                "caches": {"nuget": "/home/worker/.nuget/packages", "a.b": "/home/worker/a", "Z": "/z", "é": "/é"},
                "outputs": ["TestResults/**", "coverage.xml"], "detach": True}
        requests = [
            {"command": ["true"]}, full, dict(reversed(list(full.items()))),
            {**full, "caches": dict(reversed(list(full["caches"].items())))},
            # Floats and whole numbers.
            *({"command": ["true"], "cpus": cpus, "timeout": timeout} for cpus, timeout in (
                (4, 60), (4.0, 60.0), (0.5, 0.1), (2.5, 1e-7), (1e15, 2.0 ** 53 - 1), (2.0 ** 53, 1e22),
                (1.5e300, 5e-324), (-0.0, -3.0), (10 ** 30, -7), (1 / 3, 2 / 3), (True, False))),
            # A key left out, and the same key holding what the runner would default to: two requests.
            {"command": ["true"], "detach": False}, {"command": ["true"], "network": "default"},
            {"command": ["true"], "outputs": []}, {"command": ["true"], "caches": {}},
            {"command": ["true"], "workdir": ""}, {"command": ["true"], "image": ""}, {"command": ["true"], "x": None},
            # Text: what JSON must escape, what it need not, and every plane of Unicode.
            {"command": ["a\"b\\c/d", "\n\r\t\b\f\x00\x1f\x7f\x80\x9f", "<>&'\u2028\u2029\ufeff\uffff", "\U00010000\U0010ffff",
                         "e\u0301", "\u00e9", " lead and trail ", ""]},
            {"\u00e9": 1, "e": 2, "E": 3, "\U0001f600": 4, "\uffff": 5, "": 6, " ": 7, "\x00": 8, "a\"b": 9},
            # Nesting, as deep as it goes, and lists in objects in lists.
            {"a": {"b": {"c": [1, [2.0, [3.5, {"d": [], "c": {}}]]]}}, "command": ("a", ("b",))},
            {},
        ]
        seen = set()
        for request in requests:
            mine = cli.canonical_request(request)
            self.assertEqual(mine, runner_ticket.canonical_request(request), request)
            self.assertEqual(json.loads(mine), json.loads(json.dumps(request)))
            seen.add(mine)
        # Key order is not part of a request; everything else above is.
        self.assertEqual(len(seen), len(requests) - 3)
        self.assertEqual(cli.canonical_request({"b": [1.0, "é"], "a": None}), '{"a":null,"b":[1,"é"]}'.encode())
        deep = {}
        for _ in range(16):
            deep = {"a": deep}
        for bad in (None, [], "text", {"x": float("nan")}, {"x": float("inf")}, {1: "a"}, {"x": b"b"}, {"x": {1, 2}},
                    {"x": "\ud800"}, {"\udfff": 1}, deep):
            for encode in (cli.canonical_request, runner_ticket.canonical_request):
                with self.assertRaises(ValueError):
                    encode(bad)

    def test_a_runner_secret_left_in_the_configuration_is_named_never_shown_and_not_used(self):
        runner = self.fake()
        runner.script[("POST", "")] = stream(exited(0))
        self.configure(runner.router.port, extra=f"VAPULA_RUN_URL=http://127.0.0.1:1\nVAPULA_RUN_SECRET = {SECRET}\n")
        done = self.run_cli("--requires", "python", "--", "true")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stderr, b"vapula run: VAPULA_RUN_SECRET is set and no longer used: remove it, "
                                      b"a client holds no runner's secret\n")
        self.assertEqual(len(runner.router.of("create")), 1)        # it went through Vapula all the same

    def test_a_missing_or_unusable_setting_is_78_and_never_quotes_the_token(self):
        runner = self.fake()
        self.configure(runner.router.port, token="")
        done = self.run_cli("--requires", "python", "--", "true")
        self.assertEqual(done.returncode, 78)
        self.assertRegex(done.stderr.decode(), r"^vapula run: no job API token: set VAPULA_TOKEN or write it to \S+\n$")
        for address in ("https://user:pw@box/x", "ftp://box", "box:8800", "http://box:8800/?x=1"):
            done = self.run_cli("--requires", "python", "--", "true", env=self.environment(VAPULA_URL=address))
            self.assertEqual((done.returncode, done.stderr),
                             (78, b"vapula run: VAPULA_URL must be Vapula's address as http://HOST:PORT\n"))
        done = self.run_cli("--requires", "python", "--", "true", env=self.environment(VAPULA_TOKEN="two words"))
        self.assertEqual(done.returncode, 78)
        self.assertNotIn(b"two words", done.stderr)
        self.assertEqual((runner.connections, runner.router.requests), (0, []))
        # A token Vapula does not know is configuration too; the token is not in the line.
        self.configure(runner.router.port)
        runner.router.script["create"] = answer_json(401, {"error": f"unknown token {TOKEN}"})
        done = subprocess.run([sys.executable, str(CLI), "run", "--requires", "python", "--", "true"],
                              cwd=str(self.repo), env=self.environment(), capture_output=True, timeout=60)
        self.assertEqual((done.returncode, done.stderr),
                         (78, b"vapula run: Vapula does not accept this job API token (HTTP 401)\n"))

    def test_the_token_and_the_ticket_are_never_on_a_command_line(self):
        runner = self.fake()
        runner.script[("POST", "")] = stream(exited(0))
        wrappers = self.tmp / "wrappers"
        wrappers.mkdir()
        log = self.tmp / "git-arguments"
        (wrappers / "git").write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" >> '{log}'\nexec '{shutil.which('git')}' \"$@\"\n")
        (wrappers / "git").chmod(0o755)
        env = self.environment()
        env["PATH"] = f"{wrappers}{os.pathsep}{env['PATH']}"
        self.assertEqual(self.run_cli("--requires", "python", "--", "true", env=env).returncode, 0)
        logged = log.read_text()
        self.assertIn("ls-files", logged)
        self.assertNotIn(TOKEN, logged)
        self.assertNotIn(runner.requests[0]["ticket"], logged)
        # The token is taken from the environment or the file; no option carries it.
        done = subprocess.run([sys.executable, str(CLI), "run", "--token", "x", "--requires", "python", "--", "true"],
                              cwd=str(self.repo), env=self.environment(), capture_output=True, timeout=60)
        self.assertEqual(done.returncode, 64)

    def test_vapula_is_asked_with_the_labels_the_wait_the_pin_and_a_note_of_the_repository(self):
        runner = self.fake()
        runner.script[("POST", "")] = stream(exited(0))
        self.assertEqual(self.run_cli("--requires", "python,linux", "--", "true").returncode, 0)
        asked = runner.router.requests[-1]["body"]
        self.assertEqual({key: asked[key] for key in asked if key != "request"},
                         {"requires": ["linux", "python"], "wait": 120, "repo": "tree"})
        git(self.repo, "remote", "add", "origin", "https://user:secret-pw@gitea.example/example-owner/lab.git")
        done = self.run_cli("--requires", "python", "--host", "mlbox", "--wait", "7.5", "--", "true")
        self.assertEqual(done.returncode, 0, done.stderr)
        asked = runner.router.requests[-1]["body"]
        self.assertEqual({key: asked[key] for key in asked if key != "request"},
                         {"requires": ["python"], "wait": 7.5, "host": "mlbox", "repo": "example-owner/lab"})
        self.assertNotIn(b"secret-pw", runner.router.requests[-1]["raw"])
        for url, hint in (("git@gitea.example:example-owner/lab.git", "example-owner/lab"), ("/srv/git/lab", "git/lab"),
                          ("ssh://git@gitea.example:2222/o/r", "o/r")):
            git(self.repo, "remote", "set-url", "origin", url)
            self.assertEqual(cli.repo_hint(str(self.repo)), hint)
        # Vapula keeps one request waiting ten minutes at most: a longer --wait is asked for in spans of that.
        done = self.run_cli("--requires", "python", "--wait", "5000", "--", "true")
        self.assertEqual((done.returncode, runner.router.requests[-1]["body"]["wait"], done.stderr), (0, 600, b""))
        # Four hours is the longest a run waits; a longer --wait is held to that, and said.
        done = self.run_cli("--requires", "python", "--wait", "20000", "--", "true")
        self.assertEqual((done.returncode, runner.router.requests[-1]["body"]["wait"]), (0, 600))
        self.assertEqual(done.stderr, b"vapula run: --wait is held to 14400 seconds, the longest a run waits "
                                      b"for a host\n")

    def test_an_answer_from_vapula_that_names_no_usable_host_is_69_and_starts_nothing(self):
        runner = self.fake()
        good = {"run": {"id": "r-" + "0" * 32}, "host": "testbox", "data_url": f"http://127.0.0.1:{runner.port}",
                "ticket": "v2.ticket-text-that-must-not-be-shown", "ticket_expires": int(time.time()) + 300}
        for change in ({"run": {"id": "../../etc"}}, {"run": None}, {"data_url": "https://127.0.0.1:1"},
                       {"data_url": "http://user:pw@127.0.0.1:1"}, {"data_url": f"http://127.0.0.1:{runner.port}/x"},
                       {"data_url": "http://127.0.0.1"}, {"data_url": 7}, {"ticket": ""}, {"ticket": "two words"},
                       {"ticket": None}, {"ticket_expires": "soon"}, {"host": ""}):
            runner.router.script["create"] = answer_json(201, {**good, **change})
            done = self.run_cli("--requires", "python", "--", "true")
            self.assertEqual(done.returncode, 69, (change, done.stderr))
            self.assertRegex(done.stderr.decode(), r"^vapula run: Vapula at 127\.0\.0\.1 port \d+ gave the run no "
                                                   r"usable host, data port and ticket\n$")
            self.assertNotIn(b"must-not-be-shown", done.stderr + done.stdout)
        self.assertEqual(runner.connections, 0)


# --- running ---------------------------------------------------------------------------

class RunTests(ClientCase):
    def test_output_is_passed_through_as_bytes_in_order_and_the_exit_status_exactly(self):
        runner = self.fake()
        chunks = [b"one\n", b"\xff\x00 not text \xfe", b"", b"three\r\n", os.urandom(70000)]
        for status in (0, 1, 3, 69, 70, 75, 124, 255):
            parts = []
            for chunk in chunks:
                parts += [frame(b"O", chunk), frame(b"K")]
            runner.script[("POST", "")] = stream(*parts, exited(status))
            done = self.run_cli("--requires", "python", "--", "prog", "--flag", "-x", "a b")
            # Reserved codes that the command itself returned pass through, and nothing is said about them.
            self.assertEqual((done.returncode, done.stdout, done.stderr), (status, b"".join(chunks), b""), status)
        self.assertEqual(runner.requests[0]["run"], {"command": ["prog", "--flag", "-x", "a b"], "cpus": 4})
        self.assertEqual(runner.router.of("stop"), [])      # a run that ended is not stopped

    def test_verbose_prints_run_id_and_host_on_stderr_without_touching_stdout(self):
        runner = self.fake()
        runner.script[("POST", "")] = stream(frame(b"O", b"ok\n"), exited(0))
        done = self.run_cli("--requires", "python", "-v", "--", "true")
        self.assertEqual((done.returncode, done.stdout), (0, b"ok\n"), done.stderr)
        run_id = runner.requests[-1]["run_id"]
        self.assertEqual(done.stderr, f"vapula run: run {run_id} on testbox\n".encode())

        done = self.run_cli("--requires", "python", "--", "true",
                            env=self.environment(VAPULA_RUN_VERBOSE="1"))
        self.assertEqual((done.returncode, done.stdout), (0, b"ok\n"), done.stderr)
        run_id = runner.requests[-1]["run_id"]
        self.assertEqual(done.stderr, f"vapula run: run {run_id} on testbox\n".encode())

    def test_output_reaches_the_caller_while_the_run_goes_on(self):
        runner = self.fake()
        seen, waited = threading.Event(), []
        runner.script[("POST", "")] = stream(frame(b"O", b"first\n"), lambda handler: waited.append(seen.wait(30)),
                                             frame(b"O", b"second\n"), exited(4))
        process = self.start_cli("--requires", "python", "--", "prog")
        self.assertEqual(process.stdout.readline(), b"first\n")    # before the runner sends anything more
        seen.set()
        self.assertEqual((process.stdout.read(), process.wait(30), waited), (b"second\n", 4, [True]))

    def test_the_request_carries_the_directory_the_file_and_the_options(self):
        runner = self.fake()
        runner.script[("POST", "")] = stream(exited(0))
        self.write(".vapula/run.toml", 'image = "run-python:local"\nrequires = ["python"]\ncpus = 8\ntimeout = 900\n'
                                       'network = "none"\n[cache]\npip = "/home/worker/.cache/pip"\n'
                                       '[warm]\npaths = ["obj"]\n[snapshot]\nexclude = ["*.tmp"]\n'
                                       '[outputs]\npaths = ["sub/out/**"]\n')
        self.write("sub/skip.tmp", "x\n")
        self.write("tracked.txt", "changed\n")
        self.assertEqual(self.run_cli("--", "sh", "run.sh", cwd=self.repo / "sub").returncode, 0)
        self.assertEqual(runner.requests[0]["run"], {
            "command": ["sh", "run.sh"], "image": "run-python:local", "workdir": "sub", "cpus": 8, "timeout": 900,
            "network": "none", "caches": {"pip": "/home/worker/.cache/pip"}, "outputs": ["sub/out/**"],
            "warm": {"paths": ["obj"], "repo": "tree", "tree": cli.tree_identity(str(self.repo))}})
        members, content = read_tar(runner.requests[0]["body"])
        self.assertEqual(sorted(members), [".gitignore", ".vapula/run.toml", "sub", "sub/run.sh", "tracked.txt"])
        self.assertEqual(content["tracked.txt"], b"changed\n")
        done = self.run_cli("--cpus", "2", "--timeout", "1.5", "--requires", "linux,python", "--host", "testbox",
                            "--clean", "--", "true")
        self.assertEqual(runner.router.of("create")[-1]["body"]["host"], "testbox")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual({key: runner.requests[1]["run"][key] for key in ("cpus", "timeout")},
                         {"cpus": 2, "timeout": 1.5})
        self.assertNotIn("workdir", runner.requests[1]["run"])
        # --clean rides in the request, so the ticket covers it; the tree is the same one.
        self.assertEqual(runner.requests[1]["run"]["warm"], {**runner.requests[0]["run"]["warm"], "clean": True})

    def test_a_profile_reads_its_own_file_and_keeps_its_own_warm_slot(self):
        runner = self.fake()
        runner.script[("POST", "")] = stream(exited(0))
        self.write(".vapula/run.toml", 'image = "run-dotnet8:local"\nrequires = ["dotnet8"]\n[warm]\npaths = ["obj"]\n')
        self.write(".vapula/run.smoke.toml", 'image = "run-godot47:local"\nrequires = ["godot47"]\ncpus = 6\n'
                                             '[warm]\npaths = [".godot"]\n[snapshot]\nexclude = ["*.tmp"]\n')
        self.write("skip.tmp", "x\n")
        done = self.run_cli("--profile", "smoke", "--", "tools/pool-smoke", "A")
        self.assertEqual(done.returncode, 0, done.stderr)
        sent = runner.requests[0]["run"]
        self.assertEqual({key: sent[key] for key in ("image", "cpus")}, {"image": "run-godot47:local", "cpus": 6})
        self.assertEqual(sent["warm"]["paths"], [".godot"])
        self.assertEqual(sent["warm"]["tree"], cli.tree_identity(str(self.repo), "smoke"))
        self.assertNotEqual(sent["warm"]["tree"], cli.tree_identity(str(self.repo)))
        self.assertEqual(runner.router.of("create")[-1]["body"]["requires"], ["godot47"])
        members, _ = read_tar(runner.requests[0]["body"])
        self.assertNotIn("skip.tmp", members)
        # Without --profile the default file still rules.
        self.assertEqual(self.run_cli("--", "true").returncode, 0)
        self.assertEqual(runner.requests[1]["run"]["image"], "run-dotnet8:local")
        self.assertEqual(runner.requests[1]["run"]["warm"]["tree"], cli.tree_identity(str(self.repo)))

    def test_a_profile_without_its_file_or_with_a_bad_name_is_refused_before_anything_is_sent(self):
        runner = self.fake()
        self.write(".vapula/run.toml", 'requires = ["python"]\n')
        done = self.run_cli("--profile", "smoke", "--", "true")
        self.assertEqual(done.returncode, 78, done.stderr)
        self.assertIn(".vapula/run.smoke.toml: no such file", done.stderr.decode())
        for name in ("Smoke", "../x", "a.b", "", "x" * 33):
            done = self.run_cli("--profile", name, "--", "true")
            self.assertEqual(done.returncode, 64, (name, done.stderr))
            self.assertIn("is not a profile name", done.stderr.decode())
        self.write(".vapula/run.smoke.toml", 'imge = "x"\n')
        done = self.run_cli("--profile", "smoke", "--", "true")
        self.assertEqual(done.returncode, 78, done.stderr)
        self.assertIn(".vapula/run.smoke.toml: unknown key imge", done.stderr.decode())
        self.assertEqual((runner.router.requests, runner.connections), ([], 0))

    def test_the_slot_of_a_tree_is_named_by_where_the_tree_is_and_says_nothing_of_it(self):
        identity = cli.tree_identity(str(self.repo))
        self.assertRegex(identity, r"^[0-9a-f]{32}$")
        self.assertEqual(identity, cli.tree_identity(str(self.repo) + "/"))
        other = self.tmp / "other"
        other.symlink_to(self.repo)
        self.assertEqual(identity, cli.tree_identity(str(other)))       # the same directory by another name
        self.assertNotEqual(identity, cli.tree_identity(str(self.tmp)))
        with patch.object(cli.socket, "gethostname", return_value="another-machine"):
            self.assertNotEqual(identity, cli.tree_identity(str(self.repo)))
        # Without [warm] in the file nothing about slots is sent, with or without --clean.
        runner = self.fake()
        runner.script[("POST", "")] = stream(exited(0))
        self.assertEqual(self.run_cli("--requires", "python", "--clean", "--", "true").returncode, 0)
        self.assertNotIn("warm", runner.requests[0]["run"])

    def test_a_warm_path_that_holds_files_of_the_snapshot_is_refused_before_anything_is_sent(self):
        runner = self.fake()
        self.write(".vapula/run.toml", 'requires = ["python"]\n[warm]\npaths = ["sub", "obj"]\n')
        done = self.run_cli("--", "true")
        self.assertEqual(done.returncode, 78, done.stderr)
        self.assertIn("warm path 'sub' holds 'sub/run.sh'", done.stderr.decode())
        self.write(".vapula/run.toml", 'requires = ["python"]\n[warm]\npaths = ["build"]\n')
        (self.repo / "build" / "deep").mkdir(parents=True)        # ignored, so not in the snapshot
        done = self.run_cli("--", "true", cwd=self.repo / "build" / "deep")
        self.assertEqual(done.returncode, 64, done.stderr)
        self.assertIn("inside the warm path 'build'", done.stderr.decode())
        self.assertEqual((runner.router.requests, runner.connections), ([], 0))

    def test_what_became_of_the_kept_directories_is_said_only_when_it_matters(self):
        runner = self.fake()
        self.write(".vapula/run.toml", 'requires = ["python"]\n[warm]\npaths = ["obj"]\n')

        def notes(**warm):
            runner.script[("POST", "")] = stream(exited(0, warm=warm))
            done = self.run_cli("--", "true")
            self.assertEqual(done.returncode, 0, done.stderr)
            return done.stderr.decode()

        self.assertEqual(notes(state="warm", kept=True, bytes=10, reason=""), "")
        self.assertEqual(notes(state="new", kept=True, bytes=10, reason=""), "")
        self.assertIn("the run was cold, without this tree's kept build directories: another run holds this tree's slot",
                      notes(state="cold", kept=False, bytes=None, reason="another run holds this tree's slot"))
        self.assertIn("were replaced before the run: the run image changed",
                      notes(state="new", kept=True, bytes=10, reason="the run image changed"))
        said = notes(state="warm", kept=False, bytes=9, reason="the slot holds 9 bytes, more\x1b[2J than")
        self.assertIn("what this run built was not kept for the next one: the slot holds 9 bytes", said)
        self.assertNotIn("\x1b", said)

    def test_calls_that_cannot_be_made_are_64_and_send_nothing(self):
        runner = self.fake()
        outside = self.tmp / "not-a-tree"
        outside.mkdir()
        for arguments, cwd, reason in (
                (("--", "true"), None, b"has no .vapula/run.toml, so --requires is needed"),
                (("--requires", "python"), None, b"a command is needed after --"),
                (("--requires", "python", "true"), None, b"unrecognized arguments: true"),
                (("--requires", "python", "--bogus", "--", "true"), None, b"unrecognized arguments: --bogus"),
                (("--requires", "python", "--cpus", "0", "--", "true"), None, b"--cpus"),
                (("--requires", "a b", "--", "true"), None, b"not a host label"),
                (("--requires", "python", "--", "true"), outside, b"not inside a git working tree")):
            done = self.run_cli(*arguments, cwd=cwd)
            self.assertEqual(done.returncode, 64, done.stderr)
            self.assertIn(reason, done.stderr)
            self.assertTrue(done.stderr.startswith(b"vapula run: ") and done.stderr.count(b"\n") == 1, done.stderr)
        self.assertEqual((runner.connections, runner.router.requests), (0, []))

    @staticmethod
    def closed_port():
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
        closed.close()
        return port

    def test_69_when_the_runner_cannot_be_reached(self):
        router = self.route_to(self.closed_port())
        done = self.run_cli("--requires", "python", "--", "true")
        self.assertEqual((done.returncode, done.stdout), (69, b""))
        self.assertRegex(done.stderr.decode(), r"^vapula run: cannot reach runner testbox at 127\.0\.0\.1 port \d+: .+\n$")
        # The run Vapula created is given back, so its cores are not held until the ticket runs out.
        created, stopped = router.requests
        self.assertEqual((created["name"], stopped["name"], stopped["token"]), ("create", "stop", f"Bearer {TOKEN}"))
        self.assertEqual(stopped["run_id"], router.tickets and runner_ticket.verify(
            SECRET, router.tickets[0], stopped["run_id"]).run_id)

    def test_a_runner_that_does_not_answer_is_said_to_be_behind_a_firewall_and_a_refusal_is_not(self):
        runner = cli._Runner("mlbox", "192.0.2.1", 8787, "ticket", 0, "r-1")
        for error, hinted in ((socket.timeout("timed out"), True), (ConnectionRefusedError(111, "Connection refused"), False)):
            with patch.object(cli.http.client.HTTPConnection, "connect", side_effect=error):
                with self.assertRaises(cli.RunError) as raised:
                    runner.start(b"{}", None, 0)
            self.assertEqual(raised.exception.code, cli.EX_UNREACHABLE)
            self.assertTrue(str(raised.exception).startswith("cannot reach runner mlbox at 192.0.2.1 port 8787: "))
            self.assertEqual("a firewall on that host may be dropping the data port" in str(raised.exception), hinted)
            self.assertNotIn("\n", str(raised.exception))

    def test_69_when_vapula_cannot_be_reached_or_has_no_compute(self):
        runner = self.fake()
        self.configure(self.closed_port())
        done = self.run_cli("--requires", "python", "--", "true")
        self.assertEqual((done.returncode, done.stdout), (69, b""))
        self.assertRegex(done.stderr.decode(), r"^vapula run: cannot reach Vapula at 127\.0\.0\.1 port \d+: .+\n$")
        self.configure(runner.router.port)
        for answer, reason in (
                (answer_json(404, {"error": "not found"}), b"has no compute routes (HTTP 404): compute offload is off"),
                (answer_json(500, {"error": "internal error"}), b"answered HTTP 500: internal error"),
                (answer_json(302, {}, [("Location", f"http://127.0.0.1:{runner.port}/v1/runs/x")]), b"answered HTTP 302"),
                (lambda handler, request: handler.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\nnope"),
                 b"answered HTTP 200"),
                (lambda handler, request: handler.connection.close(), b"cannot reach Vapula at")):
            runner.router.script["create"] = answer
            done = self.run_cli("--requires", "python", "--", "true")
            self.assertEqual(done.returncode, 69, done.stderr)
            self.assertIn(reason, done.stderr)
            self.assertTrue(done.stderr.startswith(b"vapula run: ") and done.stderr.count(b"\n") == 1, done.stderr)
        self.assertEqual(runner.connections, 0)         # a redirect is not followed, with or without the token

    def test_64_when_vapula_refuses_the_request(self):
        runner = self.fake()
        for status, error in ((400, "request.cpus must be a number from 0.01 to 4096"),
                              (403, "request.image is not on the controller's image allowlist (compute.images)"),
                              (403, "compute runs need may_run_compute")):
            runner.router.script["create"] = answer_json(status, {"error": error})
            done = self.run_cli("--requires", "python", "--", "true")
            self.assertEqual((done.returncode, done.stderr),
                             (64, f"vapula run: Vapula refused the run (HTTP {status}: {error})\n".encode()))
        self.assertEqual(runner.connections, 0)

    def test_70_when_the_runner_fails_refuses_or_goes_away(self):
        runner = self.fake()
        failed = frame(b"E", {"state": "failed", "code": 70, "exit_status": None, "error": "cannot create container"})
        for answer, reason in (
                (stream(frame(b"O", b"partial\n"), failed), b"runner testbox failed: cannot create container"),
                (stream(frame(b"O", b"partial\n")), b"closed the stream before the run's exit status"),
                (stream(frame(b"O", b"partial\n"), b"O\x00\x00"), b"closed the stream before the run's exit status"),
                (stream(b"Z\x00\x00\x00\x00"), b"not an output stream"),
                (stream(frame(b"X", b"not json")), b"final frame that cannot be read"),
                (stream(exited(None)), b"no usable exit status"),
                (stream(exited(700)), b"no usable exit status"),
                (answer_json(400, {"error": "workdir is not in the snapshot"}), b"HTTP 400: workdir is not in the"),
                (answer_json(401, {"error": "ticket refused: bad signature"}), b"HTTP 401: ticket refused"),
                (answer_json(403, {"error": "that image is not on this runner's allowlist"}), b"HTTP 403"),
                (answer_json(409, {"error": "used"}), b"HTTP 409"),
                (lambda handler, request: handler.connection.close(), b"without an answer")):
            runner.script[("POST", "")] = answer
            done = self.run_cli("--requires", "python", "--", "true")
            self.assertEqual(done.returncode, 70, done.stderr)
            self.assertIn(reason, done.stderr)
            self.assertTrue(done.stderr.startswith(b"vapula run: ") and done.stderr.count(b"\n") == 1, done.stderr)
            asked = [request["name"] for request in runner.router.requests[-3:]]
            if b"no usable exit status" in reason:
                self.assertEqual(asked[-1], "create")       # the run ended there: nothing to stop
                continue
            # Vapula is told that this client has given the run up (after being asked what it
            # knows, when the runner went silent).
            self.assertEqual(asked[-1], "stop")
            if b"closed the stream" in reason:
                self.assertEqual(asked, ["create", "view", "stop"])
            self.assertEqual(runner.router.of("stop")[-1]["run_id"], runner.requests[-1]["run_id"])

    def test_70_names_the_lost_runner_when_vapula_has_seen_it_go(self):
        runner = self.fake()
        runner.script[("POST", "")] = stream(frame(b"O", b"partial\n"))
        for reason in ("runner lost", "runner does not have the run"):
            runner.router.script["view"] = answer_json(200, {"state": "failed", "failure_reason": reason})
            done = self.run_cli("--requires", "python", "--", "true")
            run_id = runner.requests[-1]["run_id"]
            self.assertEqual((done.returncode, done.stdout, done.stderr),
                             (70, b"partial\n", f"vapula run: run {run_id} on testbox failed: {reason}\n".encode()))
        # Any other state or reason leaves the client's own account of it; Vapula being away does too.
        for answer in (answer_json(200, {"state": "failed", "failure_reason": "image pull failed"}),
                       answer_json(200, {"state": "running", "failure_reason": "runner lost"}),
                       answer_json(500, {}), lambda handler, request: handler.connection.close()):
            runner.router.script["view"] = answer
            done = self.run_cli("--requires", "python", "--", "true")
            self.assertEqual(done.returncode, 70)
            self.assertIn(b"closed the stream before the run's exit status; the run's result is unknown", done.stderr)

    def test_75_when_vapula_has_no_host_free_within_wait(self):
        runner = self.fake()
        runner.router.script["create"] = no_host()
        for arguments in (("--wait", "1"), ("--wait", "1", "--host", "otherbox"), ("--wait", "1", "--requires", "gpu")):
            done = self.run_cli("--requires", "python", *arguments, "--", "true")
            self.assertEqual((done.returncode, done.stderr), (75, b"vapula run: no host free within 1 seconds\n"))
        self.assertEqual(runner.router.requests[-2]["body"]["host"], "otherbox")
        self.assertEqual(runner.router.requests[-1]["body"]["requires"], ["gpu"])
        for status, error, reason in (
                (429, "this client is at its concurrent run limit (max_compute_runs 2)",
                 b"Vapula takes no run from this client for now (HTTP 429: this client is at its concurrent"),
                (409, "the run was stopped while it was queued", b"the run was stopped while it waited for a host")):
            runner.router.script["create"] = answer_json(status, {"error": error})
            done = self.run_cli("--requires", "python", "--", "true")
            self.assertEqual(done.returncode, 75, done.stderr)
            self.assertIn(reason, done.stderr)
            self.assertTrue(done.stderr.startswith(b"vapula run: ") and done.stderr.count(b"\n") == 1, done.stderr)
        # No host could ever take it: Vapula says so at once, and why. Still 75: the pool cannot take it.
        runner.router.script["create"] = answer_json(503, {
            "error": "no enabled pool host has the labels gpu", "reason": "no host can take the run",
            "run": {"id": "r-" + "0" * 32, "state": "failed"}})
        began = time.monotonic()
        done = self.run_cli("--requires", "gpu", "--wait", "600", "--", "true")
        self.assertEqual((done.returncode, done.stderr),
                         (75, b"vapula run: no pool host can take this run: no enabled pool host has the labels gpu\n"))
        self.assertLess(time.monotonic() - began, 30)
        self.assertEqual((runner.connections, runner.router.of("stop")), (0, []))     # no run was made: none to stop

    def test_75_when_the_host_vapula_chose_is_full_until_the_wait_is_over(self):
        """Vapula sends a run only to a host with a run slot left, by its own count; a runner that
        holds a run Vapula gave up as lost (or is older and said no limit) may answer 503 all the same."""
        runner = self.fake()
        runner.script[("POST", "")] = answer_json(503, {"error": "this runner is at its limit of 2 runs"},
                                                  [("Retry-After", "0.3")])
        began = time.monotonic()
        done = self.run_cli("--requires", "python", "--wait", "1", "--", "true")
        self.assertEqual(done.returncode, 75, done.stderr)
        self.assertEqual(done.stderr, b"vapula run: no host free within 1 seconds: runner testbox answered "
                                      b"HTTP 503: this runner is at its limit of 2 runs\n")
        self.assertTrue(1 <= time.monotonic() - began < 8)
        self.assertGreaterEqual(len(runner.requests), 3)                     # it kept asking
        self.assertEqual(len({request["run_id"] for request in runner.requests}), 1)
        self.assertEqual([request["name"] for request in runner.router.requests], ["create", "stop"])
        # A host that becomes free in time takes the run.
        calls = []

        def busy_once(handler, request):
            calls.append(1)
            (answer_json(503, {"error": "busy"}, [("Retry-After", "0.2")]) if len(calls) == 1
             else stream(frame(b"O", b"ran\n"), exited(0)))(handler, request)

        runner.script[("POST", "")] = busy_once
        done = self.run_cli("--requires", "python", "--wait", "20", "--", "true")
        self.assertEqual((done.returncode, done.stdout), (0, b"ran\n"))

    def test_a_request_that_waits_for_a_host_says_so_once_with_the_queue_length(self):
        """The run's own place in the queue cannot be read while the request waits; the length can."""
        runner = self.fake()
        asked, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def pool(handler, request):
            answer_json(200, {"queue": 3, "hosts": []})(handler, request)
            asked.set()

        runner.router.script["pool"] = pool
        runner.router.script["create"] = no_host(wait_for=release)
        errors = io.StringIO()
        with patch.dict(os.environ, {"VAPULA_CLIENT_CONFIG": str(self.config), "VAPULA_TOKEN": TOKEN}), \
                patch.object(cli, "QUEUE_NOTE_SECONDS", 0.05), patch.object(sys, "stderr", errors):
            found = []

            def ask():
                try:
                    cli._Router().create(b'{"command":["true"],"cpus":4}', ["python"], 30, "", "")
                except cli.RunError as error:
                    found.append(error)

            waiting = threading.Thread(target=ask)
            waiting.start()
            self.assertTrue(asked.wait(20))         # the line is written while the request still waits
            release.set()
            waiting.join(20)
        self.assertEqual(found[0].code, 75)
        self.assertEqual(errors.getvalue(), "vapula run: waiting for a free host, up to 30 seconds "
                                            "(3 runs queued, this one among them)\n")
        # An answer that comes at once says nothing, and neither does a request that does not wait.
        runner.router.script["create"] = no_host()
        done = self.run_cli("--requires", "python", "--wait", "0", "--", "true")
        self.assertEqual((done.returncode, done.stderr), (75, b"vapula run: no host free within 0 seconds\n"))

    def test_124_when_the_run_reaches_its_time_limit(self):
        runner = self.fake()
        runner.script[("POST", "")] = stream(frame(b"O", b"slow\n"), exited(124, "timeout"))
        done = self.run_cli("--requires", "python", "--timeout", "5", "--", "sleep", "60")
        self.assertEqual((done.returncode, done.stdout), (124, b"slow\n"))
        self.assertRegex(done.stderr.decode(), r"^vapula run: run r-[0-9a-f]{32} reached its time limit on testbox "
                                               r"and was stopped\n$")

    def test_a_host_that_says_it_is_busy_with_other_work_is_given_up_and_vapula_is_asked_again(self):
        """vap-oq6f.54: a runner whose host began other work after Vapula chose it refuses the run
        with the word "host busy". Waiting there could take hours, so the run is given back and
        Vapula, which the runner tells at once, is asked for a host again."""
        runner = self.fake()
        busy = answer_json(503, {"error": "this host is busy with other work and takes no new run now: "
                                          "another process holds the lock file /home/b/sundering-eval/lock",
                                 "reason": "host busy"}, [("Retry-After", "0.2")])
        calls = []

        def busy_once(handler, request):
            calls.append(1)
            (busy if len(calls) == 1 else stream(frame(b"O", b"ran\n"), exited(0)))(handler, request)

        runner.script[("POST", "")] = busy_once
        done = self.run_cli("--requires", "python", "--wait", "30", "--", "true")
        self.assertEqual((done.returncode, done.stdout), (0, b"ran\n"), done.stderr)
        self.assertEqual([request["name"] for request in runner.router.requests], ["create", "stop", "create"])
        first, second = (request["run_id"] for request in runner.of("POST"))
        self.assertNotEqual(first, second)                                  # a new run, with its own ticket
        self.assertEqual(runner.router.of("stop")[0]["run_id"], first)      # the one given up frees its cores
        self.assertEqual(runner.router.of("create")[0]["body"]["request"],
                         runner.router.of("create")[1]["body"]["request"])
        self.assertLessEqual(runner.router.of("create")[1]["body"]["wait"], 30)
        self.assertIn(b"vapula run: testbox is busy with other work and took no run", done.stderr)
        self.assertIn(b"/home/b/sundering-eval/lock", done.stderr)
        self.check_nothing_secret(done.stderr)

    def test_75_when_every_host_vapula_gives_says_it_is_busy_until_the_wait_is_over(self):
        runner = self.fake()
        runner.script[("POST", "")] = answer_json(503, {"error": "this host is busy with other work",
                                                        "reason": "host busy"}, [("Retry-After", "0.2")])
        began = time.monotonic()
        done = self.run_cli("--requires", "python", "--wait", "2", "--", "true")
        self.assertEqual(done.returncode, 75, done.stderr)
        self.assertRegex(done.stderr.splitlines()[-1].decode(),
                         r"^vapula run: no host free within 2 seconds: runner testbox is busy with other work")
        self.assertTrue(2 <= time.monotonic() - began < 20)
        names = [request["name"] for request in runner.router.requests]
        self.assertGreaterEqual(len(names), 4)
        self.assertEqual(names, ["create", "stop"] * (len(names) // 2))     # every run given up frees its cores
        self.assertEqual(len({request["run_id"] for request in runner.of("POST")}), len(names) // 2)
        # The answers come many to the minute; what is said of them does not.
        self.assertEqual(done.stderr.count(b"is busy with other work and took no run"), 1, done.stderr)
        # And never past the wait.
        runner.router.requests.clear()
        done = self.run_cli("--requires", "python", "--wait", "0", "--", "true")
        self.assertEqual(done.returncode, 75, done.stderr)
        self.assertEqual([request["name"] for request in runner.router.requests], ["create", "stop"])

    def test_a_long_wait_is_not_ended_by_how_many_hosts_said_they_are_busy(self):
        """vap-oq6f.63: the hosts are held by other work for an hour or two, and a run that may
        wait that long asks on, less often after the first few answers, until one takes it."""
        runner = self.fake()
        calls = []

        def busy_six_times(handler, request):
            calls.append(1)
            (answer_json(503, {"error": "busy", "reason": "host busy"}, [("Retry-After", "0.05")])
             if len(calls) <= 6 else stream(frame(b"O", b"ran\n"), exited(0)))(handler, request)

        runner.script[("POST", "")] = busy_six_times
        done = self.run_cli("--requires", "python", "--wait", "60", "--", "true", env=self.environment(**SPAN))
        self.assertEqual((done.returncode, done.stdout), (0, b"ran\n"), done.stderr)
        self.assertEqual([request["name"] for request in runner.router.requests], ["create", "stop"] * 6 + ["create"])

    def test_a_full_host_whose_ticket_runs_out_is_given_up_and_vapula_is_asked_again(self):
        """A ticket lasts minutes and the wait may last hours: the run on a host that stayed full
        is given back while there is time, not ended with 75."""
        runner = self.fake()
        runner.router.lifetime = 3      # the client counts a ticket as over two seconds early
        calls = []

        def full_then_free(handler, request):
            calls.append(request["run_id"])
            (answer_json(503, {"error": "this runner is at its limit of 2 runs"}, [("Retry-After", "0.2")])
             if len(set(calls)) == 1 else stream(frame(b"O", b"ran\n"), exited(0)))(handler, request)

        runner.script[("POST", "")] = full_then_free
        done = self.run_cli("--requires", "python", "--wait", "60", "--", "true")
        self.assertEqual((done.returncode, done.stdout), (0, b"ran\n"), done.stderr)
        self.assertEqual([request["name"] for request in runner.router.requests], ["create", "stop", "create"])
        self.assertEqual(runner.router.of("stop")[0]["run_id"], calls[0])
        self.assertIn(b"vapula run: testbox stayed full and took no run", done.stderr)

    def test_asking_again_waits_out_a_limit_the_run_given_up_still_counts_towards(self):
        """Vapula ends the run that was given up when the host next heartbeats; until then it is
        one of the client's runs, and a client allowed one run at a time is told 429."""
        runner = self.fake()
        calls, asks = [], []

        def busy_once(handler, request):
            calls.append(1)
            (answer_json(503, {"error": "busy", "reason": "host busy"}, [("Retry-After", "0.2")])
             if len(calls) == 1 else stream(frame(b"O", b"ran\n"), exited(0)))(handler, request)

        def create(handler, request):
            asks.append(1)
            if len(asks) == 2:
                return answer_json(429, {"error": "this client is at its concurrent run limit", "limit": "concurrent"},
                                   [("Retry-After", "60")])(handler, request)
            return runner.router.answer_create(handler, request)

        runner.script[("POST", "")] = busy_once
        runner.router.script["create"] = create
        done = self.run_cli("--requires", "python", "--wait", "30", "--", "true")
        self.assertEqual((done.returncode, done.stdout), (0, b"ran\n"), done.stderr)
        self.assertEqual([request["name"] for request in runner.router.requests],
                         ["create", "stop", "create", "create"])
        # A first request refused with concurrent 429 waits when --wait > 0 (vap-onpi),
        # succeeds once a slot frees, and fails immediately when --wait is 0.
        asks[:] = [1]
        done = self.run_cli("--requires", "python", "--wait", "30", "--", "true",
                            env=self.environment(VAPULA_RUN_WAIT_SPAN="0.1"))
        self.assertEqual((done.returncode, done.stdout), (0, b"ran\n"), done.stderr)
        asks[:] = [1]
        done = self.run_cli("--requires", "python", "--wait", "0", "--", "true")
        self.assertEqual(done.returncode, 75, done.stderr)

    def test_wait_gives_up_when_concurrent_429_lasts_past_deadline(self):
        runner = self.fake()
        runner.router.script["create"] = answer_json(
            429, {"error": "this client is at its concurrent run limit", "limit": "concurrent"},
            [("Retry-After", "60")],
        )
        done = self.run_cli("--requires", "python", "--wait", "0.25", "--", "true",
                            env=self.environment(VAPULA_RUN_WAIT_SPAN="0.1"))
        self.assertEqual(done.returncode, 75, done.stderr)
        self.assertIn(b"HTTP 429", done.stderr)
        self.assertGreaterEqual(len(runner.router.of("create")), 2)

    def test_wait_retries_transient_disconnect_from_vapula_restart(self):
        """vap-q4zo: a brief Vapula restart (RemoteDisconnected) during --wait retries instead of failing 69."""
        runner = self.fake()
        runner.script[("POST", "")] = stream(frame(b"O", b"ok\n"), exited(0))
        asks = []

        def drop_while_waiting(handler, request):
            asks.append(1)
            if len(asks) == 1:
                time.sleep(0.55)
                handler.close_connection = True
                return
            return runner.router.answer_create(handler, request)

        runner.router.script["create"] = drop_while_waiting
        done = self.run_cli("--requires", "python", "--wait", "30", "--", "true",
                            env=self.environment(VAPULA_RUN_WAIT_SPAN="2"))
        self.assertEqual((done.returncode, done.stdout), (0, b"ok\n"), done.stderr)
        self.assertIn(b"lost connection to Vapula while waiting; retrying", done.stderr)
        self.assertEqual(len(asks), 2)

        # With --wait 0, a disconnect still fails immediately with 69.
        asks.clear()
        done = self.run_cli("--requires", "python", "--wait", "0", "--", "true")
        self.assertEqual(done.returncode, 69, done.stderr)
        self.assertEqual(len(asks), 1)

    def test_memory_from_run_toml_and_cli_and_dry_run_filtering(self):
        runner = self.fake()
        runner.script[("POST", "")] = stream(frame(b"O", b"ok\n"), exited(0))
        self.write(".vapula/run.toml", 'requires = ["python"]\nmemory = "8G"\n')
        done = self.run_cli("--", "true")
        self.assertEqual((done.returncode, done.stdout), (0, b"ok\n"), done.stderr)
        self.assertEqual(runner.router.of("create")[-1]["body"]["request"]["memory"], "8g")

        # --memory overrides .vapula/run.toml.
        done = self.run_cli("--memory", "6g", "--", "true")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(runner.router.of("create")[-1]["body"]["request"]["memory"], "6g")

        # Invalid --memory -> 64; invalid run.toml memory -> 78.
        done = self.run_cli("--memory", "huge", "--", "true")
        self.assertEqual(done.returncode, 64, done.stderr)
        self.write(".vapula/run.toml", 'requires = ["python"]\nmemory = "huge"\n')
        done = self.run_cli("--", "true")
        self.assertEqual(done.returncode, 78, done.stderr)

        # --dry-run skips hosts whose max_run_memory_bytes is below requested memory.
        self.write(".vapula/run.toml", 'requires = ["python"]\nmemory = "8g"\n')
        small = {**runner.router.hosts[0], "name": "smallbox", "max_run_memory_bytes": 4 << 30}
        big = {**runner.router.hosts[0], "name": "bigbox", "max_run_memory_bytes": 8 << 30}
        runner.router.hosts[:] = [small, big]
        done = self.run_cli("--dry-run", "--", "true")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(b"host: bigbox ", done.stdout)
        self.assertNotIn(b"smallbox", done.stdout)

    def test_dry_run_passes_over_a_host_that_is_busy_elsewhere_or_above_its_pressure_threshold(self):
        runner = self.fake()
        box = runner.router.hosts[0]
        runner.router.pool_facts = {"high_pressure": 20.0}

        def first_line(*arguments):
            done = self.run_cli("--requires", "python", *arguments, "--dry-run", "--", "true")
            self.assertEqual(done.returncode, 0, done.stderr)
            return done.stdout.decode().splitlines()[0]

        free = " (12 of 16 cores free)"
        calm = {"busy": False, "busy_reason": "", "high_pressure": 20.0, "over_pressure": False}
        runner.router.hosts = [{**box, **calm, "name": "locked", "pressure": 0.0, "busy": True,
                                "busy_reason": "another process holds the lock file /x"},
                               {**box, **calm, "name": "open", "pressure": 9.0}]
        self.assertEqual(first_line(), "host: open" + free)
        self.assertEqual(first_line("--host", "locked"), "host: none free now (0 queued)")   # a pin obeys it
        runner.router.hosts = [{**box, **calm, "name": "loaded", "pressure": 25.0, "over_pressure": True},
                               {**box, **calm, "name": "full", "pressure": 1.0, "free_cores": 0}]
        self.assertEqual(first_line(), "host: none free now (0 queued)")    # not started on the loaded host
        self.assertEqual(first_line("--host", "loaded"), "host: loaded" + free)     # a pin does not obey the threshold
        # The threshold is Vapula's, per host: the client compares nothing itself.
        runner.router.hosts = [{**box, **calm, "name": "big", "pressure": 25.0, "high_pressure": 40.0},
                               {**box, **calm, "name": "small", "pressure": 6.0, "high_pressure": 5.0,
                                "over_pressure": True}]
        self.assertEqual(first_line(), "host: big" + free)
        # An older Vapula says neither: every host is ranked, as it ranks them.
        runner.router.hosts = [{**box, "name": "a", "pressure": 25.0}, {**box, "name": "b", "pressure": 30.0}]
        self.assertEqual(first_line(), "host: a" + free)
        self.assertEqual(runner.connections, 0)

    def test_dry_run_passes_over_a_host_whose_cores_other_work_is_using_and_says_why(self):
        """vap-oq6f.58: next to no CPU pressure on mlbox, and ten of its twelve cores in use."""
        runner = self.fake()
        box = {**runner.router.hosts[0], "busy": False, "busy_reason": "", "high_pressure": 20.0,
               "over_pressure": False, "running": 0}
        runner.router.pool_facts = {"high_pressure": 20.0, "idle_slack": 0.5}

        def lines(*arguments):
            done = self.run_cli("--requires", "python", *arguments, "--dry-run", "--", "true")
            self.assertEqual(done.returncode, 0, done.stderr)
            said = done.stdout.decode().splitlines()
            return said[:[line.startswith("image: ") for line in said].index(True)]

        mlbox = {**box, "name": "mlbox", "cores": 12, "free_cores": 12, "pressure": 0.45, "host_cores": 12,
                 "cores_in_use_elsewhere": 9.6, "idle_cores": 2.4}
        mediahost = {**box, "name": "mediahost", "pressure": 3.0, "host_cores": 16, "cores_in_use_elsewhere": 0.2,
                    "idle_cores": 11.8}
        why = "passed over: mlbox (9.6 of 12 cores are in use by other work, 2.4 idle)"
        runner.router.hosts = [mlbox, mediahost]
        self.assertEqual(lines("--cpus", "4"), ["host: mediahost (12 of 16 cores free, 11.8 of 16 idle)", why])
        self.assertEqual(lines("--cpus", "4", "--host", "mlbox"), ["host: none free now (0 queued)", why])    # a pin obeys it
        self.assertEqual(lines("--cpus", "2", "--host", "mlbox"), ["host: mlbox (12 of 12 cores free, 2.4 of 12 idle)"])
        # A host that fits and is only ranked lower was not passed over, and is not listed.
        self.assertEqual(lines("--cpus", "2"), ["host: mediahost (12 of 16 cores free, 11.8 of 16 idle)"])
        # Vapula leaves half a core of slack, and says how much: the client compares with that.
        runner.router.hosts = [{**mlbox, "cores_in_use_elsewhere": 8.5, "idle_cores": 3.5}]
        self.assertEqual(lines("--cpus", "4")[0], "host: mlbox (12 of 12 cores free, 3.5 of 12 idle)")
        runner.router.hosts = [{**mlbox, "cores_in_use_elsewhere": 8.6, "idle_cores": 3.4}]
        self.assertEqual(lines("--cpus", "4"), ["host: none free now (0 queued)",
                                                "passed over: mlbox (8.6 of 12 cores are in use by other work, 3.4 idle)"])
        # With pool runs on the host, those are part of why nothing is idle.
        runner.router.hosts = [{**mlbox, "free_cores": 8, "running": 1, "cores_in_use_elsewhere": 6.0, "idle_cores": 2.0}]
        self.assertEqual(lines("--cpus", "4")[1], "passed over: mlbox (6 of 12 cores are in use by other work and "
                                                  "4 by pool runs, 2 idle)")
        # A runner that does not say (an older one) has every core idle, and an older Vapula says nothing at all.
        runner.router.hosts = [{**mlbox, "host_cores": None, "cores_in_use_elsewhere": None, "idle_cores": None}]
        self.assertEqual(lines("--cpus", "4"), ["host: mlbox (12 of 12 cores free)"])
        runner.router.pool_facts = {}
        runner.router.hosts = [{key: value for key, value in mlbox.items()
                                if key not in ("host_cores", "cores_in_use_elsewhere", "idle_cores")}]
        self.assertEqual(lines("--cpus", "4"), ["host: mlbox (12 of 12 cores free)"])
        # The other reasons a host is given nothing now are said the same way.
        runner.router.pool_facts = {"high_pressure": 20.0, "idle_slack": 0.5}
        runner.router.hosts = [
            {**box, "name": "a-locked", "busy": True, "busy_reason": "another process holds the lock file /x"},
            {**box, "name": "b-loaded", "pressure": 25.0, "over_pressure": True},
            {**box, "name": "c-full", "free_cores": 2},
            {**box, "name": "d-off", "enabled": False, "disabled_reason": "benchmark week"},
            {**box, "name": "e-stale", "live": False},
            {**box, "name": "f-limit", "running": 2, "max_runs": 2},
            {**box, "name": "g-other", "labels": ["dotnet8"]}]         # could never take it: not listed
        self.assertEqual(lines("--cpus", "4"), [
            "host: none free now (0 queued)",
            "passed over: a-locked (busy with other work: another process holds the lock file /x)",
            "passed over: b-loaded (CPU pressure 25 is above 20)",
            "passed over: c-full (2 of 16 pool cores free)",
            "passed over: d-off (disabled: benchmark week)",
            "passed over: e-stale (no heartbeat lately)",
            "passed over: f-limit (it has 2 runs, as many as it takes)"])
        self.assertEqual(runner.connections, 0)

    def test_dry_run_prints_the_host_vapula_would_choose_the_image_and_size_and_runs_nothing(self):
        runner = self.fake()
        self.write("untracked.txt", "x" * 5000)
        done = self.run_cli("--requires", "python", "--dry-run", "--", "true", cwd=self.repo / "sub")
        self.assertEqual(done.returncode, 0, done.stderr)
        lines = done.stdout.decode().splitlines()
        self.assertEqual(lines[0], "host: testbox (12 of 16 cores free)")
        self.assertEqual(lines[1], "image: (the default image of the runner)")
        size = re.fullmatch(r"snapshot: (\d+) bytes compressed, 5 members, (\d+) bytes of files", lines[2])
        self.assertTrue(size and 100 < int(size.group(1)) < 2000 and int(size.group(2)) > 5000, lines)
        self.assertEqual(lines[3], "directory: sub")
        self.write(".vapula/run.toml", 'image = "run-python:local"\n')
        done = self.run_cli("--dry-run", "--", "true")
        self.assertIn(b"image: run-python:local\n", done.stdout)
        # Vapula's own rules, on what it says of the pool: labels, free cores, the pin, the runner's
        # limits (a runner that says none has none), then pressure.
        box = runner.router.hosts[0]
        runner.router.hosts += [{**box, "name": "idle", "pressure": 0.2, "free_cores": 6, "max_runs": 2,
                                 "max_run_cpus": 6, "max_run_memory_bytes": 1},
                                {**box, "name": "full", "pressure": 0.0, "running": 2, "max_runs": 2},
                                {**box, "name": "small", "pressure": 0.1, "max_runs": 4, "max_run_cpus": 0.5},
                                {**box, "name": "stale", "pressure": 0.0, "live": False},
                                {**box, "name": "off", "pressure": 0.0, "enabled": False},
                                {**box, "name": "gpubox", "labels": ["gpu", "python"], "pressure": None}]
        for arguments, host in ((("--requires", "python"), "host: idle (6 of 16 cores free)"),
                                (("--requires", "python", "--cpus", "8"), "host: testbox (12 of 16 cores free)"),
                                (("--requires", "python", "--cpus", "0.5"), "host: small (12 of 16 cores free)"),
                                (("--requires", "python", "--host", "full"), "host: none free now (0 queued)"),
                                (("--requires", "python", "--host", "small"), "host: none free now (0 queued)"),
                                (("--requires", "python", "--cpus", "6.5"), "host: testbox (12 of 16 cores free)"),
                                (("--requires", "python", "--host", "gpubox"), "host: gpubox (12 of 16 cores free)"),
                                (("--requires", "gpu"), "host: gpubox (12 of 16 cores free)"),
                                (("--requires", "python", "--cpus", "13"), "host: none free now (0 queued)"),
                                (("--requires", "dotnet8"), "host: none free now (0 queued)"),
                                (("--requires", "python", "--host", "stale"), "host: none free now (0 queued)")):
            done = self.run_cli(*arguments, "--dry-run", "--", "true")
            self.assertEqual((done.returncode, done.stdout.decode().splitlines()[0]), (0, host), arguments)
        # A label Vapula marks exclusive: such a run takes a host with no run on it, and a host
        # that holds one takes nothing. Without the label, the host is one like any other.
        runner.router.pool_facts = {"exclusive_labels": ["gpu"]}
        runner.router.hosts = [{**box, "name": "busy", "labels": ["gpu", "python"], "pressure": 0.0, "running": 1},
                               {**box, "name": "empty", "labels": ["gpu", "python"], "pressure": 9.0, "running": 0},
                               {**box, "name": "whole", "labels": ["gpu", "python"], "pressure": 0.0, "running": 1,
                                "exclusive": True}]
        for arguments, host in ((("--requires", "gpu"), "host: empty (12 of 16 cores free)"),
                                (("--requires", "python"), "host: busy (12 of 16 cores free)"),
                                (("--requires", "gpu", "--host", "busy"), "host: none free now (0 queued)"),
                                (("--requires", "python", "--host", "whole"), "host: none free now (0 queued)")):
            done = self.run_cli(*arguments, "--dry-run", "--", "true")
            self.assertEqual((done.returncode, done.stdout.decode().splitlines()[0]), (0, host), arguments)
        self.assertEqual(({request["name"] for request in runner.router.requests}, runner.connections), ({"pool"}, 0))
        runner.router.script["pool"] = answer_json(404, {"error": "not found"})
        self.assertEqual(self.run_cli("--requires", "python", "--dry-run", "--", "true").returncode, 69)

    def test_dry_run_for_a_tree_with_warm_paths_follows_the_slot_as_vapula_does(self):
        runner = self.fake()
        self.write(".vapula/run.toml", '[warm]\npaths = ["obj"]\n')
        box = {**runner.router.hosts[0], "warm_slots": True, "slot": False}
        runner.router.pool_facts = {"high_pressure": 20.0}

        def first_line(*arguments):
            done = self.run_cli("--requires", "python", *arguments, "--dry-run", "--", "true")
            self.assertEqual(done.returncode, 0, done.stderr)
            return done.stdout.decode().splitlines()[0]

        kept = ", holds this tree's kept build directories"
        runner.router.hosts = [{**box, "name": "calm", "pressure": 0.1}, {**box, "name": "warm", "pressure": 9.0,
                                                                         "slot": True}]
        self.assertEqual(first_line(), f"host: warm (12 of 16 cores free{kept})")
        # The pool was asked about this tree: the repository and the tree's name, as the request carries them.
        asked = urllib.parse.parse_qs(urllib.parse.urlsplit(runner.router.requests[-1]["path"]).query)
        self.assertEqual(set(asked), {"repo", "tree"})
        self.assertRegex(asked["tree"][0], r"^[A-Za-z0-9._-]{1,64}$")
        self.assertEqual(first_line("--host", "calm"), "host: calm (12 of 16 cores free)")
        runner.router.hosts[1]["pressure"] = 20.5                   # high: the slot does not count
        self.assertEqual(first_line(), "host: calm (12 of 16 cores free)")
        runner.router.hosts[1].update(pressure=None)                # none reported: not known to be busy
        self.assertEqual(first_line(), f"host: warm (12 of 16 cores free{kept})")
        runner.router.hosts[1].update(pressure=9.0, free_cores=1)   # full: the run does not wait for it
        self.assertEqual(first_line(), "host: calm (12 of 16 cores free)")
        # A runner from before warm slots is passed over while another could take the run, even a full one.
        runner.router.hosts = [{**box, "name": "older", "pressure": 0.0, "warm_slots": False},
                               {**box, "name": "newer", "pressure": 9.0}]
        self.assertEqual(first_line(), "host: newer (12 of 16 cores free)")
        runner.router.hosts[1]["free_cores"] = 1
        self.assertEqual(first_line(), "host: none free now (0 queued)")
        runner.router.hosts[1]["live"] = False
        self.assertEqual(first_line(), "host: older (12 of 16 cores free)")
        # An older Vapula says nothing of slots: the choice is the one it always was.
        runner.router.pool_facts = {}
        runner.router.hosts = [{key: value for key, value in {**box, "name": name, "pressure": pressure}.items()
                                if key not in ("warm_slots", "slot")} for name, pressure in (("a", 2.0), ("b", 1.0))]
        self.assertEqual(first_line(), "host: b (12 of 16 cores free)")
        self.assertEqual(runner.connections, 0)
        # Without warm paths the pool is asked as before.
        self.write(".vapula/run.toml", "")
        first_line()
        self.assertEqual(runner.router.requests[-1]["path"], "/api/v1/compute/pool")

    def test_detach_prints_the_run_id_and_returns(self):
        runner = self.fake()
        runner.script[("POST", "")] = answer_json(202, {"run_id": "x", "state": "starting", "detached": True})
        done = self.run_cli("--requires", "python", "--detach", "--", "sleep", "60")
        self.assertEqual((done.returncode, done.stderr), (0, b""))
        request, = runner.requests
        self.assertEqual(done.stdout.decode(), request["run_id"] + "\n")
        self.assertEqual(request["run"], {"command": ["sleep", "60"], "cpus": 4, "detach": True})
        self.assertEqual([asked["name"] for asked in runner.router.requests], ["create"])       # it goes on: no stop

    def test_status_fetch_and_cancel_use_a_fresh_ticket_on_the_runner(self):
        runner = self.fake()
        run_id = "r-detached1"
        runner.script[("GET", "")] = answer_json(200, {
            "run_id": run_id, "state": "finished", "outcome": "exited", "exit_status": 0,
            "output_tail": "hello from detached\n",
        })
        done = self.run_cli("--status", run_id)
        self.assertEqual((done.returncode, done.stderr), (0, b""))
        self.assertIn(f"run {run_id} on testbox: state=finished outcome=exited exit=0", done.stdout.decode())
        self.assertIn("hello from detached", done.stdout.decode())
        self.assertEqual([asked["name"] for asked in runner.router.requests], ["ticket"])

        runner.router.requests.clear()
        runner.script[("POST", "/cancel")] = answer_json(202, {"run_id": run_id, "state": "running"})
        done = self.run_cli("--cancel", run_id)
        self.assertEqual((done.returncode, done.stderr), (0, b""))
        self.assertIn(f"run {run_id} on testbox: cancel requested (state=running)", done.stdout.decode())

        runner.router.requests.clear()
        self.write(".vapula/run.toml", 'image = "run-python:local"\n[outputs]\npaths = ["out/**"]\n')
        runner.script[("GET", "/outputs")] = answer_bytes(tar_of(("out/res.txt", b"ok\n")))
        done = self.run_cli("--fetch", run_id)
        self.assertEqual((done.returncode, done.stderr), (0, b""))
        self.assertEqual((self.repo / "out" / "res.txt").read_bytes(), b"ok\n")
        self.assertIn(f"fetched 1 output file(s) from {run_id} on testbox", done.stdout.decode())


class LongWaitTests(ClientCase):
    """vap-oq6f.63: Vapula holds one request ten minutes at most, and `--wait` may be hours: the
    client keeps one deadline and asks again, a span at a time. Here a span is a fraction of a second."""

    def waiting(self, *arguments, **more):
        return self.run_cli("--requires", "python", *arguments, "--", "true", env=self.environment(**SPAN, **more))

    def test_a_wait_longer_than_one_span_asks_again_and_runs_when_a_host_comes_free(self):
        runner = self.fake()
        runner.script[("POST", "")] = stream(frame(b"O", b"ran\n"), exited(0))
        runner.router.hosts[0].update(busy=True, busy_reason="another process holds the lock file /srv/lock")
        asks = []

        def create(handler, request):
            asks.append(1)
            (no_host() if len(asks) <= 3 else runner.router.answer_create)(handler, request)

        runner.router.script["create"] = create
        done = self.waiting("--wait", "60")
        self.assertEqual((done.returncode, done.stdout), (0, b"ran\n"), done.stderr)
        waits = [request["body"]["wait"] for request in runner.router.of("create")]
        self.assertEqual(waits, [SPAN_SECONDS] * 4)                     # never more than a span at a time
        self.assertEqual(len({request["raw"] for request in runner.router.of("create")}), 1)
        self.assertEqual(runner.router.of("stop"), [])                  # Vapula ended each of them itself
        lines = done.stderr.decode().splitlines()
        self.assertTrue(lines, "nothing was said while it waited")
        for line in lines:
            self.assertRegex(line, r"^vapula run: still no free host after \d+ of 60 seconds "
                                   r"\(testbox: busy with other work: another process holds the lock file /srv/lock\)$")

    def test_a_long_wait_after_host_busy_waits_out_hourly_429(self):
        runner = self.fake()
        starts = []

        def start_or_busy(handler, request):
            starts.append(1)
            if len(starts) == 1:
                return answer_json(503, {"error": "host busy", "reason": "host busy"},
                                   headers=[("Retry-After", "0.02")])(handler, request)
            return stream(frame(b"O", b"ran\n"), exited(0))(handler, request)

        runner.script[("POST", "")] = start_or_busy
        creates = []

        def create_or_hourly(handler, request):
            creates.append(1)
            if 2 <= len(creates) <= 8:
                return answer_json(429, {"error": "hourly limit", "limit": "hourly"})(handler, request)
            return runner.router.answer_create(handler, request)

        runner.router.script["create"] = create_or_hourly
        done = self.waiting("--wait", "60")
        self.assertEqual((done.returncode, done.stdout), (0, b"ran\n"), done.stderr)
        self.assertEqual(len(creates), 9)
        self.assertIn("hourly run limit reached after busy refusals", done.stderr.decode())

    def test_long_wait_sends_continue_and_shows_queue_position(self):
        runner = self.fake()
        runner.script[("POST", "")] = stream(frame(b"O", b"ran\n"), exited(0))
        asks = []

        def create(handler, request):
            asks.append(1)
            if len(asks) == 1:
                return answer_json(503, {"error": "no host free", "reason": "no host free",
                                         "run": {"id": "r-prev1"}, "queue_position": 2})(handler, request)
            return runner.router.answer_create(handler, request)

        runner.router.script["create"] = create
        done = self.waiting("--wait", "60")
        self.assertEqual((done.returncode, done.stdout), (0, b"ran\n"), done.stderr)
        reqs = runner.router.of("create")
        self.assertIsNone(reqs[0]["body"].get("continue"))
        self.assertEqual(reqs[1]["body"].get("continue"), "r-prev1")
        self.assertIn("queue position 2", done.stderr.decode())

    def test_75_with_the_whole_wait_when_it_runs_out(self):
        runner = self.fake()
        runner.router.script["create"] = no_host()
        runner.router.script["pool"] = answer_json(500, {"error": "no"})    # no reason to give: the time alone
        began = time.monotonic()
        done = self.waiting("--wait", "1.5")
        took = time.monotonic() - began
        self.assertEqual(done.returncode, 75, done.stderr)
        lines = done.stderr.decode().splitlines()
        self.assertEqual(lines[-1], "vapula run: no host free within 1.5 seconds")
        for line in lines[:-1]:
            self.assertRegex(line, r"^vapula run: still no free host after \d+ of 1\.5 seconds$")
        self.assertGreaterEqual(took, 1.5)
        waits = [request["body"]["wait"] for request in runner.router.of("create")]
        self.assertGreaterEqual(len(waits), 2)
        self.assertEqual(waits[0], SPAN_SECONDS)
        self.assertTrue(all(0 <= wait <= SPAN_SECONDS for wait in waits), waits)
        self.assertLessEqual(len(waits), 1.5 / SPAN_SECONDS + 1)        # a span each, not a spin
        self.assertEqual((runner.connections, runner.router.of("stop")), (0, []))

    def test_the_last_span_is_what_is_left_of_the_wait(self):
        runner = self.fake()
        held = []

        def hold(handler, request):         # as the router: it answers when the wait it was given is over
            held.append(request["body"]["wait"])
            time.sleep(request["body"]["wait"])
            no_host()(handler, request)

        runner.router.script["create"] = hold
        done = self.waiting("--wait", "1.2")
        self.assertEqual((done.returncode, done.stderr.splitlines()[-1]),
                         (75, b"vapula run: no host free within 1.2 seconds"))
        self.assertEqual(held[:2], [SPAN_SECONDS, SPAN_SECONDS])
        self.assertLess(held[-1], SPAN_SECONDS)
        self.assertLessEqual(sum(held), 1.2 + 0.01)                     # all it asked for is within the wait

    def test_a_refusal_that_waiting_does_not_mend_is_not_asked_again(self):
        runner = self.fake()
        for status, body, code in (
                (503, {"error": "no enabled pool host has the labels gpu", "reason": "no host can take the run"}, 75),
                (503, {"error": "restarting"}, 69), (429, {"error": "at its concurrent run limit"}, 75),
                (409, {"error": "the run was stopped while it was queued"}, 75), (400, {"error": "bad"}, 64),
                (403, {"error": "not allowed"}, 64), (401, {"error": "who"}, 78), (404, {"error": "not found"}, 69)):
            runner.router.requests.clear()
            runner.router.script["create"] = answer_json(status, body)
            began = time.monotonic()
            done = self.waiting("--wait", "30")
            self.assertEqual(done.returncode, code, (status, done.stderr))
            self.assertEqual([request["name"] for request in runner.router.requests], ["create"], status)
            self.assertEqual(done.stderr.count(b"\n"), 1, done.stderr)
            self.assertLess(time.monotonic() - began, 20)
        # And a Vapula that is not there.
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))
            self.configure(unused.getsockname()[1])     # bound and not listening: nothing answers there
            done = self.waiting("--wait", "30")
        self.assertEqual((done.returncode, done.stderr.count(b"\n")), (69, 1), done.stderr)

    def test_a_stop_signal_between_two_asks_leaves_at_once_with_nothing_to_stop(self):
        for number, code in ((signal.SIGINT, 130), (signal.SIGTERM, 143)):
            runner = self.fake()
            runner.router.script["create"] = no_host()
            process = subprocess.Popen([sys.executable, str(CLI), "run", "--requires", "python", "--wait", "120",
                                        "--", "true"], cwd=str(self.repo), env=self.environment(**SPAN),
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.addCleanup(process.wait)
            self.addCleanup(process.kill)
            deadline = time.monotonic() + 20
            while len(runner.router.of("create")) < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertGreaterEqual(len(runner.router.of("create")), 2)
            began = time.monotonic()
            process.send_signal(number)
            output, errors = process.communicate(timeout=20)
            self.assertEqual(process.returncode, code, errors)
            self.assertLess(time.monotonic() - began, 5)
            # Vapula ended each run when its span was over, and none is known here: nothing to stop.
            self.assertEqual((runner.router.of("stop"), runner.connections), ([], 0))
            self.assertNotIn(b"interrupted", errors)
            self.assertNotIn(b"Traceback", errors)

    def test_a_stop_signal_in_a_later_span_hangs_up_on_vapula(self):
        runner = self.fake()
        gone, release, asks = threading.Event(), threading.Event(), []
        self.addCleanup(release.set)

        def create(handler, request):
            asks.append(1)
            if len(asks) == 1:
                return no_host()(handler, request)
            while not release.is_set():     # as the router: it holds the request, and notices the client leaving
                try:
                    if handler.connection.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT) == b"":
                        return gone.set()
                except BlockingIOError:
                    release.wait(0.02)

        runner.router.script["create"] = create
        process = subprocess.Popen([sys.executable, str(CLI), "run", "--requires", "python", "--wait", "120",
                                    "--", "true"], cwd=str(self.repo), env=self.environment(**SPAN),
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        deadline = time.monotonic() + 20
        while len(asks) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        process.send_signal(signal.SIGTERM)
        output, errors = process.communicate(timeout=20)
        self.assertEqual(process.returncode, 143, errors)
        self.assertTrue(gone.wait(10), "the request to Vapula was not hung up")
        self.assertEqual((runner.router.of("stop"), runner.connections), ([], 0))
        self.assertNotIn(b"interrupted", errors)

    def test_the_span_can_only_be_made_shorter_and_dry_run_and_detach_do_not_wait(self):
        runner = self.fake()
        runner.script[("POST", "")] = answer_json(202, {"run_id": "x"})
        done = self.run_cli("--requires", "python", "--wait", "9000", "--detach", "--", "true",
                            env=self.environment(VAPULA_RUN_WAIT_SPAN="5000"))
        self.assertEqual((done.returncode, done.stderr), (0, b""))
        self.assertEqual(runner.router.of("create")[0]["body"]["wait"], 600)
        self.assertRegex(done.stdout.decode(), r"^r-[0-9a-f]{32}\n$")
        runner.router.requests.clear()
        done = self.run_cli("--requires", "python", "--wait", "9000", "--dry-run", "--", "true")
        self.assertEqual((done.returncode, done.stderr), (0, b""))
        self.assertEqual([request["name"] for request in runner.router.requests], ["pool"])

    def test_what_is_said_while_waiting_is_at_most_a_line_a_minute(self):
        now, errors = [1000.0], io.StringIO()
        with patch.object(sys, "stderr", errors):
            sparse = cli._Sparse(60, clock=lambda: now[0])
            self.assertTrue(sparse.due())
            sparse.note("one")
            for later in (1, 30, 59.9):
                now[0] = 1000 + later
                self.assertFalse(sparse.due())
                sparse.note("too soon")
            now[0] = 1060
            sparse.note("two")
        self.assertEqual(errors.getvalue(), "vapula run: one\nvapula run: two\n")
        self.assertEqual((cli.MAX_WAIT, cli.MAX_ROUTER_WAIT, cli.WAIT_NOTE_SECONDS), (14400, 600, 60))


class InterruptTests(ClientCase):
    """An interrupted client closes its connection to the runner, which cancels an attached run at
    once, and tells Vapula to stop the run, which needs no ticket and reaches a run of any age."""

    def running(self, stop=None):
        """A client attached to a run that has printed and now hangs; returns (runner, process)."""
        runner = self.fake()
        release = threading.Event()
        self.addCleanup(release.set)
        runner.closed = threading.Event()

        def hang(handler):
            while not release.is_set():       # until the client hangs up, as the runner itself notices it
                try:
                    if handler.connection.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT) == b"":
                        break
                except BlockingIOError:
                    release.wait(0.02)
                except OSError:
                    break
            runner.closed.set()

        runner.script[("POST", "")] = stream(frame(b"O", b"started\n"), hang)
        if stop is not None:
            runner.router.script["stop"] = lambda handler, request: release.wait(60)
        process = self.start_cli("--requires", "python", "--", "sleep", "600")
        self.assertEqual(process.stdout.readline(), b"started\n")
        return runner, process

    def wait_for_stop(self, runner):
        deadline = time.monotonic() + 10
        while not runner.router.of("stop"):
            self.assertLess(time.monotonic(), deadline, "no stop request arrived")
            time.sleep(0.01)
        return runner.router.of("stop")[0]

    def test_ctrl_c_and_sigterm_stop_the_run_through_vapula_and_hang_up_on_the_runner(self):
        for number, code in ((signal.SIGINT, 130), (signal.SIGTERM, 143)):
            runner, process = self.running()
            began = time.monotonic()
            process.send_signal(number)
            self.assertEqual(process.wait(10), code)
            self.assertLess(time.monotonic() - began, 3)
            request = self.wait_for_stop(runner)
            self.assertEqual((request["run_id"], request["token"]),
                             (runner.of("POST")[0]["run_id"], f"Bearer {TOKEN}"))
            self.assertTrue(runner.closed.wait(10), "the connection to the runner was not closed")
            self.assertEqual(runner.of("POST", "/cancel"), [])      # nothing that would need a ticket
            errors = process.stderr.read()
            self.assertRegex(errors.decode(), r"^vapula run: interrupted; stopping run r-[0-9a-f]{32} on testbox\n$")
            self.check_nothing_secret(errors)

    def test_ctrl_c_exits_promptly_when_vapula_does_not_answer_the_stop(self):
        runner, process = self.running(stop="hangs")
        began = time.monotonic()
        process.send_signal(signal.SIGINT)
        self.assertEqual(process.wait(10), 130)
        self.assertLess(time.monotonic() - began, cli.CANCEL_TIMEOUT + 2)
        self.wait_for_stop(runner)
        self.assertTrue(runner.closed.wait(10))         # the runner is hung up on whatever Vapula does
        self.assertIn(b"Vapula did not confirm the stop; the closed connection cancels the run", process.stderr.read())

    def test_a_second_ctrl_c_exits_at_once(self):
        runner, process = self.running(stop="hangs")
        process.send_signal(signal.SIGINT)
        self.wait_for_stop(runner)              # the client is now waiting for Vapula's answer
        began = time.monotonic()
        process.send_signal(signal.SIGINT)
        self.assertEqual(process.wait(10), 130)
        self.assertLess(time.monotonic() - began, 1)

    def test_ctrl_c_while_waiting_for_a_host_hangs_up_on_vapula_and_leaves_at_once(self):
        runner = self.fake()
        gone, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def queued(handler, request):       # as the router: it holds the request, and notices the client leaving
            while not release.is_set():
                try:
                    if handler.connection.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT) == b"":
                        gone.set()
                        return
                except BlockingIOError:
                    release.wait(0.02)

        runner.router.script["create"] = queued
        process = self.start_cli("--requires", "python", "--wait", "60", "--", "true")
        deadline = time.monotonic() + 10
        while not runner.router.requests and time.monotonic() < deadline:
            time.sleep(0.01)
        began = time.monotonic()
        process.send_signal(signal.SIGINT)
        self.assertEqual(process.wait(10), 130)
        self.assertLess(time.monotonic() - began, 3)
        self.assertTrue(gone.wait(10), "the request to Vapula was not hung up")
        # No run id was ever known here, so there is nothing to stop and nothing to say.
        self.assertEqual((runner.router.of("stop"), runner.connections), ([], 0))
        self.assertNotIn(b"interrupted", process.stderr.read())

    def test_ctrl_c_while_the_host_is_full_stops_the_run_vapula_made(self):
        runner = self.fake()
        runner.script[("POST", "")] = answer_json(503, {"error": "busy"}, [("Retry-After", "5")])
        process = self.start_cli("--requires", "python", "--wait", "60", "--", "true")
        deadline = time.monotonic() + 10
        while not runner.requests and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.2)
        process.send_signal(signal.SIGINT)
        self.assertEqual(process.wait(10), 130)
        self.assertEqual(self.wait_for_stop(runner)["run_id"], runner.requests[0]["run_id"])


# --- the declared outputs ------------------------------------------------------------------

class OutputsTests(ClientCase):
    def setUp(self):
        super().setUp()
        self.outside = self.tmp / "outside"
        self.outside.mkdir()
        (self.outside / "target.txt").write_text("untouched\n")

    def unpack(self, data, patterns=("out/**",), limit=1 << 20):
        with tempfile.TemporaryFile() as packed:
            packed.write(data)
            return cli.unpack_outputs(packed, str(self.repo), list(patterns), limit)

    def refused(self, data, patterns=("out/**",), limit=1 << 20):
        """The reason a tar is refused; nothing in or around the tree may have changed."""
        before = (self.listing(), self.listing(self.tmp), (self.repo / ".git" / "config").read_bytes())
        with self.assertRaises(cli.OutputsError) as caught:
            self.unpack(data, patterns, limit)
        self.assertEqual((self.listing(), self.listing(self.tmp), (self.repo / ".git" / "config").read_bytes()),
                         before)
        self.assertEqual((self.outside / "target.txt").read_text(), "untouched\n")
        return str(caught.exception)

    def test_declared_files_are_written_with_their_times_and_modes(self):
        script = tarfile.TarInfo("out/deep/run me.sh")
        script.size, script.mtime, script.mode = 3, 1_111_111_111.5, 0o4777
        packed = io.BytesIO()
        with gzip.GzipFile(fileobj=packed, mode="wb") as zipped, tarfile.open(fileobj=zipped, mode="w") as archive:
            archive.addfile(script, io.BytesIO(b"go\n"))
            for name, content in (("out/r.txt", b"result\n"), ("coverage.xml", b"<c/>\n")):
                info = tarfile.TarInfo(name)
                info.size, info.mtime = len(content), 1_234_567_890
                archive.addfile(info, io.BytesIO(content))
        self.write("out/r.txt", "stale\n")
        self.assertEqual(self.unpack(packed.getvalue(), ["out", "coverage.xml"]), 3)
        self.assertEqual((self.repo / "out" / "r.txt").read_text(), "result\n")
        self.assertEqual((self.repo / "coverage.xml").stat().st_mtime, 1_234_567_890)
        written = (self.repo / "out" / "deep" / "run me.sh").stat()
        self.assertEqual((stat.S_IMODE(written.st_mode), written.st_mtime), (0o755, 1_111_111_111.5))
        self.assertEqual([name for name in self.listing() if ".vapula-output" in name], [])

    def test_a_tar_that_could_leave_the_tree_or_holds_anything_but_files_is_refused_whole(self):
        good = ("out/good.txt", b"good\n")
        for bad, reason in (
                (("/abs/x.txt", b"x"), "not a path inside the tree"),
                (("../escape.txt", b"x"), "not a path inside the tree"),
                (("out/../../escape.txt", b"x"), "not a path inside the tree"),
                (("out/./x.txt", b"x"), "not a path inside the tree"),
                (("out//x.txt", b"x"), "not a path inside the tree"),
                (special("out/link", tarfile.SYMTYPE, "/etc/passwd"), "not a regular file"),
                (special("out/link", tarfile.SYMTYPE, "good.txt"), "not a regular file"),
                (special("out/hard", tarfile.LNKTYPE, "out/good.txt"), "not a regular file"),
                (special("out/dir", tarfile.DIRTYPE), "not a regular file"),
                (special("out/fifo", tarfile.FIFOTYPE), "not a regular file"),
                (special("out/device", tarfile.CHRTYPE), "not a regular file"),
                (special("out/block", tarfile.BLKTYPE), "not a regular file"),
                (("other/x.txt", b"x"), "not a declared output"),
                (("outer.txt", b"x"), "not a declared output"),
                (("out/good.txt", b"again"), "comes twice"),
                (("out/big.bin", b"x" * 5000), "more than this client accepts")):
            # The bad member comes after a good one: nothing at all may be written.
            reason_given = self.refused(tar_of(good, bad), limit=4000)
            self.assertIn(reason, reason_given, bad)
        self.assertIn("cannot be read", self.refused(b"not a gzip stream"))
        self.assertIn("cannot be read", self.refused(tar_of(good)[:-20]))

    def test_nothing_is_written_into_a_git_directory_whatever_the_file_declares(self):
        for name in (".git/config", ".git/hooks/pre-commit", ".GIT/config", "sub/.git/config", "sub/.git"):
            self.assertIn("inside .git", self.refused(tar_of((name, b"[core]\n")), patterns=["**", ".git", "sub"]), name)

    def test_a_decompression_bomb_is_refused(self):
        bomb = tar_of(("out/zeros.bin", b"\0" * (200 << 20)))
        self.assertLess(len(bomb), 2 << 20)
        self.assertIn("more than this client accepts", self.refused(bomb, limit=1 << 20))

    def test_nothing_is_written_through_a_link_in_the_local_tree(self):
        os.symlink(self.outside, self.repo / "out")                     # a directory that is a link
        self.assertIn("cannot write out/x.txt", self.refused(tar_of(("out/x.txt", b"x"))))
        os.remove(self.repo / "out")
        (self.repo / "out").mkdir()
        os.symlink(self.outside, self.repo / "out" / "deeper")
        self.assertIn("cannot write", self.refused(tar_of(("out/deeper/x.txt", b"x"))))
        os.remove(self.repo / "out" / "deeper")
        # A link where a file goes is replaced by the file, not followed.
        os.symlink(self.outside / "target.txt", self.repo / "out" / "r.txt")
        os.symlink(self.outside / "new.txt", self.repo / "out" / "dangling.txt")
        self.assertEqual(self.unpack(tar_of(("out/r.txt", b"mine\n"), ("out/dangling.txt", b"mine\n"))), 2)
        self.assertFalse((self.repo / "out" / "r.txt").is_symlink())
        self.assertEqual((self.repo / "out" / "r.txt").read_text(), "mine\n")
        self.assertEqual(sorted(path.name for path in self.outside.iterdir()), ["target.txt"])
        self.assertEqual((self.outside / "target.txt").read_text(), "untouched\n")
        # A directory where a file goes is an error, and the half-written file is removed.
        (self.repo / "out" / "isdir").mkdir()
        with self.assertRaises(cli.OutputsError):
            self.unpack(tar_of(("out/isdir", b"x")))
        self.assertEqual([name for name in self.listing() if ".vapula-output" in name], [])

    def run_with_outputs(self, data, status=0, described=None):
        runner = self.fake()
        self.write(".vapula/run.toml", 'requires = ["python"]\n[outputs]\npaths = ["out/**"]\n')
        described = described or {"available": True, "files": 1, "bytes": 1, "skipped": [], "error": ""}
        runner.script[("POST", "")] = stream(frame(b"O", b"ran\n"), exited(status, outputs=described))
        runner.script[("GET", "/outputs")] = answer_bytes(data) if isinstance(data, bytes) else data
        return runner, self.run_cli("--", "make")

    def test_outputs_are_fetched_with_the_runs_ticket_and_copied_into_the_tree(self):
        runner, done = self.run_with_outputs(tar_of(("out/deep/r.txt", b"result\n")), status=3)
        self.assertEqual((done.returncode, done.stdout, done.stderr), (3, b"ran\n", b""))
        self.assertEqual((self.repo / "out" / "deep" / "r.txt").read_text(), "result\n")
        fetch, = runner.of("GET", "/outputs")
        self.assertEqual(fetch["run_id"], runner.of("POST")[0]["run_id"])
        # The ticket that came with the run still has time: Vapula is not asked for another.
        self.assertEqual(fetch["ticket"], runner.of("POST")[0]["ticket"])
        runner_ticket.verify(SECRET, fetch["ticket"], fetch["run_id"])
        self.assertEqual([request["name"] for request in runner.router.requests], ["create"])
        self.assertEqual(sorted(path.name for path in self.tmp.iterdir()), ["home", "outside", "tree"])   # no temp files

    def outlasting(self, status=0):
        """A run with a declared output that is over only when its ticket is at its end."""
        runner = self.fake()
        runner.router.lifetime = 1
        self.write(".vapula/run.toml", 'requires = ["python"]\n[outputs]\npaths = ["out/**"]\n')
        runner.script[("POST", "")] = stream(frame(b"O", b"ran\n"), exited(status, outputs={
            "available": True, "files": 1, "bytes": 1, "skipped": [], "error": ""}))
        runner.script[("GET", "/outputs")] = answer_bytes(tar_of(("out/r.txt", b"result\n")))
        return runner

    def test_outputs_of_a_run_that_outlasted_its_ticket_are_fetched_with_a_fresh_one_from_vapula(self):
        for status in (0, 5):
            runner = self.outlasting(status)
            done = self.run_cli("--", "make")
            self.assertEqual((done.returncode, done.stdout, done.stderr), (status, b"ran\n", b""))
            self.assertEqual((self.repo / "out" / "r.txt").read_text(), "result\n")
            shutil.rmtree(self.repo / "out")
            self.assertEqual([request["name"] for request in runner.router.requests], ["create", "ticket"])
            asked = runner.router.of("ticket")[0]
            fetch, = runner.of("GET", "/outputs")
            self.assertEqual((asked["run_id"], asked["token"], asked["raw"]),
                             (fetch["run_id"], f"Bearer {TOKEN}", b""))
            # The fresh ticket, not the first: this run's, and one that cannot start anything.
            first, fresh = runner.router.tickets
            self.assertEqual((runner.of("POST")[0]["ticket"], fetch["ticket"]), (first, fresh))
            found = runner_ticket.verify(SECRET, fresh, fetch["run_id"])
            self.assertEqual((found.client, found.request), ("tester", ""))

    def test_without_a_fresh_ticket_the_outputs_are_not_fetched_and_a_zero_becomes_70(self):
        """Vapula refuses, is gone or answers nonsense: said plainly, and never a silent 0."""
        gone = answer_json(409, {"error": "the run's host is no longer a pool host of this controller",
                                 "reason": "host is not a configured pool host"})
        for answer, why in (
                (gone, b"HTTP 409: the run's host is no longer a pool host of this controller"),
                (answer_json(404, {"error": "no such run"}), b"HTTP 404: no such run"),
                (answer_json(429, {"error": "slow down", "limit": "tickets"}), b"HTTP 429: slow down"),
                (answer_json(200, {"ticket": "has a space", "ticket_expires": 1}), b"its answer holds no usable ticket"),
                (answer_json(200, {"ticket": "v2.x", "ticket_expires": "soon"}), b"its answer holds no usable ticket"),
                (lambda handler, request: handler.connection.close(), b"cannot reach Vapula at 127.0.0.1 port ")):
            for status, code in ((0, 70), (5, 5)):
                runner = self.outlasting(status)
                runner.router.script["ticket"] = answer
                done = self.run_cli("--", "make")
                self.assertEqual((done.returncode, done.stdout), (code, b"ran\n"), done.stderr)
                self.assertTrue(done.stderr.startswith(
                    b"vapula run: the declared outputs were not copied back: the run outlasted its ticket, and "
                    b"Vapula gave no fresh one (") and done.stderr.count(b"\n") == 1, done.stderr)
                self.assertIn(why, done.stderr)
                self.assertNotIn(b"vap-oq6f", done.stderr)
                self.assertEqual(runner.of("GET", "/outputs"), [])
                self.assertFalse((self.repo / "out").exists())

    def test_a_ticket_the_runner_calls_expired_is_replaced_once_and_the_fetch_tried_again(self):
        """The runner's clock decides. A ticket this machine still trusts may be over there."""
        runner = self.fake()
        self.write(".vapula/run.toml", 'requires = ["python"]\n[outputs]\npaths = ["out/**"]\n')
        runner.script[("POST", "")] = stream(exited(0, outputs={
            "available": True, "files": 1, "bytes": 1, "skipped": [], "error": ""}))
        data = answer_bytes(tar_of(("out/r.txt", b"result\n")))

        def by_ticket(handler, request):
            (data if request["ticket"] == runner.router.tickets[-1] and len(runner.router.tickets) > 1
             else answer_json(401, {"error": "ticket refused: expired"}))(handler, request)

        runner.script[("GET", "/outputs")] = by_ticket
        done = self.run_cli("--", "make")
        self.assertEqual((done.returncode, done.stderr), (0, b""))
        self.assertEqual((self.repo / "out" / "r.txt").read_text(), "result\n")
        self.assertEqual([request["ticket"] for request in runner.of("GET", "/outputs")], runner.router.tickets)
        # A runner that refuses the fresh one as well is asked no third time.
        shutil.rmtree(self.repo / "out")
        runner.script[("GET", "/outputs")] = answer_json(401, {"error": "ticket refused: bad signature"})
        before = len(runner.requests), len(runner.router.requests)
        done = self.run_cli("--", "make")
        self.assertEqual(done.returncode, 70)
        self.assertEqual(done.stderr, b"vapula run: the declared outputs were not copied back: runner testbox "
                                      b"answered HTTP 401: ticket refused: bad signature\n")
        self.assertEqual((len(runner.requests) - before[0], len(runner.router.requests) - before[1]), (3, 2))

    def test_a_run_that_declared_none_or_has_none_fetches_nothing(self):
        runner, done = self.run_with_outputs(b"", described={"available": False, "files": 0, "bytes": 0,
                                                             "skipped": ["out/link: is a link"], "error": ""})
        self.assertEqual((done.returncode, done.stdout), (0, b"ran\n"))
        self.assertEqual(done.stderr, b"vapula run: output not copied back: out/link: is a link\n")
        self.assertEqual(runner.of("GET", "/outputs"), [])

    def test_outputs_that_are_refused_or_lost_turn_a_zero_into_70_and_leave_a_failure_as_it_is(self):
        hostile = tar_of(("out/fine.txt", b"x"), ("../escape.txt", b"x"))
        for data, reason in ((hostile, b"not a path inside the tree"),
                             (answer_json(404, {"error": "this run has no outputs to fetch"}), b"HTTP 404"),
                             (lambda handler, request: handler.connection.close(), b"could not be asked")):
            for status, code in ((0, 70), (5, 5)):
                _, done = self.run_with_outputs(data, status=status)
                self.assertEqual((done.returncode, done.stdout), (code, b"ran\n"), done.stderr)
                self.assertIn(b"vapula run: the declared outputs were not copied back: ", done.stderr)
                self.assertIn(reason, done.stderr)
                self.assertFalse((self.repo / "out").exists() or (self.tmp / "escape.txt").exists())
        _, done = self.run_with_outputs(b"", described={"available": False, "files": 0, "bytes": 0, "skipped": [],
                                                        "error": "the declared outputs are larger than 9 bytes"})
        self.assertEqual(done.returncode, 70)
        self.assertIn(b"larger than 9 bytes", done.stderr)


# --- against the runner itself -------------------------------------------------------------

def _fake_docker_source() -> str:
    """The stand-in `docker` of the runner's own tests (runner/tests/test_execute.py), without importing pytest."""
    tree = ast.parse((ROOT / "runner" / "tests" / "test_execute.py").read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "FAKE_DOCKER":
            return ast.literal_eval(node.value)
    raise AssertionError("runner/tests/test_execute.py no longer defines FAKE_DOCKER")


def _image_present() -> bool:
    """Whether the run image exists locally; these tests never pull it."""
    try:
        return subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True, timeout=20,
                              check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _docker(*arguments) -> str:
    return subprocess.run(["docker", *arguments], capture_output=True, text=True, timeout=60, check=True).stdout


class RealRunnerTests(ClientCase):
    """The client against the data port of runner/, on 127.0.0.1 and an ephemeral port."""

    def start_runner(self, docker, secret=None, **changes):
        values = dict(host="127.0.0.1", port=0, work_root=str(self.tmp / "work"), ticket_secret=SECRET,
                      images=[IMAGE], default_image=IMAGE, max_cpus=4, default_cpus=1, default_memory="512m")
        values.update(changes)
        # A work root has one runner: the one a test started before goes first.
        getattr(self, "_stop_runner", lambda: None)()
        server = runner_server.DataServer(runner_server.Config(**values), docker=docker)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        stopped = []

        def stop():
            if not stopped:
                stopped.append(True)
                server.shutdown()
                thread.join()
                server.close()

        self._stop_runner = stop
        self.addCleanup(stop)
        # The stand-in router gives out tickets signed with this runner's secret, as Vapula does.
        self.route_to(server.server_address[1], secret=values["ticket_secret"] if secret is None else secret)
        return server

    def left_behind(self):
        work = self.tmp / "work"
        return sorted(str(path.relative_to(work)) for path in work.rglob("*")
                      if path.name not in ("outputs", "started.log", "image-usage.json"))

    def test_the_runner_with_a_stand_in_docker_takes_the_snapshot_and_passes_the_status_through(self):
        state = self.tmp / "docker-state"
        state.mkdir()
        script = self.tmp / "fake_docker.py"
        script.write_text(_fake_docker_source())
        for status in (7, 0):
            with patch.dict(os.environ, {"FAKE_DOCKER_STATE": str(state), "FAKE_DOCKER_MODE": f"exit:{status}"}):
                server = self.start_runner([sys.executable, str(script)])
                self.write("untracked.txt", "new\n")
                done = self.run_cli("--requires", "python", "--", "pytest", "-q", cwd=self.repo / "sub")
                self.assertEqual(done.returncode, status, done.stderr)
                self.assertEqual(sorted(done.stdout.split()), [b"err", b"out"])
                self.assertEqual(done.stderr, b"")
                record, = server.service._records.values()
                self.assertEqual((record.client, record.request.workdir, record.request.command, record.clean),
                                 ("tester", "sub", ["pytest", "-q"], True))
                self.assertEqual(self.left_behind(), [])
        # What the runner refuses comes back as 70 with its reason.
        with patch.dict(os.environ, {"FAKE_DOCKER_STATE": str(state), "FAKE_DOCKER_MODE": "exit:0"}):
            self.start_runner([sys.executable, str(script)])
            self.write(".vapula/run.toml", 'image = "elsewhere/other:latest"\n')
            done = self.run_cli("--", "true")
            self.assertEqual(done.returncode, 70)
            self.assertIn(b"refused the run: HTTP 403: that image is not on this runner's allowlist", done.stderr)
            # A ticket signed with anything but this runner's secret opens nothing.
            self.start_runner([sys.executable, str(script)], secret="another-secret-of-the-right-length-0123456789")
            self.write(".vapula/run.toml", 'requires = ["python"]\n')
            done = self.run_cli("--", "true")
            self.assertEqual(done.returncode, 70)
            self.assertIn(b"HTTP 401: ticket refused: bad signature", done.stderr)
            self.assertEqual(self.left_behind(), [])

    @unittest.skipUnless(_image_present(), f"run image {IMAGE} is not present locally")
    def test_real_container_reads_optional_git_history_and_sees_the_disk_changes(self):
        self.start_runner(runner_execute.DOCKER)
        git(self.repo, "update-ref", "refs/remotes/origin/master", "HEAD")
        self.write(".vapula/run.toml", f'image = "{IMAGE}"\nnetwork = "none"\n[snapshot]\ngit_history = 2\n')
        self.write("topic.txt", "topic\n")
        git(self.repo, "add", "topic.txt")
        git(self.repo, "commit", "-qm", "topic")
        self.write("tracked.txt", "on disk\n")
        done = self.run_cli("--", "sh", "-c", "git log --format=%s -3 && git diff --stat origin/master && "
                            "git status --short", cwd=self.repo / "sub", timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        self.assertTrue(done.stdout.startswith(b"topic\nbase\n"), done.stdout)
        self.assertIn(b"2 files changed", done.stdout)
        self.assertIn(b" M ../tracked.txt\n", done.stdout)

    @unittest.skipUnless(_image_present(), f"run image {IMAGE} is not present locally")
    def test_real_dirty_tree_runs_in_a_container_in_order_with_its_status_and_outputs(self):
        instance_filter = f"label={runner_execute.INSTANCE_LABEL}={runner_execute.instance_id(self.tmp / 'work')}"
        self.start_runner(runner_execute.DOCKER)
        self.write(".vapula/run.toml", f'image = "{IMAGE}"\nrequires = ["python"]\ncpus = 1\ntimeout = 60\n'
                                       'network = "none"\n[snapshot]\nexclude = ["*.skip"]\n'
                                       '[outputs]\npaths = ["sub/out/**"]\n')
        self.write("tracked.txt", "an uncommitted change\n", mtime=1_234_567_890_000_000_000)
        self.write("sub/untracked file.txt", "untracked\n")
        self.write("ignored.txt", "ignored\n")
        self.write("sub/left.skip", "excluded\n")
        self.write("sub/run.sh", "cat ../tracked.txt; echo to-stderr >&2; cat 'untracked file.txt'; "
                                 "ls ../ignored.txt left.skip 2>/dev/null; pwd; id -u; mkdir -p out/deep; "
                                 "date -r ../tracked.txt +%s > out/mtime.txt; echo result > out/deep/r.txt; "
                                 "ln -s /etc/hostname out/link; echo last; exit 5\n")
        done = self.run_cli("--", "sh", "run.sh", cwd=self.repo / "sub", timeout=120)
        self.assertEqual(done.returncode, 5, done.stderr)
        # Docker delivers container stdout and stderr over separate pipes, so cross-stream
        # ordering of to-stderr relative to adjacent stdout lines is not guaranteed under load.
        lines = done.stdout.decode().splitlines()
        self.assertIn("to-stderr", lines)
        self.assertEqual([line for line in lines if line != "to-stderr"],
                         ["an uncommitted change", "untracked", "/workspace/sub", "10001", "last"])
        self.assertEqual(done.stderr, b"vapula run: output not copied back: sub/out/link: is a link\n")
        self.assertEqual((self.repo / "sub" / "out" / "deep" / "r.txt").read_text(), "result\n")
        self.assertEqual((self.repo / "sub" / "out" / "mtime.txt").read_text(), "1234567890\n")
        self.assertFalse((self.repo / "sub" / "out" / "link").exists())
        # A zero is a zero, and nothing of either run is left on the runner.
        (self.repo / "sub" / "run.sh").write_text("echo fine\n")
        done = self.run_cli("--", "sh", "run.sh", cwd=self.repo / "sub", timeout=120)
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, b"fine\n", b""))
        self.assertEqual(self.left_behind(), [])
        self.assertEqual(_docker("ps", "--all", "--quiet", "--filter", instance_filter).split(), [])

    @unittest.skipUnless(_image_present(), f"run image {IMAGE} is not present locally")
    def test_real_ctrl_c_removes_the_container(self):
        instance_filter = f"label={runner_execute.INSTANCE_LABEL}={runner_execute.instance_id(self.tmp / 'work')}"
        server = self.start_runner(runner_execute.DOCKER)
        self.write(".vapula/run.toml", f'image = "{IMAGE}"\ncpus = 1\nnetwork = "none"\n')
        process = self.start_cli("--", "sh", "-c", "echo started; sleep 300")
        self.assertEqual(process.stdout.readline(), b"started\n")
        self.assertEqual(len(_docker("ps", "--quiet", "--filter", instance_filter).split()), 1)
        began = time.monotonic()
        process.send_signal(signal.SIGINT)
        self.assertEqual(process.wait(30), 130)
        self.assertLess(time.monotonic() - began, 15)
        record, = server.service._records.values()
        self.assertTrue(record.done.wait(30), "the run did not end")
        self.assertEqual((record.outcome, record.clean), ("cancelled", True))
        self.assertEqual(self.left_behind(), [])
        self.assertEqual(_docker("ps", "--all", "--quiet", "--filter", instance_filter).split(), [])


if __name__ == "__main__":
    unittest.main()
