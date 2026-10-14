"""Job callbacks: the outbox, signing, delivery to a real local HTTP server, retry and give-up."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import broker_client
from messenger import apitoken, callbacks, config, jobs, server
from messenger.config import Config, Contact
from messenger.store import Store
from test_messenger_jobapi import TOKEN, client, sha

SECRET = "s" * 40


class Receiver:
    """A local HTTP server that records each POST and answers with the next queued status."""

    def __init__(self):
        self.requests, self.statuses, self.delay = [], [], 0.0
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                receiver.requests.append((self.path, dict(self.headers), body))
                time.sleep(receiver.delay)
                status = receiver.statuses.pop(0) if receiver.statuses else 204
                self.send_response(status)
                if 300 <= status < 400:
                    self.send_header("Location", "http://127.0.0.1:1/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/hook"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class Clock:
    def __init__(self):
        self.now = time.time() + 1  # the store stamps callbacks with wall time

    def __call__(self):
        return self.now


class OutboxTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "m.db")
        self.tid, _ = self.store.create_job("ancilla", "ref-1", "local", "yalt/lab", "x", "http://h/hook")

    def test_each_callback_state_change_queues_one_event(self):
        self.store.set_state(self.tid, "running")
        self.assertEqual(self.store.callbacks(self.tid), [])
        self.store.set_state(self.tid, "stalled", "CI failed")
        self.store.set_state(self.tid, "stalled", "CI failed; reason updated")  # not a change of state
        self.store.set_state(self.tid, "queued", "retry requested")
        self.store.set_state(self.tid, "merged")
        rows = self.store.callbacks(self.tid)
        self.assertEqual([r["event"] for r in rows], ["job.stalled", "job.finished"])
        self.assertEqual(len({r["event_id"] for r in rows}), 2)
        self.assertTrue(all(r["event_id"].startswith(self.tid + ".") for r in rows))
        self.assertEqual(json.loads(rows[0]["snapshot"])["reason"], "CI failed")  # the state as it changed
        self.assertEqual((rows[0]["status"], rows[0]["client"], rows[0]["url"]), ("pending", "ancilla", "http://h/hook"))

    def test_stopped_team_job_emits_one_terminal_callback(self):
        tid = self.store.create_team("yalt/lab", "job", {"lead": "local"}, ["yalt/lab"],
                                     api_client="ancilla", client_ref="team-ref", callback_url="http://h/hook")
        self.store.set_state(tid, "stopping")
        self.store.set_state(tid, "stopped", "Stopped by owner")
        self.store.set_state(tid, "stopped", "Stopped by owner")
        rows = self.store.callbacks(tid)
        self.assertEqual([row["event"] for row in rows], ["job.finished"])
        self.assertEqual(json.loads(rows[0]["snapshot"])["state"], "stopped")

    def test_threads_without_a_callback_queue_nothing(self):
        tid = self.store.create_direct("local", "yalt/lab", "by hand")
        no_url, _ = self.store.create_job("ancilla", "", "local", "yalt/lab", "x")
        for thread in (tid, no_url):
            self.store.set_state(thread, "failed", "boom")
            self.assertEqual(self.store.callbacks(thread), [])


class DelivererTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.receiver = Receiver()
        self.addCleanup(self.receiver.close)
        self.store = Store(Path(self.dir.name) / "m.db")
        self.cfg = Config((Contact("local", "Local", "local", None, ("direct",)),), (), "x:y", 2,
                          api_clients=(client(callback_hosts=("127.0.0.1",)),), public_url="http://devhost:8800")
        self.clock, self.alerts = Clock(), []
        self.deliverer = callbacks.Deliverer(self.store, self.cfg, gitea_url="https://repo.example",
                                             clock=self.clock, alert=self.alerts.append)
        self.tid, _ = self.store.create_job("ancilla", "ref-1", "local", "yalt/lab", "x", self.receiver.url)

    def finish(self, state="merged"):
        self.store.set_state(self.tid, state, pr_number=3, pr_url="https://repo.example/yalt/lab/pulls/3")
        return self.store.callbacks(self.tid)[-1]

    def test_delivers_a_signed_callback_once(self):
        row = self.finish()
        self.assertEqual(self.deliverer.run_once(), 1)
        self.assertEqual(self.deliverer.run_once(), 0)
        [(path, headers, body)] = self.receiver.requests
        self.assertEqual(path, "/hook")
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(headers["X-Vapula-Event"], "job.finished")
        self.assertEqual(headers["X-Vapula-Event-Id"], row["event_id"])
        self.assertEqual(headers["X-Vapula-Timestamp"], str(int(self.clock.now)))
        self.assertTrue(callbacks.verify(SECRET, headers["X-Vapula-Timestamp"], body,
                                         headers["X-Vapula-Signature-256"]))
        self.assertFalse(callbacks.verify("t" * 40, headers["X-Vapula-Timestamp"], body,
                                          headers["X-Vapula-Signature-256"]))
        self.assertFalse(callbacks.verify(SECRET, headers["X-Vapula-Timestamp"], body + b" ",
                                          headers["X-Vapula-Signature-256"]))
        import hashlib
        import hmac
        expected = hmac.new(SECRET.encode(), f"{headers['X-Vapula-Timestamp']}.".encode() + body,
                            hashlib.sha256).hexdigest()
        self.assertEqual(headers["X-Vapula-Signature-256"], f"sha256={expected}")
        payload = json.loads(body)
        self.assertEqual(set(payload), {"event", "job", "delivered_at"})
        self.assertEqual(payload["event"], "job.finished")
        job = payload["job"]
        self.assertEqual((job["id"], job["state"], job["done"], job["outcome"], job["client_ref"], job["pr_number"]),
                         (self.tid, "merged", True, "merged", "ref-1", 3))
        self.assertEqual(job["repo_url"], "https://repo.example/yalt/lab")
        self.assertEqual(job["prs"], [{"series": 0, "pr_number": 3, "pr_url": "https://repo.example/yalt/lab/pulls/3",
                                       "state": "merged"}])
        self.assertNotIn("callback_url", job)
        done = self.store.callbacks(self.tid)[0]
        self.assertEqual((done["status"], done["attempts"]), ("delivered", 1))
        self.assertIsNotNone(done["delivered_at"])

    def test_a_team_job_callback_lists_its_piece_branches(self):
        team = {"lead": "local", "builders": ["local"], "piece_reviewer": "local", "final_reviewer": "local",
                "max_parallel": 1}
        tid = self.store.create_team("yalt/lab", "job", team, ["yalt/lab"], api_client="ancilla",
                                     client_ref="team-ref", callback_url=self.receiver.url)
        piece = {"repo": "yalt/lab", "title": "t", "description": "", "acceptance": "", "builder": "local",
                 "depends_on": []}
        self.store.add_pieces(tid, [dict(piece, id="p1"), dict(piece, id="p2")])
        self.store.update_piece(tid, "p1", state="merged", branch="team/p1",
                                pr_url="https://repo.example/yalt/lab/pulls/4")
        self.store.set_state(tid, "merged")
        # A later change to a piece is not what the job's merge reported.
        self.store.update_piece(tid, "p2", state="cancelled", branch="team/p2")
        self.assertEqual(self.deliverer.run_once(), 1)
        job = json.loads(self.receiver.requests[-1][2])["job"]
        self.assertEqual(job["branches"], [
            {"name": "p1", "branch": "team/p1", "pr_url": "https://repo.example/yalt/lab/pulls/4", "state": "merged"},
            {"name": "p2", "branch": None, "pr_url": None, "state": "pending"}])
        # The same body GET /api/v1/jobs/{id} gives for those pieces.
        row = self.store.callbacks(tid)[0]
        snapshot = json.loads(row["snapshot"])
        self.assertEqual(job["branches"], jobs.view(snapshot, pieces=snapshot["pieces"])["branches"])

    def test_a_legacy_team_callback_carries_the_pieces_as_they_are_at_delivery(self):
        team = {"lead": "local", "builders": ["local"], "piece_reviewer": "local", "final_reviewer": "local",
                "max_parallel": 1}
        tid = self.store.create_team("yalt/lab", "job", team, ["yalt/lab"], api_client="ancilla",
                                     callback_url=self.receiver.url)
        self.store.add_pieces(tid, [{"id": "p1", "repo": "yalt/lab", "title": "t", "description": "",
                                     "acceptance": "", "builder": "local", "depends_on": []}])
        self.store.update_piece(tid, "p1", branch="team/p1")
        self.store.set_state(tid, "failed", "boom")
        with closing(self.store._connect()) as db, db:  # as an older Messenger queued it
            snapshot = json.loads(db.execute("SELECT snapshot FROM callbacks WHERE thread_id = ?", (tid,))
                                  .fetchone()[0])
            snapshot.pop("pieces")
            db.execute("UPDATE callbacks SET snapshot = ? WHERE thread_id = ?", (json.dumps(snapshot), tid))
        # Changed after the row was queued: a legacy row has no pieces of its own, so it
        # reports current state, not the state at the time it was queued.
        self.store.update_piece(tid, "p1", branch="team/p1-rebuilt")
        self.assertEqual(self.deliverer.run_once(), 1)
        job = json.loads(self.receiver.requests[-1][2])["job"]
        self.assertEqual(job["branches"], [{"name": "p1", "branch": "team/p1-rebuilt", "pr_url": None,
                                            "state": "pending"}])

    def test_stalled_sends_job_stalled(self):
        self.finish("stalled")
        self.deliverer.run_once()
        self.assertEqual(json.loads(self.receiver.requests[0][2])["event"], "job.stalled")

    def test_retries_with_backoff_then_succeeds(self):
        self.receiver.statuses = [500, 503]
        self.finish()
        self.assertEqual(self.deliverer.run_once(), 0)
        row = self.store.callbacks(self.tid)[0]
        self.assertEqual((row["status"], row["attempts"], row["last_error"]), ("pending", 1, "HTTP 500"))
        self.assertEqual(row["next_at"], self.clock.now + 30)
        self.assertEqual(self.deliverer.run_once(), 0)  # not due yet
        self.assertEqual(len(self.receiver.requests), 1)
        self.clock.now += 30
        self.deliverer.run_once()
        self.assertEqual(self.store.callbacks(self.tid)[0]["next_at"], self.clock.now + 120)
        self.clock.now += 120
        self.assertEqual(self.deliverer.run_once(), 1)
        ids = {headers["X-Vapula-Event-Id"] for _, headers, _ in self.receiver.requests}
        self.assertEqual(len(ids), 1)  # every retry names the same event
        self.assertEqual(self.alerts, [])

    def test_gives_up_after_a_day_with_an_alert(self):
        self.receiver.statuses = [500] * 40
        self.finish()
        delays = []
        while self.store.callbacks(self.tid)[0]["status"] == "pending":
            row = self.store.callbacks(self.tid)[0]
            self.clock.now = max(self.clock.now, row["next_at"])
            self.deliverer.run_once()
            after = self.store.callbacks(self.tid)[0]
            if after["status"] == "pending":
                delays.append(after["next_at"] - self.clock.now)
        self.assertEqual(delays[:5], [30, 120, 600, 3600, 3600])
        row = self.store.callbacks(self.tid)[0]
        self.assertEqual(row["status"], "failed")
        self.assertLessEqual(self.clock.now - row["first_at"], callbacks.GIVE_UP_SECONDS)
        self.assertIn("gave up after", row["last_error"])
        [alert] = self.alerts
        self.assertIn(self.tid, alert)
        self.assertNotIn(SECRET, alert)
        self.clock.now += 10 * 86400
        self.deliverer.run_once()
        self.assertEqual(len(self.receiver.requests), row["attempts"])  # no more tries

    def test_unreachable_receiver_is_retried(self):
        self.receiver.close()
        self.finish()
        self.deliverer.run_once()
        row = self.store.callbacks(self.tid)[0]
        self.assertEqual(row["status"], "pending")
        self.assertIn("URLError", row["last_error"])

    def test_a_redirect_is_not_followed(self):
        self.receiver.statuses = [302]
        self.finish()
        self.deliverer.run_once()
        self.assertEqual(len(self.receiver.requests), 1)
        self.assertEqual(self.store.callbacks(self.tid)[0]["last_error"], "HTTP 302")

    def test_a_slow_receiver_times_out(self):
        self.receiver.delay = 1.0
        self.deliverer.post = lambda url, body, headers: callbacks.post(url, body, headers, timeout=0.2)
        self.finish()
        started = time.monotonic()
        self.deliverer.run_once()
        self.assertLess(time.monotonic() - started, 0.9)
        self.assertEqual(self.store.callbacks(self.tid)[0]["status"], "pending")

    def test_revoked_or_rescoped_client_gives_up_at_once(self):
        for cfg in (Config(self.cfg.contacts, (), "x:y", 2),
                    Config(self.cfg.contacts, (), "x:y", 2, api_clients=(client(callback_secret=""),)),
                    Config(self.cfg.contacts, (), "x:y", 2, api_clients=(client(callback_hosts=("other.lan",)),))):
            with self.subTest(cfg=cfg):
                self.store.set_state(self.tid, "queued")
                self.store.set_state(self.tid, "failed")
                self.deliverer.cfg = cfg
                self.alerts.clear()
                self.clock.now = time.time() + 1  # on a slow host the callback may postdate setUp's clock
                self.deliverer.run_once()
                self.assertEqual(self.store.callbacks(self.tid)[-1]["status"], "failed")
                self.assertEqual(len(self.alerts), 1)
        self.assertEqual(self.receiver.requests, [])

    def test_the_engine_path_never_touches_the_network(self):
        post = MagicMock()
        callbacks.Deliverer(self.store, self.cfg, post=post)
        self.finish()  # set_state only queues
        post.assert_not_called()


class ApiSecretTests(unittest.TestCase):
    def test_secret_is_validated_and_never_in_a_repr(self):
        c = client(callback_secret=SECRET)
        self.assertNotIn(SECRET, repr(c))
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "m.json"
            base = {"contacts": [{"id": "local", "name": "L", "tier": "local", "provider": None, "modes": ["direct"]}],
                    "password_scrypt": "a:b"}
            entry = {"name": "ancilla", "token_sha256": sha(TOKEN), "contacts": ["local"], "repos": ["y/*"]}
            for bad in ("short", 5, "x" * 31, "has space" + "x" * 30):
                path.write_text(json.dumps({**base, "api_clients": [{**entry, "callback_secret": bad}]}))
                with self.assertRaises(config.ConfigError):
                    config.load(path)
            path.write_text(json.dumps({**base, "api_clients": [{**entry, "callback_secret": SECRET}]}))
            self.assertEqual(config.load(path).api_clients[0].callback_secret, SECRET)

    def test_cli_mints_the_secret_once_and_rotates_on_request(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "m.json"
            path.write_text(json.dumps({"contacts": [{"id": "local", "name": "L", "tier": "local", "provider": None,
                                                      "modes": ["direct"]}], "password_scrypt": "a:b"}))

            def run(*argv):
                out = io.StringIO()
                with redirect_stdout(out):
                    apitoken.main(list(argv), path=path)
                return out.getvalue()

            first = run("ancilla", "--contact", "local", "--repo", "y/*")
            secret = config.load(path).api_clients[0].callback_secret
            self.assertIn(secret, first)
            again = run("ancilla")
            self.assertNotIn("callback secret", again)
            self.assertEqual(config.load(path).api_clients[0].callback_secret, secret)
            rotated = run("ancilla", "--rotate-secret")
            new = config.load(path).api_clients[0].callback_secret
            self.assertNotEqual(new, secret)
            self.assertIn(new, rotated)

    def test_a_callback_needs_a_client_secret(self):
        with tempfile.TemporaryDirectory() as d, patch.object(broker_client, "SOCKET", Path(d) / "none.sock"):
            store = Store(Path(d) / "m.db")
            cfg = Config((Contact("local", "Local", "local", None, ("direct",)),), (), "x:y", 2,
                         api_clients=(client(callback_secret="", callback_hosts=("h",)),))
            app = server.App(cfg, store, MagicMock(), wake=threading.Event(), ui_dir=None)
            body = {"contact": "local", "repo": "yalt/lab", "instruction": "x", "callback_url": "http://h/hook"}
            status, _, payload = app.handle("POST", "/api/v1/jobs", {"Content-Type": "application/json",
                                                                     "Authorization": f"Bearer {TOKEN}"},
                                            json.dumps(body).encode())
            self.assertEqual(status, 400)
            self.assertIn("callback secret", json.loads(payload)["error"])


if __name__ == "__main__":
    unittest.main()
