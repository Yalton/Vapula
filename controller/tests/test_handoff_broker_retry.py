"""A repeated /run with the same clientRef never starts a second writer (vap-q4fh).

The OpenCode adapter asks the handoff broker again with the same clientRef when
an admission outlasts its request timeout. These tests drive the real broker
(vapula.handoff_broker) and HandoffRunner over a Unix socket, with bd and
Docker replaced, so a slow admission is deterministic.

bd runs before the ledger's write lock is taken (vap-cl1i), so a slow bd never
makes another ledger writer wait, and a locked ledger is answered with 503.
"""

from __future__ import annotations

import json
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from vapula import handoff_broker, handoff_runner

TOKEN = "t" * 32
BEAD = {"id": "itest-1", "status": "in_progress", "assignee": "sender", "dependencies": []}


class FakeHost:
    """bd that can be held mid-admission, and a Docker that records each call."""

    def __init__(self):
        self.calls = []
        self.containers = {}
        self.hold = threading.Event()
        self.hold.set()
        self.in_bd = threading.Event()
        self.started = threading.Event()
        self.lock = threading.Lock()
        self.bd_entered = 0

    def bd(self, _database, _args, **_kwargs):
        with self.lock:
            self.bd_entered += 1
        self.in_bd.set()
        if not self.hold.wait(10):
            raise RuntimeError("test never released bd")
        return [dict(BEAD)]

    def docker(self, *args, check=True):
        self.calls.append(args[0])
        done = lambda stdout="": subprocess.CompletedProcess(args, 0, stdout, "")
        if args[0] == "image":
            return done("sha256:" + "0" * 64)
        if args[0] == "create":
            ref = next(a.split("=", 1)[1] for a in args if a.startswith("vapula.client_ref="))
            container = f"c{len(self.containers)}"
            self.containers[container] = ref
            return done(container + "\n")
        if args[0] == "inspect":
            container = args[-1]
            return done(json.dumps([{
                "Id": container, "State": {"Status": "running"}, "RestartCount": 0,
                "Config": {"Labels": {"vapula.gate": "gate",
                                      "vapula.client_ref": self.containers[container]}},
                "HostConfig": {"RestartPolicy": {"Name": "no"}}}]))
        if args[0] == "start":
            self.started.set()
            return done()
        raise AssertionError(f"unexpected docker call {args}")


class RepeatedRunTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.host = FakeHost()
        for patcher in (patch.object(handoff_runner.HandoffRunner, "BUSY_TIMEOUT", 1),
                        patch.object(handoff_runner.server_beads, "run_existing_json",
                                     side_effect=self.host.bd),
                        patch.object(handoff_runner, "_docker", side_effect=self.host.docker)):
            patcher.start()
            self.addCleanup(patcher.stop)
        (root / "workspace").mkdir()
        runner = handoff_runner.HandoffRunner(root / "ledger.sqlite")
        runner.register("gate", "itest", "itest-1", "sender", "receiver", root / "workspace",
                        "python:3.13-slim")
        runner.bind_session("gate", "ses_1")
        self.host.in_bd.clear()  # register asked bd too; count only admissions.
        self.host.bd_entered = 0
        self.ledger = root / "ledger.sqlite"
        self.runner = runner
        self.socket_path = str(root / "handoff.sock")
        server = handoff_broker._Server(self.socket_path, handoff_broker._Handler)
        server.runner, server.gate_id, server.token = runner, "gate", TOKEN
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .05})
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 10)
        self.addCleanup(server.shutdown)
        self.addCleanup(self.host.hold.set)

    def send(self, path, body):
        """Open one connection and send one request; the caller reads or drops it."""
        payload = json.dumps(body).encode()
        connection = socket.socket(socket.AF_UNIX)
        connection.settimeout(20)
        connection.connect(self.socket_path)
        connection.sendall(
            f"POST {path} HTTP/1.1\r\nHost: broker\r\nAuthorization: Bearer {TOKEN}\r\n"
            f"Content-Type: application/json\r\nContent-Length: {len(payload)}\r\n"
            "Connection: close\r\n\r\n".encode() + payload)
        return connection

    @staticmethod
    def answer(connection):
        with connection:
            data = b""
            while chunk := connection.recv(65536):
                data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        return int(head.split()[1]), json.loads(body)

    def run_ref(self, ref="call_1", command="make test"):
        return self.send("/run", {"sessionId": "ses_1", "clientRef": ref, "command": command})

    def test_a_retry_after_the_client_gave_up_returns_the_writer_already_started(self):
        self.host.hold.clear()
        first = self.run_ref()
        self.assertTrue(self.host.in_bd.wait(10))
        first.close()  # The adapter's request timed out; the broker keeps admitting.
        self.host.hold.set()
        self.assertTrue(self.host.started.wait(10))
        status, value = self.answer(self.run_ref())
        self.assertEqual((status, value["state"], value["created"]), (200, "start_issued", False))
        self.assertEqual(self.host.calls.count("create"), 1)
        self.assertEqual(self.host.calls.count("start"), 1)
        status, value = self.answer(self.send("/result", {"sessionId": "ses_1", "clientRef": "call_1"}))
        self.assertEqual((status, value["state"]), (200, "running"))

    def wait_for_bd(self, count):
        deadline = time.monotonic() + 10
        while self.host.bd_entered < count:
            self.assertLess(time.monotonic(), deadline, "admissions never reached bd")
            time.sleep(.01)

    def test_a_retry_during_a_slow_admission_creates_exactly_one_writer(self):
        # Both requests verify the Bead outside the lock; the reservation is
        # decided again under it, so only one of them creates the writer.
        self.host.hold.clear()
        first = self.run_ref()
        second = self.run_ref()
        self.wait_for_bd(2)
        self.host.hold.set()
        answers = [self.answer(first), self.answer(second)]
        self.assertEqual([status for status, _ in answers], [200, 200])
        self.assertEqual(sorted(value["created"] for _, value in answers), [False, True])
        for _, value in answers:
            self.assertIn(value["state"], ("reserved", "created", "start_issued"))
        self.assertEqual(self.host.calls.count("create"), 1)
        self.assertEqual(self.host.calls.count("start"), 1)

    def test_a_slow_bd_does_not_hold_the_ledger_lock(self):
        # The busy timeout is 1 s here; bd is held far longer. Before vap-cl1i
        # these writes raised sqlite3.OperationalError: database is locked.
        self.host.hold.clear()
        first = self.run_ref()
        self.wait_for_bd(1)
        self.assertEqual(self.runner.bind_session("gate", "ses_1")["sessionId"], "ses_1")
        self.runner.hold("gate")
        self.runner.activate("gate")
        self.host.hold.set()
        status, value = self.answer(first)
        self.assertEqual((status, value["created"]), (200, True))
        self.assertEqual(self.host.calls.count("start"), 1)

    def test_a_fence_while_bd_runs_refuses_the_write(self):
        self.host.hold.clear()
        first = self.run_ref()
        self.wait_for_bd(1)
        self.assertEqual(self.runner.checkpoint("gate")["state"], "drained")
        self.host.hold.set()
        status, value = self.answer(first)
        self.assertEqual((status, value["error"]), (409, "runner is fenced; new writes refused"))
        self.assertNotIn("create", self.host.calls)

    def test_a_locked_ledger_answers_503_and_a_retry_admits_once(self):
        with closing(sqlite3.connect(self.ledger, timeout=0)) as other:
            other.execute("BEGIN IMMEDIATE")
            status, value = self.answer(self.run_ref())
            other.rollback()
        self.assertEqual((status, value["error"]),
                         (503, "runner ledger is busy; retry with the same clientRef"))
        self.assertNotIn("create", self.host.calls)
        status, value = self.answer(self.run_ref())
        self.assertEqual((status, value["created"]), (200, True))
        self.assertEqual(self.host.calls.count("create"), 1)

    def test_the_same_clientref_with_another_command_is_refused(self):
        self.assertEqual(self.answer(self.run_ref())[0], 200)
        status, value = self.answer(self.run_ref(command="rm -rf src"))
        self.assertEqual((status, value["error"]), (409, "clientRef already used for another command"))
        self.assertEqual(self.host.calls.count("create"), 1)


if __name__ == "__main__":
    unittest.main()
