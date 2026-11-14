"""`vapula run` (bin/vapula): the compute client of docs/compute-offload.md.

Most tests run the client as a shell would, against a scripted stand-in for a
runner's data port on 127.0.0.1, so they need neither Docker nor the runner.
RealRunnerTests start the runner of runner/ in this process: once with the
runner tests' stand-in `docker`, and once with real containers from
`run-python:local` (or $RUNNER_TEST_IMAGE), skipped when that image is not
present locally, as in runner/tests.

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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "bin" / "vapula"
sys.path.insert(0, str(ROOT / "runner"))

from vapula_runner import execute as runner_execute  # noqa: E402
from vapula_runner import server as runner_server  # noqa: E402
from vapula_runner import ticket as runner_ticket  # noqa: E402

SECRET = "ticket-secret-never-printed-0123456789abcdef"
IMAGE = os.environ.get("RUNNER_TEST_IMAGE", "run-python:local")

SPEC_FILE = '''\
image    = "gitea.example/fleet/run-dotnet8:latest"   # must be on the controller's allowlist
requires = ["dotnet8"]
cpus     = 8
timeout  = 3600

[cache]                       # named volumes that survive between runs
nuget = "/home/worker/.nuget/packages"

[warm]                        # build directories kept between runs (opt-in, see below)
paths = ["bin", "obj", "tests/**/bin", "tests/**/obj"]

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


class ClientCase(unittest.TestCase):
    """A git working tree, a client.env in a temporary home, and the client run as a shell runs it."""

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

    def configure(self, port, mode=0o600, secret=SECRET, extra=""):
        lines = [f"VAPULA_RUN_URL=http://127.0.0.1:{port}", "VAPULA_RUN_HOST=testbox", "VAPULA_RUN_LABELS=python,linux",
                 "VAPULA_RUN_CLIENT=tester"]
        if secret:
            lines.append(f"VAPULA_RUN_SECRET = {secret}")
        self.config.write_text("# compute\n" + "\n".join(lines) + "\n" + extra)
        self.config.chmod(mode)

    def environment(self, **more):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.home),
               "VAPULA_CLIENT_CONFIG": str(self.config), "GIT_CONFIG_GLOBAL": os.devnull, "TMPDIR": str(self.tmp)}
        env.update(more)
        return env

    def run_cli(self, *arguments, cwd=None, env=None, timeout=60):
        done = subprocess.run([sys.executable, str(CLI), "run", *arguments], cwd=str(cwd or self.repo),
                              env=env or self.environment(), capture_output=True, timeout=timeout)
        self.assertNotIn(SECRET.encode(), done.stdout + done.stderr, "the secret was printed")
        return done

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

    def fake(self):
        runner = FakeRunner()
        self.addCleanup(runner.stop)
        self.configure(runner.port)
        return runner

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
        members, _, left_out = self.snapshot()
        self.assertEqual(sorted(members), [".gitignore", "sub/run.sh", "tracked.txt"])
        self.assertEqual(left_out, ["module (a submodule or nested repository)",
                                    "nested (a submodule or nested repository)"])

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

    def test_a_snapshot_over_the_limit_is_refused_with_the_ten_largest_paths(self):
        runner = self.fake()
        for index in range(12):
            self.write(f"data/blob-{index:02}.bin", os.urandom(2000 + 100 * index))
        self.configure(runner.port, extra="VAPULA_RUN_MAX_SNAPSHOT=20k\n")
        done = self.run_cli("--requires", "python", "--", "true")
        self.assertEqual(done.returncode, 64, done.stderr)
        lines = done.stderr.decode().splitlines()
        self.assertIn("larger than 20480 bytes compressed", lines[0])
        self.assertTrue(lines[0].startswith("vapula run: "))
        self.assertEqual([line.split() for line in lines[1:]],
                         [[str(2000 + 100 * index), f"data/blob-{index:02}.bin"] for index in range(11, 1, -1)])
        self.assertEqual((done.stdout, runner.connections), (b"", 0))
        self.assertEqual(self.run_cli("--requires", "python", "--dry-run", "--", "true").returncode, 64)


# --- the repository file ---------------------------------------------------------------

class RunFileTests(ClientCase):
    EXPECTED = {"image": "gitea.example/fleet/run-dotnet8:latest", "requires": ["dotnet8"], "cpus": 8,
                "timeout": 3600, "cache": {"nuget": "/home/worker/.nuget/packages"},
                "warm": {"paths": ["bin", "obj", "tests/**/bin", "tests/**/obj"]},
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
                                 "cpus": 8, "timeout": 3600, "network": "",
                                 "cache": {"nuget": "/home/worker/.nuget/packages"},
                                 "warm": ["bin", "obj", "tests/**/bin", "tests/**/obj"],
                                 "exclude": ["Assets/**/*.png", "*.import"], "outputs": ["TestResults/**"]})
        os.remove(self.repo / ".vapula" / "run.toml")
        self.assertIsNone(cli.load_run_file(str(self.repo)))

    def test_a_file_that_cannot_be_used_is_refused_with_78(self):
        for text, reason in (('imge = "x"\n', "unknown key imge"), ('[outputs]\npath = ["x"]\n', "unknown key path"),
                             ('cpus = "many"\n', "cpus must be a number"), ('cpus = 0\n', "cpus must be a number"),
                             ('requires = "gpu"\n', "requires must be a list"), ('requires = ["a b"]\n', "host label"),
                             ('[outputs]\npaths = ["../x"]\n', "stay inside the tree"),
                             ('[outputs]\npaths = ["/etc"]\n', "stay inside the tree"),
                             ('[snapshot]\nexclude = ["a//b"]\n', "stay inside the tree"),
                             ('network = "host"\n', "network must be"), ('[cache]\nnuget = 3\n', "names to paths"),
                             ('image = \n', "run.toml: ")):
            self.write(".vapula/run.toml", text)
            with self.assertRaises(cli.RunError, msg=text) as caught:
                cli.load_run_file(str(self.repo))
            self.assertEqual(caught.exception.code, 78)
            self.assertIn(reason, str(caught.exception))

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
    def test_the_clients_ticket_is_the_runners(self):
        expires = int(time.time()) + 300
        mine = cli.sign_ticket(SECRET, "r1-abc", "tester@box", expires)
        self.assertEqual(mine, runner_ticket.sign(SECRET, "r1-abc", "tester@box", expires))
        self.assertEqual(runner_ticket.verify(SECRET, mine, "r1-abc"), ("r1-abc", "tester@box", expires, ""))
        with self.assertRaises(runner_ticket.TicketError):
            runner_ticket.verify(SECRET, mine, "r2")
        # The ticket that starts a run is signed for the request, as the runner's own signer does it.
        sent = cli.canonical_request({"command": ["pytest", "-q"], "image": "run-python:local", "cpus": 2.0})
        starting = cli.sign_ticket(SECRET, "r1-abc", "tester@box", expires, sent)
        self.assertEqual(starting, runner_ticket.sign(SECRET, "r1-abc", "tester@box", expires, sent))
        self.assertTrue(starting.startswith("v2."))
        found = runner_ticket.verify(SECRET, starting, "r1-abc")
        runner_ticket.check_request(found, sent)
        for other in (sent.replace(b"run-python", b"run-dotnet8"), sent + b"\n"):
            with self.assertRaises(runner_ticket.TicketError):
                runner_ticket.check_request(found, other)
        with self.assertRaises(runner_ticket.TicketError):      # and the other kind starts nothing
            runner_ticket.check_request(runner_ticket.verify(SECRET, mine, "r1-abc"), sent)
        self.assertEqual(cli.TICKET_LIFETIME, runner_ticket.DEFAULT_LIFETIME)
        with patch("getpass.getuser", return_value="some one"), patch("socket.gethostname", return_value="bøx"):
            name = cli.client_name({})
        self.assertEqual(name, "some-one@b-x")
        runner_ticket.sign(SECRET, "r1", name, expires)     # a name the runner accepts

    def test_every_request_carries_a_ticket_the_runner_accepts_and_a_run_id_it_allows(self):
        runner = self.fake()
        runner.script[("POST", "")] = stream(exited(0))
        self.assertEqual(self.run_cli("--requires", "python", "--", "true").returncode, 0)
        request, = runner.requests
        self.assertRegex(request["run_id"], r"^[a-z0-9][a-z0-9-]{0,62}$")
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
            request = runner.requests[-1]
            self.assertEqual(request["sent"], runner_ticket.canonical_request(request["run"]))
            runner_ticket.check_request(runner_ticket.verify(SECRET, request["ticket"], request["run_id"]),
                                        request["sent"])
        self.assertIn(b'"cpus":3,', runner.requests[-2]["sent"])        # --cpus 3 is the number 3, not 3.0
        self.assertIn(b'"cpus":1.5,', runner.requests[-1]["sent"])
        self.assertIn('"outputs":["Résultats/**"]'.encode(), runner.requests[0]["sent"])

    def test_a_command_word_that_is_not_text_is_refused_before_anything_is_sent(self):
        runner = self.fake()
        done = self.run_cli("--requires", "python", "--", "printf", b"\xff\xfe")
        self.assertEqual(done.returncode, 64, done.stderr)
        self.assertIn(b"the run request cannot be sent: a run request must be valid Unicode", done.stderr)
        self.assertEqual(runner.connections, 0)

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

    def test_a_client_env_others_can_read_is_refused_when_it_holds_the_secret(self):
        runner = self.fake()
        runner.script[("POST", "")] = stream(exited(0))
        for mode in (0o640, 0o604, 0o644):
            self.configure(runner.port, mode=mode)
            for arguments in (("--", "true"), ("--dry-run", "--", "true")):
                done = self.run_cli("--requires", "python", *arguments)
                self.assertEqual(done.returncode, 78, done.stderr)
                self.assertIn(b"must be readable by its owner only (chmod 600", done.stderr)
        self.assertEqual(runner.connections, 0)
        # Without the secret in it the file may stay as open as the other client tools leave it.
        self.configure(runner.port, mode=0o644, secret="")
        done = self.run_cli("--requires", "python", "--", "true", env=self.environment(VAPULA_RUN_SECRET=SECRET))
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_a_missing_or_unusable_setting_is_78_and_never_quotes_the_secret(self):
        runner = self.fake()
        self.configure(runner.port, secret="")
        done = self.run_cli("--requires", "python", "--", "true")
        self.assertEqual((done.returncode, done.stderr), (78, b"vapula run: VAPULA_RUN_SECRET is not set\n"))
        short = self.run_cli("--requires", "python", "--", "true", env=self.environment(VAPULA_RUN_SECRET="short-one"))
        self.assertEqual(short.returncode, 78)
        self.assertNotIn(b"short-one", short.stderr)
        self.config.write_text("VAPULA_RUN_URL=https://user:pw@box/x\n")
        self.assertEqual(self.run_cli("--requires", "python", "--", "true").returncode, 78)
        self.config.unlink()
        done = self.run_cli("--requires", "python", "--", "true")
        self.assertEqual(done.returncode, 78)
        self.assertIn(b"no runner is configured", done.stderr)
        self.assertEqual(runner.connections, 0)

    def test_the_secret_is_never_on_a_command_line(self):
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
        self.assertNotIn(SECRET, logged)
        self.assertNotIn(runner.requests[0]["ticket"], logged)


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
        self.assertEqual(runner.requests[0]["run"], {"command": ["prog", "--flag", "-x", "a b"]})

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
            "network": "none", "caches": {"pip": "/home/worker/.cache/pip"}, "outputs": ["sub/out/**"]})
        members, content = read_tar(runner.requests[0]["body"])
        self.assertEqual(sorted(members), [".gitignore", ".vapula/run.toml", "sub", "sub/run.sh", "tracked.txt"])
        self.assertEqual(content["tracked.txt"], b"changed\n")
        done = self.run_cli("--cpus", "2", "--timeout", "1.5", "--requires", "linux,python", "--host", "testbox",
                            "--clean", "--", "true")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual({key: runner.requests[1]["run"][key] for key in ("cpus", "timeout")},
                         {"cpus": 2, "timeout": 1.5})
        self.assertNotIn("workdir", runner.requests[1]["run"])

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
        self.assertEqual(runner.connections, 0)

    def test_69_when_the_runner_cannot_be_reached(self):
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
        closed.close()
        self.configure(port)
        done = self.run_cli("--requires", "python", "--", "true")
        self.assertEqual((done.returncode, done.stdout), (69, b""))
        self.assertRegex(done.stderr.decode(), r"^vapula run: cannot reach runner testbox at 127\.0\.0\.1 port \d+: .+\n$")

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

    def test_75_when_no_host_is_free_within_wait_or_none_will_do(self):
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
        # A host that becomes free in time takes the run.
        calls = []

        def busy_once(handler, request):
            calls.append(1)
            (answer_json(503, {"error": "busy"}, [("Retry-After", "0.2")]) if len(calls) == 1
             else stream(frame(b"O", b"ran\n"), exited(0)))(handler, request)

        runner.script[("POST", "")] = busy_once
        done = self.run_cli("--requires", "python", "--wait", "20", "--", "true")
        self.assertEqual((done.returncode, done.stdout), (0, b"ran\n"))
        before = runner.connections
        for arguments, reason in ((("--requires", "gpu,python"), b"host testbox lacks the required label gpu"),
                                  (("--requires", "python", "--host", "otherbox"), b"no host named otherbox")):
            done = self.run_cli(*arguments, "--", "true")
            self.assertEqual(done.returncode, 75)
            self.assertIn(reason, done.stderr)
        self.assertEqual(runner.connections, before)

    def test_124_when_the_run_reaches_its_time_limit(self):
        runner = self.fake()
        runner.script[("POST", "")] = stream(frame(b"O", b"slow\n"), exited(124, "timeout"))
        done = self.run_cli("--requires", "python", "--timeout", "5", "--", "sleep", "60")
        self.assertEqual((done.returncode, done.stdout), (124, b"slow\n"))
        self.assertRegex(done.stderr.decode(), r"^vapula run: run r[0-9a-f-]+ reached its time limit on testbox "
                                               r"and was stopped\n$")

    def test_dry_run_prints_host_image_and_size_and_contacts_nothing(self):
        runner = self.fake()
        self.configure(runner.port, secret="")          # it needs no secret either
        self.write("untracked.txt", "x" * 5000)
        done = self.run_cli("--requires", "python", "--dry-run", "--", "true", cwd=self.repo / "sub")
        self.assertEqual(done.returncode, 0, done.stderr)
        lines = done.stdout.decode().splitlines()
        self.assertEqual(lines[0], f"host: testbox (http://127.0.0.1:{runner.port})")
        self.assertEqual(lines[1], "image: (the default image of the runner)")
        size = re.fullmatch(r"snapshot: (\d+) bytes compressed, 5 members, (\d+) bytes of files", lines[2])
        self.assertTrue(size and 100 < int(size.group(1)) < 2000 and int(size.group(2)) > 5000, lines)
        self.assertEqual(lines[3], "directory: sub")
        self.write(".vapula/run.toml", 'image = "run-python:local"\n')
        done = self.run_cli("--dry-run", "--", "true")
        self.assertIn(b"image: run-python:local\n", done.stdout)
        self.assertEqual((runner.connections, runner.requests), (0, []))

    def test_detach_prints_the_run_id_and_returns(self):
        runner = self.fake()
        runner.script[("POST", "")] = answer_json(202, {"run_id": "x", "state": "starting", "detached": True})
        done = self.run_cli("--requires", "python", "--detach", "--", "sleep", "60")
        self.assertEqual((done.returncode, done.stderr), (0, b""))
        request, = runner.requests
        self.assertEqual(done.stdout.decode(), request["run_id"] + "\n")
        self.assertEqual(request["run"], {"command": ["sleep", "60"], "detach": True})


class InterruptTests(ClientCase):
    def running(self, cancel):
        """A client attached to a run that has printed and now hangs; returns (runner, process, release)."""
        runner = self.fake()
        release = threading.Event()
        self.addCleanup(release.set)
        runner.script[("POST", "")] = stream(frame(b"O", b"started\n"), lambda handler: release.wait(60))
        runner.script[("POST", "/cancel")] = cancel(release)
        process = self.start_cli("--requires", "python", "--", "sleep", "600")
        self.assertEqual(process.stdout.readline(), b"started\n")
        return runner, process

    def wait_for_cancel(self, runner):
        deadline = time.monotonic() + 10
        while not runner.of("POST", "/cancel"):
            self.assertLess(time.monotonic(), deadline, "no cancel request arrived")
            time.sleep(0.01)
        return runner.of("POST", "/cancel")[0]

    def test_ctrl_c_and_sigterm_cancel_the_run(self):
        for number, code in ((signal.SIGINT, 130), (signal.SIGTERM, 143)):
            runner, process = self.running(lambda release: answer_json(202, {"state": "running"}))
            began = time.monotonic()
            process.send_signal(number)
            self.assertEqual(process.wait(10), code)
            self.assertLess(time.monotonic() - began, 3)
            request = self.wait_for_cancel(runner)
            self.assertEqual(request["run_id"], runner.of("POST")[0]["run_id"])
            runner_ticket.verify(SECRET, request["ticket"], request["run_id"])
            errors = process.stderr.read()
            self.assertRegex(errors.decode(), r"^vapula run: interrupted; cancelling run r[0-9a-f-]+ on testbox\n$")
            self.assertNotIn(SECRET.encode(), errors)

    def test_ctrl_c_exits_promptly_when_the_runner_does_not_answer_the_cancel(self):
        runner, process = self.running(lambda release: lambda handler, request: release.wait(60))
        began = time.monotonic()
        process.send_signal(signal.SIGINT)
        self.assertEqual(process.wait(10), 130)
        self.assertLess(time.monotonic() - began, cli.CANCEL_TIMEOUT + 2)
        self.wait_for_cancel(runner)
        self.assertIn(b"did not confirm the cancel", process.stderr.read())

    def test_a_second_ctrl_c_exits_at_once(self):
        runner, process = self.running(lambda release: lambda handler, request: release.wait(60))
        process.send_signal(signal.SIGINT)
        self.wait_for_cancel(runner)            # the client is now waiting for the runner's answer
        began = time.monotonic()
        process.send_signal(signal.SIGINT)
        self.assertEqual(process.wait(10), 130)
        self.assertLess(time.monotonic() - began, 1)

    def test_ctrl_c_while_waiting_for_a_host_leaves_at_once(self):
        runner = self.fake()
        runner.script[("POST", "")] = answer_json(503, {"error": "busy"}, [("Retry-After", "5")])
        runner.script[("POST", "/cancel")] = answer_json(404, {"error": "no such run"})
        process = self.start_cli("--requires", "python", "--wait", "60", "--", "true")
        deadline = time.monotonic() + 10
        while not runner.requests and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.2)
        process.send_signal(signal.SIGINT)
        self.assertEqual(process.wait(10), 130)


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

    def test_outputs_are_fetched_with_a_fresh_ticket_and_copied_into_the_tree(self):
        runner, done = self.run_with_outputs(tar_of(("out/deep/r.txt", b"result\n")), status=3)
        self.assertEqual((done.returncode, done.stdout, done.stderr), (3, b"ran\n", b""))
        self.assertEqual((self.repo / "out" / "deep" / "r.txt").read_text(), "result\n")
        fetch, = runner.of("GET", "/outputs")
        self.assertEqual(fetch["run_id"], runner.of("POST")[0]["run_id"])
        # A ticket of the kind that cannot start a run: the request is not needed to fetch what it made.
        self.assertEqual(runner_ticket.verify(SECRET, fetch["ticket"], fetch["run_id"]).request, "")
        self.assertEqual(sorted(path.name for path in self.tmp.iterdir()), ["home", "outside", "tree"])   # no temp files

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

    def start_runner(self, docker, **changes):
        values = dict(host="127.0.0.1", port=0, work_root=str(self.tmp / "work"), ticket_secret=SECRET,
                      images=[IMAGE], default_image=IMAGE, max_cpus=2, default_cpus=1, default_memory="512m")
        values.update(changes)
        server = runner_server.DataServer(runner_server.Config(**values), docker=docker)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()

        def stop():
            server.shutdown()
            thread.join()
            server.close()

        self.addCleanup(stop)
        self.configure(server.server_address[1])
        return server

    def left_behind(self):
        work = self.tmp / "work"
        return sorted(str(path.relative_to(work)) for path in work.rglob("*")
                      if path.name not in ("outputs", "started.log"))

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
            env = self.environment(VAPULA_RUN_SECRET="another-secret-of-the-right-length-0123456789")
            done = subprocess.run([sys.executable, str(CLI), "run", "--requires", "python", "--", "true"],
                                  cwd=str(self.repo), env=env, capture_output=True, timeout=60)
            self.assertEqual(done.returncode, 70)
            self.assertIn(b"HTTP 401: ticket refused: bad signature", done.stderr)
            self.assertEqual(self.left_behind(), [])

    @unittest.skipUnless(_image_present(), f"run image {IMAGE} is not present locally")
    def test_real_dirty_tree_runs_in_a_container_in_order_with_its_status_and_outputs(self):
        before = _docker("ps", "--all", "--quiet", "--filter", "label=vapula.runner=1").split()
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
        self.assertEqual(done.stdout.decode().splitlines(),
                         ["an uncommitted change", "to-stderr", "untracked", "/workspace/sub", "10001", "last"])
        self.assertEqual(done.stderr, b"vapula run: output not copied back: sub/out/link: is a link\n")
        self.assertEqual((self.repo / "sub" / "out" / "deep" / "r.txt").read_text(), "result\n")
        self.assertEqual((self.repo / "sub" / "out" / "mtime.txt").read_text(), "1234567890\n")
        self.assertFalse((self.repo / "sub" / "out" / "link").exists())
        # A zero is a zero, and nothing of either run is left on the runner.
        (self.repo / "sub" / "run.sh").write_text("echo fine\n")
        done = self.run_cli("--", "sh", "run.sh", cwd=self.repo / "sub", timeout=120)
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, b"fine\n", b""))
        self.assertEqual(self.left_behind(), [])
        self.assertEqual(_docker("ps", "--all", "--quiet", "--filter", "label=vapula.runner=1").split(), before)

    @unittest.skipUnless(_image_present(), f"run image {IMAGE} is not present locally")
    def test_real_ctrl_c_removes_the_container(self):
        before = _docker("ps", "--all", "--quiet", "--filter", "label=vapula.runner=1").split()
        server = self.start_runner(runner_execute.DOCKER)
        self.write(".vapula/run.toml", f'image = "{IMAGE}"\ncpus = 1\nnetwork = "none"\n')
        process = self.start_cli("--", "sh", "-c", "echo started; sleep 300")
        self.assertEqual(process.stdout.readline(), b"started\n")
        self.assertEqual(len(_docker("ps", "--quiet", "--filter", "label=vapula.runner=1").split()), len(before) + 1)
        began = time.monotonic()
        process.send_signal(signal.SIGINT)
        self.assertEqual(process.wait(15), 130)
        self.assertLess(time.monotonic() - began, 5)
        record, = server.service._records.values()
        self.assertTrue(record.done.wait(30), "the run did not end")
        self.assertEqual((record.outcome, record.clean), ("cancelled", True))
        self.assertEqual(self.left_behind(), [])
        self.assertEqual(_docker("ps", "--all", "--quiet", "--filter", "label=vapula.runner=1").split(), before)


if __name__ == "__main__":
    unittest.main()
