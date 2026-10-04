"""Messenger HTTP API, tested through App.handle without sockets."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import view_registry
from messenger import config, server
from messenger.config import Config, Contact
from messenger.store import Store


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "m.db")
        self.cfg = Config((Contact("local", "Local", "local", None, ("tickets", "direct")),
                           Contact("frontier", "Frontier", "frontier", None, ("tickets",))),
                          ("o/r",), config.hash_password("pw"), 2)
        self.engine = MagicMock()
        self.engine.post_message.return_value = "delivered"
        self.wake = threading.Event()
        self.app = server.App(self.cfg, self.store, self.engine, wake=self.wake, ui_dir=None)
        status, headers, _ = self.call("POST", "/login", {"password": "pw"}, auth=False)
        self.assertEqual(status, 200)
        self.cookie = headers["Set-Cookie"].split(";")[0]

    def tearDown(self):
        self.dir.cleanup()

    def call(self, method, path, body=None, auth=True):
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["Cookie"] = self.cookie
        raw = json.dumps(body).encode() if body is not None else b""
        status, out_headers, payload = self.app.handle(method, path, headers, raw)
        return status, out_headers, payload

    def json(self, method, path, body=None):
        status, _, payload = self.call(method, path, body)
        return status, json.loads(payload or b"null")

    def test_login_required_and_cookie_is_strict(self):
        status, _, _ = self.call("GET", "/api/contacts", auth=False)
        self.assertEqual(status, 401)
        bad, _, _ = self.call("POST", "/login", {"password": "nope"}, auth=False)
        self.assertEqual(bad, 401)
        _, headers, _ = self.call("POST", "/login", {"password": "pw"}, auth=False)
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])

    def test_a_non_string_password_is_a_wrong_password(self):
        for password in (123, ["pw"], {"pw": 1}, True):
            with self.subTest(password=password), patch("time.sleep"):
                status, _, _ = self.call("POST", "/login", {"password": password}, auth=False)
                self.assertEqual(status, 401)

    def test_contacts_listing(self):
        status, body = self.json("GET", "/api/contacts")
        self.assertEqual(status, 200)
        self.assertEqual([c["id"] for c in body], ["local", "frontier"])

    def test_create_direct_thread_wakes_engine(self):
        status, body = self.json("POST", "/api/contacts/local/threads", {"repo": "o/r", "instruction": "do X"})
        self.assertEqual(status, 201)
        self.assertEqual(body["state"], "queued")
        self.assertTrue(self.wake.is_set())

    def test_empty_repo_creates_a_new_repo_thread(self):
        for body in ({"repo": "", "instruction": "make a calculator"}, {"instruction": "make a calculator"}):
            with self.subTest(body=body):
                status, thread = self.json("POST", "/api/contacts/local/threads", body)
                self.assertEqual(status, 201)
                self.assertEqual((thread["repo"], thread["repo_created"]), ("", False))

    def test_any_writable_repo_is_accepted(self):
        status, _ = self.json("POST", "/api/contacts/local/threads",
                              {"repo": "someone/else", "instruction": "x"})
        self.assertEqual(status, 201)

    def test_unwritable_repo_is_refused(self):
        app = server.App(self.cfg, self.store, self.engine, wake=self.wake, ui_dir=None,
                         can_write=lambda repo: False)
        app.sessions = self.app.sessions
        status, _, body = app.handle("POST", "/api/contacts/local/threads",
                                     {"Cookie": self.cookie, "Content-Type": "application/json"},
                                     json.dumps({"repo": "o/r", "instruction": "x"}).encode())
        self.assertEqual(status, 403)
        self.assertIn("cannot write to o/r", json.loads(body)["error"])

    def test_malformed_repo_is_400(self):
        self.assertEqual(self.json("POST", "/api/contacts/local/threads",
                                   {"repo": "not a repo", "instruction": "x"})[0], 400)

    def test_non_string_repo_is_400_not_a_new_repository(self):
        for repo in (None, 0, False, [], {}, 7, ["o/r"]):
            with self.subTest(repo=repo):
                status, body = self.json("POST", "/api/contacts/local/threads",
                                         {"repo": repo, "instruction": "x"})
                self.assertEqual(status, 400)
                self.assertIn("repository", body["error"])
        self.assertEqual(self.store.open_direct(), [])

    def test_non_string_instruction_is_400(self):
        for instruction in (None, 7, True, ["do X"], {"text": "do X"}):
            with self.subTest(instruction=instruction):
                status, body = self.json("POST", "/api/contacts/local/threads",
                                         {"repo": "o/r", "instruction": instruction})
                self.assertEqual(status, 400)
                self.assertIn("instruction", body["error"])
        self.assertEqual(self.store.open_direct(), [])

    def test_create_rejects_bad_requests(self):
        cases = [("/api/contacts/frontier/threads", {"repo": "o/r", "instruction": "x"}, 403),
                 ("/api/contacts/local/threads", {"repo": "o/r", "instruction": ""}, 400),
                 ("/api/contacts/nobody/threads", {"repo": "o/r", "instruction": "x"}, 404)]
        for path, body, expected in cases:
            with self.subTest(path=path, body=body):
                self.assertEqual(self.json("POST", path, body)[0], expected)

    def test_repo_without_write_access_is_rejected(self):
        app = server.App(self.cfg, self.store, self.engine, wake=self.wake, ui_dir=None,
                         can_write=lambda repo: False)
        app.sessions = self.app.sessions
        status, _, _ = app.handle("POST", "/api/contacts/local/threads", {"Cookie": self.cookie, "Content-Type": "application/json"},
                                  json.dumps({"repo": "o/r", "instruction": "x"}).encode())
        self.assertEqual(status, 403)

    def test_thread_json_never_leaks_worker_secrets(self):
        tid = self.store.create_direct("local", "o/r", "x")
        aid = self.store.new_attempt(tid, "b", "/w", "local")
        self.store.update_attempt(aid, container="fleet-direct-a", endpoint="http://127.0.0.1:5", key="SECRETKEY")
        _, body = self.json("GET", f"/api/threads/{tid}")
        _, listing = self.json("GET", "/api/contacts/local/threads")
        for text in (json.dumps(body), json.dumps(listing)):
            self.assertNotIn("SECRETKEY", text)
            self.assertNotIn("127.0.0.1:5", text)
            self.assertNotIn("fleet-direct-a", text)

    def test_thread_messages_say_whether_they_were_delivered(self):
        tid = self.store.create_direct("local", "o/r", "x")
        aid = self.store.new_attempt(tid, "b", "/w", "local")
        sent = self.store.add_message(tid, "use pytest")
        self.store.mark_delivered(sent, aid)
        self.store.add_message(tid, "and docs")
        _, body = self.json("GET", f"/api/threads/{tid}")
        self.assertEqual([(m["text"], m["delivered"]) for m in body["messages"]],
                         [("use pytest", True), ("and docs", False)])
        self.assertTrue(all(set(m) == {"text", "created_at", "delivered"} for m in body["messages"]))

    def test_thread_json_includes_current_bead_plan_and_event_sequence(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.store.set_plan(tid, 0, [
            {"title": "Core", "description": "core", "acceptance": "passes"},
            {"title": "UI", "description": "ui", "acceptance": "renders"},
        ], "claude")
        self.store.set_state(tid, "running", bead_seq=2)
        self.store.add_events(tid, [{"id": "e1"}], bead_seq=1)
        _, body = self.json("GET", f"/api/threads/{tid}")
        self.assertEqual((body["planner"], body["bead_seq"]), ("claude", 2))
        self.assertEqual(body["beads"], [
            {"seq": 1, "title": "Core", "state": "pending", "note": ""},
            {"seq": 2, "title": "UI", "state": "pending", "note": ""},
        ])
        _, events = self.json("GET", f"/api/threads/{tid}/events")
        self.assertEqual(events["items"][0]["bead_seq"], 1)

    def test_thread_json_includes_historical_plans_and_event_series(self):
        tid = self.store.create_direct("local", "o/r", "x")
        for series, title in ((0, "First pass"), (1, "Follow-up pass")):
            self.store.set_plan(tid, series, [
                {"title": title, "description": "work", "acceptance": "done"},
            ], "local")
        self.store.set_state(tid, "running", followups=0, bead_seq=1)
        self.store.add_events(tid, [{"id": "series-one"}], bead_seq=1)
        self.store.set_state(tid, "running", followups=1, bead_seq=1)
        self.store.add_events(tid, [{"id": "series-two"}], bead_seq=1, series=1)
        _, body = self.json("GET", f"/api/threads/{tid}")
        self.assertEqual([(p["series"], p["beads"][0]["title"]) for p in body["bead_plans"]],
                         [(0, "First pass"), (1, "Follow-up pass")])
        self.assertEqual(body["beads"][0]["title"], "Follow-up pass")
        _, events = self.json("GET", f"/api/threads/{tid}/events")
        self.assertEqual([(e["event"]["id"], e["series"]) for e in events["items"]],
                         [("series-one", 0), ("series-two", 1)])

    def test_ticket_threads_are_readonly(self):
        self.store.upsert_ticket("t-w", contact_tier="local", repo="o/r", title="T", issue=1,
                                 container="fleet-worker-w", started_at="s", stopped_at=None)
        self.engine.post_message.side_effect = PermissionError("read-only")
        status, body = self.json("GET", "/api/threads/t-w")
        self.assertTrue(body["readonly"])
        self.assertEqual(body["issue"], 1)
        self.assertEqual(self.json("POST", "/api/threads/t-w/messages", {"text": "hi"})[0], 403)

    def test_events_paging(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.store.add_events(tid, [{"id": "a"}, {"id": "b"}])
        _, body = self.json("GET", f"/api/threads/{tid}/events")
        self.assertEqual([i["event"]["id"] for i in body["items"]], ["a", "b"])
        _, more = self.json("GET", f"/api/threads/{tid}/events?after={body['next']}")
        self.assertEqual(more["items"], [])

    def test_user_events_say_whether_the_owner_wrote_them(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.store.add_message(tid, "use pytest")
        user = lambda i, t: {"id": i, "kind": "MessageEvent",
                             "llm_message": {"role": "user", "content": [{"type": "text", "text": t}]}}
        self.store.add_events(tid, [
            user("echo", " use pytest\n"),
            user("prompt", "Plan the work for this task"),
            {"id": "reply", "kind": "MessageEvent",
             "llm_message": {"role": "assistant", "content": "use pytest"}},
            {"id": "act", "kind": "ActionEvent"},
        ])
        _, body = self.json("GET", f"/api/threads/{tid}/events")
        self.assertEqual([(i["event"]["id"], i.get("origin")) for i in body["items"]],
                         [("echo", "owner"), ("prompt", "controller"), ("reply", None), ("act", None)])

    def test_message_and_retry_route_to_engine(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.assertEqual(self.json("POST", f"/api/threads/{tid}/messages", {"text": "hi"})[0], 202)
        self.engine.post_message.assert_called_once_with(tid, "hi")
        self.assertEqual(self.json("POST", f"/api/threads/{tid}/retry")[0], 202)
        self.engine.retry.assert_called_once_with(tid)

    def test_message_returns_engine_result(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.engine.post_message.return_value = "queued"
        status, body = self.json("POST", f"/api/threads/{tid}/messages", {"text": "hi"})
        self.assertEqual((status, body), (202, {"ok": True, "result": "queued"}))

    def test_message_validation_error_is_400(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.engine.post_message.side_effect = ValueError("empty")
        self.assertEqual(self.json("POST", f"/api/threads/{tid}/messages", {"text": ""})[0], 400)

    def test_unknown_thread_is_404_for_messages_and_retry(self):
        self.assertEqual(self.json("POST", "/api/threads/nope/messages", {"text": "hi"})[0], 404)
        self.assertEqual(self.json("POST", "/api/threads/nope/retry")[0], 404)
        self.engine.post_message.assert_not_called()
        self.engine.retry.assert_not_called()

    def test_static_path_traversal_does_not_escape(self):
        ui = Path(self.dir.name) / "ui"
        ui.mkdir()
        (ui / "index.html").write_bytes(b"<html>INDEX</html>")
        (Path(self.dir.name) / "secret.txt").write_bytes(b"TOPSECRET")
        app = server.App(self.cfg, self.store, self.engine, wake=self.wake, ui_dir=ui)
        for path in ("/../../etc/passwd", "/../secret.txt", "/%2e%2e/secret.txt"):
            with self.subTest(path=path):
                status, _, payload = app.handle("GET", path, {}, b"")
                self.assertIn(status, (200, 404))
                self.assertNotIn(b"TOPSECRET", payload)
                self.assertNotIn(b"root:", payload)
                if status == 200:
                    self.assertEqual(payload, b"<html>INDEX</html>")

    def test_overlong_instruction_is_400(self):
        status, _ = self.json("POST", "/api/contacts/local/threads", {"repo": "o/r", "instruction": "x" * 8001})
        self.assertEqual(status, 400)

    # -- hardening
    def test_body_length_validation(self):
        self.assertEqual(server.body_length({}), 0)
        self.assertEqual(server.body_length({"Content-Length": "12"}), 12)
        self.assertEqual(server.body_length({"Content-Length": str(server.MAX_BODY)}), server.MAX_BODY)
        for value, status in (("abc", 400), ("-1", 400), (str(server.MAX_BODY + 1), 413)):
            with self.subTest(value=value):
                with self.assertRaises(server.RequestError) as ctx:
                    server.body_length({"Content-Length": value})
                self.assertEqual(ctx.exception.status, status)

    def test_post_requires_json_content_type(self):
        tid = self.store.create_direct("local", "o/r", "x")
        raw = json.dumps({"text": "hi"}).encode()
        status, _, _ = self.app.handle("POST", f"/api/threads/{tid}/messages",
                                       {"Cookie": self.cookie, "Content-Type": "text/plain"}, raw)
        self.assertEqual(status, 415)
        status, _, _ = self.app.handle("POST", f"/api/threads/{tid}/messages", {"Cookie": self.cookie}, raw)
        self.assertEqual(status, 415)
        status, _, _ = self.app.handle("POST", f"/api/threads/{tid}/messages",
                                       {"Cookie": self.cookie, "Content-Type": "application/json; charset=utf-8"}, raw)
        self.assertEqual(status, 202)

    def test_cross_origin_post_is_refused(self):
        tid = self.store.create_direct("local", "o/r", "x")
        raw = json.dumps({"text": "hi"}).encode()
        base = {"Cookie": self.cookie, "Content-Type": "application/json", "Host": "dev:8800"}
        status, _, _ = self.app.handle("POST", f"/api/threads/{tid}/messages",
                                       {**base, "Origin": "http://dev:9999"}, raw)
        self.assertEqual(status, 403)
        status, _, _ = self.app.handle("POST", f"/api/threads/{tid}/messages",
                                       {**base, "Origin": "http://dev:8800"}, raw)
        self.assertEqual(status, 202)
        status, _, _ = self.app.handle("POST", "/login", {"Origin": "http://evil:1", "Host": "dev:8800"},
                                       json.dumps({"password": "pw"}).encode())
        self.assertEqual(status, 403)

    def test_login_checks_are_serialized(self):
        active, peak = [0], [0]
        guard = threading.Lock()

        def slow_check(stored, password):
            with guard:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.2)
            with guard:
                active[0] -= 1
            return False

        with patch.object(config, "check_password", slow_check), patch.object(server.time, "sleep", lambda s: None):
            threads = [threading.Thread(target=self.call, args=("POST", "/login", {"password": "x"}, False))
                       for _ in range(3)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(peak[0], 1)


class AlertTests(unittest.TestCase):
    """Controller alerts (fleet/view_registry) are shown and dismissed through the API."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        env = patch.dict(os.environ, {"FLEET_VIEW_REGISTRY": str(Path(self.dir.name) / "view" / "registry.json")})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "m.db")
        cfg = Config((Contact("local", "Local", "local", None, ("tickets", "direct")),
                      Contact("frontier", "Frontier", "frontier", None, ("tickets",))),
                     ("o/r",), config.hash_password("pw"), 2)
        self.app = server.App(cfg, self.store, MagicMock(), wake=threading.Event(), ui_dir=None)
        _, headers, _ = self.app.handle("POST", "/login", {"Content-Type": "application/json"},
                                        json.dumps({"password": "pw"}).encode())
        self.cookie = headers["Set-Cookie"].split(";")[0]

    def json(self, method, path, body=None, headers=None, auth=True):
        base = {"Content-Type": "application/json", **({"Cookie": self.cookie} if auth else {}), **(headers or {})}
        status, _, payload = self.app.handle(method, path, base, json.dumps(body).encode() if body is not None else b"")
        return status, json.loads(payload or b"null")

    def test_alerts_require_login(self):
        self.assertEqual(self.json("GET", "/api/alerts", auth=False)[0], 401)
        self.assertEqual(self.json("POST", "/api/alerts/dismiss", {"all": True}, auth=False)[0], 401)

    def test_no_alert_file_is_an_empty_list(self):
        self.assertEqual(self.json("GET", "/api/alerts"), (200, []))

    def test_alerts_newest_first_and_linked_to_their_ticket_thread(self):
        self.store.upsert_ticket("t-fleet-1", contact_tier="frontier", repo="o/r", title="T", issue=12,
                                 container="fleet-1", started_at="2026-10-01T09:00:00Z", stopped_at=None)
        view_registry.record_alert("Could not publish o/r#12: push rejected", at="2026-10-01T10:00:00+00:00")
        view_registry.record_alert("Could not publish o/other#3: boom", at="2026-10-01T10:05:00+00:00")
        view_registry.record_alert("Watchdog could not publish to Gitea", at="2026-10-01T10:10:00+00:00")
        status, body = self.json("GET", "/api/alerts")
        self.assertEqual(status, 200)
        self.assertEqual([a["time"] for a in body],
                         ["2026-10-01T10:10:00+00:00", "2026-10-01T10:05:00+00:00", "2026-10-01T10:00:00+00:00"])
        self.assertEqual(body[0], {"text": "Watchdog could not publish to Gitea", "time": "2026-10-01T10:10:00+00:00",
                                   "repo": None, "issue": None, "thread": None, "contact": None})
        self.assertEqual((body[1]["repo"], body[1]["issue"], body[1]["thread"]), ("o/other", 3, None))
        self.assertEqual((body[2]["repo"], body[2]["issue"], body[2]["thread"], body[2]["contact"]),
                         ("o/r", 12, "t-fleet-1", "frontier"))

    def test_dismiss_one_alert_then_all(self):
        view_registry.record_alert("first", at="2026-10-01T10:00:00+00:00")
        view_registry.record_alert("second", at="2026-10-01T10:01:00+00:00")
        view_registry.record_alert("third", at="2026-10-01T10:02:00+00:00")
        status, _ = self.json("POST", "/api/alerts/dismiss", {"text": "second", "time": "2026-10-01T10:01:00+00:00"})
        self.assertEqual(status, 200)
        self.assertEqual([a["text"] for a in self.json("GET", "/api/alerts")[1]], ["third", "first"])
        self.assertEqual(self.json("POST", "/api/alerts/dismiss",
                                   {"text": "second", "time": "2026-10-01T10:01:00+00:00"})[0], 404)
        self.assertEqual(self.json("POST", "/api/alerts/dismiss", {"all": True})[0], 200)
        self.assertEqual(self.json("GET", "/api/alerts"), (200, []))

    def test_dismiss_validates_its_body(self):
        for body in ({}, {"text": 1, "time": "x"}, {"text": "x"}, ["all"], {"all": "yes"}):
            with self.subTest(body=body):
                self.assertEqual(self.json("POST", "/api/alerts/dismiss", body)[0], 400)

    def test_dismiss_is_csrf_guarded(self):
        view_registry.record_alert("kept", at="2026-10-01T10:00:00+00:00")
        status, _ = self.json("POST", "/api/alerts/dismiss", {"all": True},
                              headers={"Origin": "http://evil:1", "Host": "dev:8800"})
        self.assertEqual(status, 403)
        status, _, _ = self.app.handle("POST", "/api/alerts/dismiss", {"Cookie": self.cookie, "Content-Type": "text/plain"},
                                       b'{"all": true}')
        self.assertEqual(status, 415)
        self.assertEqual(len(self.json("GET", "/api/alerts")[1]), 1)


class StreamTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "m.db")
        cfg = Config((Contact("local", "Local", "local", None, ("tickets", "direct")),),
                     ("o/r",), config.hash_password("pw"), 2)
        self.app = server.App(cfg, self.store, MagicMock(), wake=threading.Event(), ui_dir=None)
        self.tid = self.store.create_direct("local", "o/r", "x")

    def tearDown(self):
        self.dir.cleanup()

    def run_stream(self, passes, before=None, clock=None):
        frames, count = [], [0]

        def alive():
            count[0] += 1
            return count[0] <= passes

        def sleep(_):
            if before:
                before(count[0])

        with patch.object(server.time, "sleep", sleep):
            if clock:
                with patch.object(server.time, "monotonic", clock):
                    self.app.stream(self.tid, 0, frames.append, alive)
            else:
                self.app.stream(self.tid, 0, frames.append, alive)
        return frames

    def test_event_frame_for_new_event(self):
        self.store.add_events(self.tid, [{"id": "a"}])
        frames = [f for f in self.run_stream(1) if f and f["type"] == "event"]
        self.assertEqual(frames[0]["type"], "event")
        self.assertEqual(frames[0]["event"], {"id": "a"})

    def test_thread_frame_after_state_change(self):
        def change(n):
            if n == 1:
                self.store.set_state(self.tid, "running")

        frames = self.run_stream(2, before=change)
        threads = [f for f in frames if f and f["type"] == "thread"]
        self.assertEqual([f["thread"]["state"] for f in threads], ["queued", "running"])
        self.assertNotIn("container", threads[-1]["thread"])

    def test_stream_reconnect_sends_current_thread_state(self):
        self.store.set_state(self.tid, "stalled", reason="worker exited")
        frames = self.run_stream(1)
        threads = [f for f in frames if f and f["type"] == "thread"]
        self.assertEqual(len(threads), 1)
        self.assertEqual(threads[0]["thread"]["state"], "stalled")
        self.assertEqual(threads[0]["thread"]["reason"], "worker exited")

    def test_thread_frame_carries_messages_and_their_delivery(self):
        mid = self.store.add_message(self.tid, "use pytest")
        aid = self.store.new_attempt(self.tid, "b", "/w", "local")

        def deliver(n):
            if n == 1:
                self.store.mark_delivered(mid, aid)

        frames = self.run_stream(2, before=deliver)
        threads = [f for f in frames if f and f["type"] == "thread"]
        self.assertEqual(len(threads), 2)
        self.assertEqual(threads[-1]["thread"]["messages"][0]["delivered"], True)
        self.assertNotIn("attempt_id", json.dumps(threads[-1]))

    def test_keepalive_opens_the_stream_then_repeats_well_inside_firefox_idle_limit(self):
        # Firefox closes an EventSource for good after roughly 15 s without a
        # byte, so the first keepalive goes out at once and then every few seconds.
        self.assertEqual([f for f in self.run_stream(1, clock=lambda: 0) if f is None], [None])
        ticks = iter([0, server.KEEPALIVE_SECONDS + 1, server.KEEPALIVE_SECONDS + 1])
        self.assertEqual([f for f in self.run_stream(1, clock=lambda: next(ticks)) if f is None], [None, None])
        self.assertLess(server.KEEPALIVE_SECONDS, 10)


if __name__ == "__main__":
    unittest.main()
