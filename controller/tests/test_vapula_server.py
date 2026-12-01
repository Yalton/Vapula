"""Vapula HTTP API, tested through App.handle without sockets."""

from __future__ import annotations

import http.client
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import broker_client, server_beads, view_registry
from vapula import capacity, config, server, tickets
from vapula.config import Config, Contact
from vapula.store import Store


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        no_broker = patch.object(broker_client, "SOCKET", Path(self.dir.name) / "no-broker.sock")
        no_broker.start()
        self.addCleanup(no_broker.stop)
        self.store = Store(Path(self.dir.name) / "m.db")
        self.cfg = Config((Contact("local", "Local", "local", None, ("tickets", "direct")),
                           Contact("frontier", "Frontier", "frontier", None, ("tickets",))),
                          ("o/r",), config.hash_password("pw"))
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

    def test_the_track_record_is_read_with_the_owner_session(self):
        self.assertEqual(self.call("GET", "/api/track-record", auth=False)[0], 401)
        self.store.note_fleet_pull("o/r", 4, source="vapula-team", risk="high", tier="frontier",
                                   model="opus", fleet_sha="s")
        self.store.settle_fleet_pull({"repo": "o/r", "number": 4, "merged": True, "owner_commits": True})
        status, body = self.json("GET", "/api/track-record")
        self.assertEqual(status, 200)
        self.assertEqual((body["settled"], body["by_risk"][0]["key"], body["by_risk"][0]["merged_owner_commits"]),
                         (1, "high", 1))

    def test_login_required_and_cookie_is_strict(self):
        status, _, _ = self.call("GET", "/api/contacts", auth=False)
        self.assertEqual(status, 401)
        bad, _, _ = self.call("POST", "/login", {"password": "nope"}, auth=False)
        self.assertEqual(bad, 401)
        _, headers, _ = self.call("POST", "/login", {"password": "pw"}, auth=False)
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])
        self.assertNotIn("Secure", headers["Set-Cookie"])

    def test_https_proxy_requires_expected_host_and_scheme_and_sets_secure_cookie(self):
        app = server.App(self.cfg, self.store, self.engine, wake=self.wake, ui_dir=None,
                         exposure="proxy", public_origin="https://vapula.example.test")
        body = json.dumps({"password": "pw"}).encode()
        good = {"Host": "vapula.example.test", "X-Forwarded-Proto": "https",
                "Origin": "https://vapula.example.test"}
        status, headers, _ = app.handle("POST", "/login", good, body)
        self.assertEqual(status, 200)
        self.assertIn("; Secure", headers["Set-Cookie"])
        for change in ({"Host": "evil.example.test"}, {"X-Forwarded-Proto": "http"},
                       {"Origin": "http://vapula.example.test"},
                       {"Origin": "https://vapula.example.test:443"}):
            with self.subTest(change=change):
                status, _, _ = app.handle("POST", "/login", {**good, **change}, body)
                self.assertEqual(status, 403)

    def test_proxy_origin_uses_browser_normalized_host_and_default_port(self):
        body = json.dumps({"password": "pw"}).encode()
        headers = {"Host": "vapula.example.test", "X-Forwarded-Proto": "https",
                   "Origin": "https://vapula.example.test"}
        for configured in ("https://Vapula.Example.Test", "https://vapula.example.test:443"):
            with self.subTest(configured=configured):
                app = server.App(self.cfg, self.store, self.engine, wake=self.wake, ui_dir=None,
                                 exposure="proxy", public_origin=configured)
                self.assertEqual(app.handle("POST", "/login", headers, body)[0], 200)

    def test_local_origin_requires_http_scheme(self):
        body = json.dumps({"password": "pw"}).encode()
        status, _, _ = self.app.handle("POST", "/login",
                                       {"Host": "localhost:8800", "Origin": "https://localhost:8800"}, body)
        self.assertEqual(status, 403)

    def test_local_and_proxy_profiles_refuse_non_loopback_bind(self):
        for exposure, origin in (("local", ""), ("proxy", "https://vapula.example.test")):
            with self.subTest(exposure=exposure):
                app = server.App(self.cfg, self.store, self.engine, wake=self.wake, ui_dir=None,
                                 exposure=exposure, public_origin=origin)
                with self.assertRaisesRegex(ValueError, "bind loopback"):
                    server.serve(app, "0.0.0.0", 0)

    def test_header_names_are_case_insensitive(self):
        # Playwright's page.request and HTTP/2 proxies send lowercase header names.
        value = self.cookie.split("=", 1)[1]
        for name in ("cookie", "COOKIE", "Cookie"):
            with self.subTest(name=name):
                status, _, _ = self.app.handle("GET", "/api/contacts", {name: self.cookie}, b"")
                self.assertEqual(status, 200)
                self.assertTrue(self.app.authed({name: f"{server.COOKIE}={value}"}))
        status, _, _ = self.app.handle("POST", "/api/alerts/dismiss",
                                       {"cookie": self.cookie, "content-type": "application/json"}, b"{}")
        self.assertNotIn(status, (401, 415))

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

    def test_a_direct_thread_takes_a_usage_gate_override_at_submit_and_later(self):
        status, body = self.json("POST", "/api/contacts/local/threads",
                                 {"repo": "o/r", "instruction": "do X", "past_usage_gate": "on"})
        self.assertEqual(status, 201)
        self.assertEqual(body["past_usage_gate"], "on")
        tid = body["id"]
        self.assertEqual(self.store.thread(tid)["past_gate"], "on")
        status, body = self.json("GET", f"/api/threads/{tid}")
        self.assertEqual((body["past_usage_gate"], body["agent_past_usage_gate"]), ("on", False))
        self.wake.clear()
        status, body = self.json("PUT", f"/api/threads/{tid}/usage-gate", {"past_usage_gate": "off"})
        self.assertEqual((status, body["past_usage_gate"]), (200, "off"))
        self.assertEqual(self.store.thread(tid)["past_gate"], "off")
        self.assertTrue(self.wake.is_set())
        status, body = self.json("POST", "/api/contacts/local/threads", {"repo": "o/r", "instruction": "do X"})
        self.assertEqual(body["past_usage_gate"], "inherit")

    def test_the_owner_submits_a_goal_job_that_keeps_the_usage_gate(self):
        goal = {"stop_command": "make check", "max_iterations": 3}
        status, body = self.json("POST", "/api/contacts/local/threads",
                                 {"repo": "o/r", "instruction": "do X", "goal": goal})
        self.assertEqual(status, 201, body)
        self.assertEqual((body["goal"]["command"], body["past_usage_gate"], body["goal_outcome"]),
                         ("make check", "off", ""))
        tid = body["id"]
        status, body = self.json("GET", f"/api/threads/{tid}")
        self.assertEqual((body["goal_iterations"], body["goal_tokens"]), ([], 0))
        status, body = self.json("PUT", f"/api/threads/{tid}/usage-gate", {"past_usage_gate": "on"})
        self.assertEqual((status, body["field"]), (400, "past_usage_gate"))
        for payload, field in (({"repo": "o/r", "goal": {"stop_command": "x"}, "past_usage_gate": "on"},
                                "past_usage_gate"),
                               ({"goal": {"stop_command": "x"}}, "repo"),
                               ({"repo": "o/r", "goal": {"metric_command": "x"}}, "target"),
                               ({"repo": "o/r", "goal": {"stop_command": "x", "keep": "worst"}}, "keep")):
            with self.subTest(payload=payload):
                status, body = self.json("POST", "/api/contacts/local/threads", {"instruction": "do X", **payload})
                self.assertEqual((status, body.get("field")), (400, field), body)

    def test_a_bad_usage_gate_override_is_refused(self):
        status, body = self.json("POST", "/api/contacts/local/threads",
                                 {"repo": "o/r", "instruction": "do X", "past_usage_gate": True})
        self.assertEqual((status, body["field"]), (400, "past_usage_gate"))
        self.assertEqual(self.store.open_direct(), [])
        tid = self.store.create_direct("local", "o/r", "x")
        status, body = self.json("PUT", f"/api/threads/{tid}/usage-gate", {"past_usage_gate": "maybe"})
        self.assertEqual(status, 400)
        status, _ = self.json("PUT", "/api/threads/d-missing/usage-gate", {"past_usage_gate": "on"})
        self.assertEqual(status, 404)
        team = self.store.create_team("o/r", "x", {"lead": "local", "builders": ["local"]}, ["o/r"])
        status, _ = self.json("PUT", f"/api/threads/{team}/usage-gate", {"past_usage_gate": "on"})
        self.assertEqual(status, 404)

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

    NEEDS_OWNER_NOTES = ("Fleet attempt 1 failed.\n\nThe agent found no safe assumption and needs the owner:\n"
                         "1. Postgres or SQLite?\n\nThe agent made no changes.\n\nAnswer in the bead (its "
                         "description or a note), then remove the human label to let the fleet try again.")

    def waiting_ticket(self, labels=("human", "fleet:ask")):
        self.engine.git.settings.return_value = {"beads": {"database": "watch"}}
        self.store.upsert_ticket("t-w", contact_tier="local", repo="o/r", title="w-1.1 Store", issue=None,
                                 container="fleet-worker-w", started_at="s", stopped_at="e")
        return [{"id": "w-1.1", "status": "open", "labels": list(labels), "notes": self.NEEDS_OWNER_NOTES}]

    def test_a_ticket_thread_for_a_bead_waiting_on_the_owner_shows_its_question(self):
        """vap-kwlc: the owner answers the agent's question on the bead's thread."""
        rows = self.waiting_ticket()
        with patch("vapula.server.server_beads.run_existing_json", return_value=rows):
            _, body = self.json("GET", "/api/threads/t-w")
        self.assertEqual(body["owner_question"], {"bead": "w-1.1",
                                                  "question": "1. Postgres or SQLite?\n\nThe agent made no changes."})
        self.assertTrue(body["readonly"])  # still no chat with the worker; only the answer box
        with patch("vapula.server.server_beads.run_existing_json", return_value=rows), \
                patch("vapula.server.server_beads.add_owner_answer") as answer:
            status, reply = self.json("POST", "/api/threads/t-w/messages", {"text": "SQLite."})
        self.assertEqual((status, reply), (202, {"ok": True, "result": "answered"}))
        answer.assert_called_once_with("watch", "w-1.1", "SQLite.", actor="vapula")
        self.engine.post_message.assert_not_called()

    def test_an_answer_asks_for_a_scan_and_a_refused_one_does_not(self):
        # vap-4l0m: the answered bead is ready to run again; the fleet looks now.
        rows = self.waiting_ticket()
        self.app.scan_trigger = MagicMock()
        for error, scans in ((ValueError("an answer must be 1-4000 characters"), 0), (None, 1)):
            with self.subTest(error=error), \
                    patch("vapula.server.server_beads.run_existing_json", return_value=rows), \
                    patch("vapula.server.server_beads.add_owner_answer", side_effect=error):
                self.app.project_beads.forget("watch")
                self.json("POST", "/api/threads/t-w/messages", {"text": "SQLite."})
                self.assertEqual(self.app.scan_trigger.request.call_count, scans)

    def test_an_answered_or_unknown_bead_leaves_the_ticket_thread_read_only(self):
        for rows in (self.waiting_ticket(labels=("fleet:ask",)), [], None):
            with self.subTest(rows=rows):
                self.engine.post_message.side_effect = PermissionError("read-only")
                self.app.project_beads.forget("watch")
                load = (patch("vapula.server.server_beads.run_existing_json", side_effect=RuntimeError("down"))
                        if rows is None else patch("vapula.server.server_beads.run_existing_json", return_value=rows))
                with load:
                    _, body = self.json("GET", "/api/threads/t-w")
                    status, _ = self.json("POST", "/api/threads/t-w/messages", {"text": "hi"})
                self.assertIsNone(body["owner_question"])
                self.assertEqual(status, 403)

    def test_a_refused_answer_reports_why(self):
        rows = self.waiting_ticket()
        for error, code in ((ValueError("an answer must be 1-4000 characters"), 400),
                            (server_beads.Unreachable("beads server down"), 502)):
            with self.subTest(code=code), \
                    patch("vapula.server.server_beads.run_existing_json", return_value=rows), \
                    patch("vapula.server.server_beads.add_owner_answer", side_effect=error):
                self.app.project_beads.forget("watch")
                self.assertEqual(self.json("POST", "/api/threads/t-w/messages", {"text": "x"})[0], code)

    def test_the_inbox_lists_every_thread_waiting_on_the_owner(self):
        """vap-7al4: chats and team jobs that need the owner, and beads whose agent asked."""
        rows = self.waiting_ticket()  # t-w: bead w-1.1 waits on the owner
        self.store.upsert_ticket("t-old", contact_tier="local", repo="o/r", title="w-1.1 Store", issue=None,
                                 container="fleet-worker-old", started_at="r", stopped_at="r")
        self.store.upsert_ticket("t-issue", contact_tier="local", repo="o/r", title="w-1.1 Store", issue=4,
                                 container="fleet-worker-i", started_at="s", stopped_at="e")
        asking = self.store.create_direct("local", "o/r", "build it")
        self.store.set_state(asking, "needs-you", "Which database?")
        self.store.set_state(self.store.create_direct("local", "o/r", "busy"), "running")
        with patch("vapula.server.server_beads.run_existing_json", return_value=rows):
            status, body = self.json("GET", "/api/inbox")
        self.assertEqual(status, 200)
        listed = {item["thread"]["id"]: item for item in body["items"]}
        # One row per bead: its newest run's thread (t-old was written last), never the issue run.
        self.assertEqual(set(listed), {asking, "t-old"})
        self.assertEqual((listed[asking]["why"], listed[asking]["bead"]), ("Which database?", None))
        self.assertEqual(listed["t-old"]["bead"], "w-1.1")
        self.assertIn("Postgres or SQLite?", listed["t-old"]["why"])
        self.assertEqual(self.call("GET", "/api/inbox", auth=False)[0], 401)

    def test_inbox_stalled_threads_can_be_dismissed_and_auto_expire(self):
        """vap-btmj: owner can dismiss stalled inbox items, re-stalling resurfaces them, and old stalled items expire."""
        stalled = self.store.create_direct("local", "o/r", "broken job")
        self.store.set_state(stalled, "stalled", "CI failed on pull request #3")
        old_stalled = self.store.create_direct("local", "o/r", "ancient failure")
        self.store.set_state(old_stalled, "stalled", "no CI checks reported")
        old_needs = self.store.create_direct("local", "o/r", "old question")
        self.store.set_state(old_needs, "needs-you", "Which option?")
        # Backdate old_stalled and old_needs by 10 days (past the 7-day stalled TTL).
        ancient = "2020-01-01T00:00:00+00:00"
        with self.store._connect() as db:
            db.execute("UPDATE threads SET updated_at = ? WHERE id IN (?, ?)", (ancient, old_stalled, old_needs))

        status, body = self.json("GET", "/api/inbox")
        self.assertEqual(status, 200)
        ids = {item["thread"]["id"] for item in body["items"]}
        self.assertIn(stalled, ids)
        self.assertIn(old_needs, ids)
        self.assertNotIn(old_stalled, ids)  # expired past 7-day stalled TTL

        # Dismissing removes the stalled thread from Inbox; unknown id returns 404.
        self.assertEqual(self.json("POST", "/api/threads/no-such-thread/dismiss")[0], 404)
        self.assertEqual(self.json("POST", f"/api/threads/{stalled}/dismiss"), (200, {"ok": True, "id": stalled}))
        ids = {item["thread"]["id"] for item in self.json("GET", "/api/inbox")[1]["items"]}
        self.assertNotIn(stalled, ids)

        # If the thread runs again and stalls anew, it reappears in Inbox.
        self.store.set_state(stalled, "running")
        self.store.set_state(stalled, "stalled", "failed again")
        ids = {item["thread"]["id"] for item in self.json("GET", "/api/inbox")[1]["items"]}
        self.assertIn(stalled, ids)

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

    def test_release_route_returns_the_released_thread(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.store.set_state(tid, "stalled", "worker failed")

        def release(thread_id):
            self.store.set_state(thread_id, "stopped", "Released to branch b", released_branch="b")
            return "b"

        self.engine.release.side_effect = release
        self.assertEqual(self.call("POST", f"/api/threads/{tid}/release", auth=False)[0], 401)
        status, body = self.json("POST", f"/api/threads/{tid}/release")
        self.assertEqual((status, body["state"], body["released_branch"]), (200, "stopped", "b"))
        self.engine.release.assert_called_once_with(tid)
        self.engine.release.side_effect = ValueError("this chat was already released to b")
        self.assertEqual(self.json("POST", f"/api/threads/{tid}/release"), (409, {"error": "this chat was already released to b"}))
        self.engine.release.side_effect = RuntimeError("push refused for SECRET")
        self.engine._clean.side_effect = lambda exc, limit=500: str(exc).replace("SECRET", "[redacted]")
        with patch("sys.stderr") as err:
            status, body = self.json("POST", f"/api/threads/{tid}/release")
        self.assertEqual(status, 503)
        self.assertNotIn("push refused", body["error"])
        logged = "".join(str(c.args[0]) for c in err.write.call_args_list)
        self.assertIn("[redacted]", logged)
        self.assertNotIn("SECRET", logged)
        self.assertEqual(self.json("POST", "/api/threads/nope/release")[0], 404)

    def test_a_released_chat_refuses_messages_and_retries_with_409(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.store.set_state(tid, "stopped", "Released to branch b", released_branch="b")
        self.engine.post_message.side_effect = PermissionError("this chat has finished: it was released to b")
        self.assertEqual(self.json("POST", f"/api/threads/{tid}/messages", {"text": "more"}),
                         (409, {"error": "this chat has finished: it was released to b"}))
        self.engine.retry.side_effect = ValueError("this chat has finished: it was released to b")
        self.assertEqual(self.json("POST", f"/api/threads/{tid}/retry")[0], 409)

    def test_handoff_route_moves_the_thread_to_the_chosen_agent(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.store.set_state(tid, "usage-wait", "waiting")
        self.engine.handoff.side_effect = lambda thread_id, contact: self.store.set_state(
            thread_id, "queued", "handed off", contact=contact)
        self.assertEqual(self.call("POST", f"/api/threads/{tid}/handoff", {"contact": "frontier"}, auth=False)[0], 401)
        for body in (None, {}, {"contact": ""}, {"contact": 3}, ["frontier"]):
            with self.subTest(body=body):
                self.assertEqual(self.json("POST", f"/api/threads/{tid}/handoff", body)[0], 400)
        self.engine.handoff.assert_not_called()
        status, body = self.json("POST", f"/api/threads/{tid}/handoff", {"contact": "frontier"})
        self.assertEqual((status, body["contact"], body["state"]), (200, "frontier", "queued"))
        self.engine.handoff.assert_called_once_with(tid, "frontier")
        self.assertTrue(self.wake.is_set())
        self.engine.handoff.side_effect = ValueError("Frontier cannot take direct tasks")
        self.assertEqual(self.json("POST", f"/api/threads/{tid}/handoff", {"contact": "frontier"})[0], 409)
        self.assertEqual(self.json("POST", "/api/threads/nope/handoff", {"contact": "frontier"})[0], 404)

    def test_stop_and_delete_routes_require_a_direct_chat(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.engine.stop.side_effect = ValueError("only direct chats can be stopped")
        self.assertEqual(self.json("POST", f"/api/threads/{tid}/stop")[0], 409)
        self.engine.stop.side_effect = None
        self.store.set_state(tid, "stopped")
        status, body = self.json("POST", f"/api/threads/{tid}/stop")
        self.assertEqual((status, body["state"]), (200, "stopped"))
        self.engine.stop.assert_called_with(tid)
        self.assertEqual(self.json("DELETE", f"/api/threads/{tid}")[0], 200)
        self.engine.delete.assert_called_once_with(tid)
        self.assertEqual(self.call("DELETE", f"/api/threads/{tid}", auth=False)[0], 401)

    def test_thread_detail_says_whether_it_can_be_deleted(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.assertFalse(self.json("GET", f"/api/threads/{tid}")[1]["deletable"])
        self.store.set_state(tid, "stopped")
        self.assertTrue(self.json("GET", f"/api/threads/{tid}")[1]["deletable"])
        self.store.upsert_ticket("t-fleet-a", contact_tier="local", repo="o/r", title="t", issue=1,
                                 container="fleet-a", started_at="2026-10-14T13:50:00+00:00", stopped_at=None)
        self.assertFalse(self.json("GET", "/api/threads/t-fleet-a")[1]["deletable"])
        self.store.upsert_ticket("t-fleet-a", contact_tier="local", repo="o/r", title="t", issue=1,
                                 container="fleet-a", started_at="2026-10-14T13:50:00+00:00",
                                 stopped_at="2026-10-14T14:00:00+00:00")
        self.assertTrue(self.json("GET", "/api/threads/t-fleet-a")[1]["deletable"])
        team = self.store.create_team("o/r", "build", {"lead": "local"}, ["o/r"])
        self.assertFalse(self.json("GET", f"/api/threads/{team}")[1]["deletable"])
        self.store.set_state(team, "merged")
        self.assertTrue(self.json("GET", f"/api/threads/{team}")[1]["deletable"])

    def test_a_delete_that_loses_a_race_to_another_delete_is_not_found(self):
        # Queued duplicate deletes find the thread already gone inside the engine.
        tid = self.store.create_direct("local", "o/r", "x")
        self.engine.delete.side_effect = KeyError(tid)
        status, body = self.json("DELETE", f"/api/threads/{tid}")
        self.assertEqual((status, body["error"]), (404, "no such thread"))

    def test_stop_and_delete_unknown_threads_are_not_found(self):
        self.assertEqual(self.json("POST", "/api/threads/nope/stop")[0], 404)
        self.assertEqual(self.json("DELETE", "/api/threads/nope")[0], 404)

    def test_owner_can_stop_team_job_but_cannot_resume_it(self):
        tid = self.store.create_team("o/r", "build", {"lead": "local"}, ["o/r"])
        self.engine.stop.side_effect = lambda thread_id: self.store.set_state(thread_id, "stopped")
        status, body = self.json("POST", f"/api/threads/{tid}/stop")
        self.assertEqual((status, body["state"]), (200, "stopped"))
        self.assertEqual(self.call("POST", f"/api/threads/{tid}/stop", auth=False)[0], 401)
        self.assertEqual(self.json("POST", f"/api/threads/{tid}/stop")[0], 200)
        self.assertEqual(self.json("POST", f"/api/threads/{tid}/retry")[0], 409)
        self.assertEqual(self.json("POST", f"/api/threads/{tid}/messages", {"text": "continue"})[0], 409)
        self.assertEqual(self.json("PUT", f"/api/threads/{tid}/team", {})[0], 409)
        self.engine.delete.side_effect = ValueError("the team job is still winding down")
        status, body = self.json("DELETE", f"/api/threads/{tid}")
        self.assertEqual((status, body["error"]), (409, "the team job is still winding down"))
        self.engine.delete.side_effect = OSError("busy")
        status, body = self.json("DELETE", f"/api/threads/{tid}")
        self.assertEqual(status, 503)
        self.assertIn("Retry Delete", body["error"])

    def test_team_stop_cleanup_failure_remains_retryable(self):
        tid = self.store.create_team("o/r", "build", {"lead": "local"}, ["o/r"])
        def fail_once(thread_id):
            self.store.set_state(thread_id, "stopping")
            raise RuntimeError("Docker unavailable")
        self.engine.stop.side_effect = fail_once
        status, body = self.json("POST", f"/api/threads/{tid}/stop")
        self.assertEqual(status, 503)
        self.assertIn("Retry Stop", body["error"])
        self.assertEqual(self.store.thread(tid)["state"], "stopping")
        self.engine.stop.side_effect = lambda thread_id: self.store.set_state(thread_id, "stopped")
        self.assertEqual(self.json("POST", f"/api/threads/{tid}/stop")[0], 200)

    def test_message_returns_engine_result(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.engine.post_message.return_value = "queued"
        status, body = self.json("POST", f"/api/threads/{tid}/messages", {"text": "hi"})
        self.assertEqual((status, body), (202, {"ok": True, "result": "queued"}))

    def test_message_validation_error_is_400(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.engine.post_message.side_effect = ValueError("empty")
        self.assertEqual(self.json("POST", f"/api/threads/{tid}/messages", {"text": ""})[0], 400)

    def test_message_deleted_during_submission_is_404(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.engine.post_message.side_effect = KeyError(tid)
        self.assertEqual(self.json("POST", f"/api/threads/{tid}/messages", {"text": "hi"})[0], 404)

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

    def test_static_caching_revalidates_index_and_keeps_hashed_assets(self):
        ui = Path(self.dir.name) / "ui"
        (ui / "assets").mkdir(parents=True)
        (ui / "index.html").write_bytes(b"<html>INDEX</html>")
        (ui / "assets" / "index-abc123.js").write_bytes(b"js")
        (ui / "favicon.svg").write_bytes(b"<svg/>")
        app = server.App(self.cfg, self.store, self.engine, wake=self.wake, ui_dir=ui)
        for path in ("/", "/index.html", "/contacts/local"):
            with self.subTest(path=path):
                status, headers, payload = app.handle("GET", path, {}, b"")
                self.assertEqual((status, payload), (200, b"<html>INDEX</html>"))
                self.assertEqual(headers["Cache-Control"], "no-cache")
        status, headers, _ = app.handle("GET", "/assets/index-abc123.js", {}, b"")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "public, max-age=31536000, immutable")
        status, headers, _ = app.handle("GET", "/favicon.svg", {}, b"")
        self.assertEqual(status, 200)
        self.assertNotIn("Cache-Control", headers)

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

    def test_thread_json_names_the_current_attempts_model(self):
        tid = self.store.create_direct("local", "o/r", "x")
        status, data = self.json("GET", f"/api/threads/{tid}")
        self.assertEqual((status, data["model"]), (200, ""))
        self.store.new_attempt(tid, "b", "/w", "local", model="test-coder-model:30b")
        self.assertEqual(self.json("GET", f"/api/threads/{tid}")[1]["model"], "test-coder-model:30b")


    def test_thread_json_names_the_publishing_stage_and_verify_command(self):
        tid = self.store.create_direct("local", "o/r", "x")
        data = self.json("GET", f"/api/threads/{tid}")[1]
        self.assertEqual((data["stage"], data["verify_command"]), ("", ""))
        aid = self.store.new_attempt(tid, "b", "/w", "local")
        self.store.update_attempt(aid, stage="launched")
        self.engine.verify_command.return_value = "python3 -m pytest -q"
        self.store.set_state(tid, "running")
        data = self.json("GET", f"/api/threads/{tid}")[1]
        self.assertEqual((data["stage"], data["verify_command"]), ("launched", ""))  # not publishing yet
        self.engine.verify_command.assert_not_called()
        self.store.set_state(tid, "publishing")
        for _ in range(2):
            data = self.json("GET", f"/api/threads/{tid}")[1]
            self.assertEqual((data["stage"], data["verify_command"]), ("launched", "python3 -m pytest -q"))
        self.engine.verify_command.assert_called_once()  # asked once per attempt, not per request
        self.store.update_attempt(aid, stage="committed")
        data = self.json("GET", f"/api/threads/{tid}")[1]
        self.assertEqual((data["stage"], data["verify_command"]), ("committed", ""))

    def test_an_unavailable_verify_command_never_fails_the_thread(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.store.update_attempt(self.store.new_attempt(tid, "b", "/w", "local"), stage="launched")
        self.store.set_state(tid, "publishing")
        self.engine.verify_command.side_effect = OSError("gitea unreachable")
        with patch("sys.stderr"):
            status, data = self.json("GET", f"/api/threads/{tid}")
        self.assertEqual((status, data["stage"], data["verify_command"]), (200, "launched", ""))

    def test_thread_json_links_the_repository_on_gitea(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.assertIsNone(self.json("GET", f"/api/threads/{tid}")[1]["repo_url"])  # no Gitea URL configured
        app = server.App(self.cfg, self.store, self.engine, wake=self.wake, ui_dir=None,
                         gitea_url="http://gitea.lan:3000/")
        app.sessions = self.app.sessions
        new = self.store.create_direct("local", "", "make a dating app")
        self.store.set_repo(new, "fleet/kindling-dating-app", created=True)
        self.store.set_state(new, "merged")
        for thread, url in ((tid, "http://gitea.lan:3000/o/r"), (new, "http://gitea.lan:3000/fleet/kindling-dating-app")):
            _, _, body = app.handle("GET", f"/api/threads/{thread}", {"Cookie": self.cookie}, b"")
            self.assertEqual(json.loads(body)["repo_url"], url)
        _, _, body = app.handle("GET", f"/api/threads/{new}", {"Cookie": self.cookie}, b"")
        self.assertTrue(json.loads(body)["repo_created"])

    def test_stream_sends_a_thread_frame_when_the_publishing_stage_moves(self):
        tid = self.store.create_direct("local", "o/r", "x")
        aid = self.store.new_attempt(tid, "b", "/w", "local")
        self.store.update_attempt(aid, stage="launched")
        self.store.set_state(tid, "publishing")
        frames, ticks = [], iter(range(3))

        def alive():
            n = next(ticks)
            if n == 1:
                self.store.update_attempt(aid, stage="committed")
            return n < 2

        with patch.object(server.time, "sleep", lambda s: None):
            self.app.stream(tid, 0, frames.append, alive)
        stages = [f["thread"]["stage"] for f in frames if f and f["type"] == "thread"]
        self.assertEqual(stages, ["launched", "committed"])


class AlertTests(unittest.TestCase):
    """Controller alerts (fleet/view_registry) are shown and dismissed through the API."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        env = patch.dict(os.environ, {"FLEET_VIEW_REGISTRY": str(Path(self.dir.name) / "view" / "registry.json")})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self.dir.cleanup)
        no_broker = patch.object(broker_client, "SOCKET", Path(self.dir.name) / "no-broker.sock")
        no_broker.start()
        self.addCleanup(no_broker.stop)
        self.store = Store(Path(self.dir.name) / "m.db")
        cfg = Config((Contact("local", "Local", "local", None, ("tickets", "direct")),
                      Contact("frontier", "Frontier", "frontier", None, ("tickets",))),
                     ("o/r",), config.hash_password("pw"))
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
                                   "first": "2026-10-01T10:10:00+00:00", "count": 1,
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

    def test_repeated_alert_is_one_entry_with_a_count_and_last_seen_time(self):
        view_registry.record_alert("Watchdog could not publish to Gitea (URLError)", at="2026-10-09T12:18:00+00:00")
        view_registry.record_alert("Could not publish o/r#12: push rejected", at="2026-10-09T12:20:00+00:00")
        view_registry.record_alert("Watchdog could not publish to Gitea (URLError)", at="2026-10-09T12:24:00+00:00")
        view_registry.record_alert("Watchdog could not publish to Gitea (URLError)", at="2026-10-09T12:29:00+00:00")
        body = self.json("GET", "/api/alerts")[1]
        self.assertEqual([(a["text"], a["time"], a["first"], a["count"]) for a in body], [
            ("Watchdog could not publish to Gitea (URLError)", "2026-10-09T12:29:00+00:00",
             "2026-10-09T12:18:00+00:00", 3),
            ("Could not publish o/r#12: push rejected", "2026-10-09T12:20:00+00:00",
             "2026-10-09T12:20:00+00:00", 1),
        ])
        # The UI dismisses by first-seen time, which a later repeat does not move.
        status, _ = self.json("POST", "/api/alerts/dismiss",
                              {"text": "Watchdog could not publish to Gitea (URLError)", "time": "2026-10-09T12:18:00+00:00"})
        self.assertEqual(status, 200)
        self.assertEqual([a["text"] for a in self.json("GET", "/api/alerts")[1]],
                         ["Could not publish o/r#12: push rejected"])

    def test_alert_written_before_counts_reads_as_seen_once(self):
        view_registry.alert_path().parent.mkdir(parents=True, exist_ok=True)
        view_registry.alert_path().write_text(json.dumps([
            {"text": "old", "time": "2026-10-01T10:00:00+00:00"},
            {"text": "odd", "time": "2026-10-01T10:01:00+00:00", "first": 5, "count": True}]))
        self.assertEqual([(a["first"], a["count"]) for a in view_registry.alerts()],
                         [("2026-10-01T10:00:00+00:00", 1), ("2026-10-01T10:01:00+00:00", 1)])
        view_registry.record_alert("old", at="2026-10-01T11:00:00+00:00")
        view_registry.record_alert("odd", at="2026-10-01T11:01:00+00:00")
        self.assertEqual([(a["text"], a["first"], a["count"]) for a in view_registry.alerts()],
                         [("old", "2026-10-01T10:00:00+00:00", 2), ("odd", "2026-10-01T10:01:00+00:00", 2)])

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


GRANT = {"worker": "fleet-direct-1", "provider": "claude", "input_tokens": 1200, "output_tokens": 340,
         "requests": 7, "denied": 0, "budget": 500000, "active": 1}


class LiveUsageTests(unittest.TestCase):
    """Thread payloads carry the running worker's live broker usage, and never fail without it."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        no_broker = patch.object(broker_client, "SOCKET", Path(self.dir.name) / "no-broker.sock")
        no_broker.start()
        self.addCleanup(no_broker.stop)
        self.store = Store(Path(self.dir.name) / "m.db")
        self.cfg = Config((Contact("local", "Local", "local", None, ("tickets", "direct")),),
                          ("o/r",), config.hash_password("pw"))
        self.calls = []
        self.grants = {"fleet-direct-1": dict(GRANT), "fleet-ticket-1": {**GRANT, "worker": "fleet-ticket-1",
                                                                         "input_tokens": 9}}

        def fetch():
            self.calls.append(1)
            return self.grants

        self.usage = capacity.LiveUsage(fetch=fetch)

    def app(self, live_usage=None):
        app = server.App(self.cfg, self.store, MagicMock(), wake=threading.Event(), ui_dir=None,
                         live_usage=live_usage or self.usage)
        _, headers, _ = app.handle("POST", "/login", {"Content-Type": "application/json"},
                                   json.dumps({"password": "pw"}).encode())
        cookie = headers["Set-Cookie"].split(";")[0]

        def get(thread_id):
            status, _, payload = app.handle("GET", f"/api/threads/{thread_id}", {"Cookie": cookie}, b"")
            return status, json.loads(payload)
        return get

    def running_direct(self, container="fleet-direct-1"):
        tid = self.store.create_direct("local", "o/r", "x")
        attempt = self.store.new_attempt(tid, "b", "/w", "claude")
        self.store.update_attempt(attempt, container=container)
        self.store.set_state(tid, "running")
        return tid, attempt

    def test_running_direct_thread_reports_its_attempts_usage(self):
        tid, _ = self.running_direct()
        status, body = self.app()(tid)
        self.assertEqual(status, 200)
        self.assertEqual(body["live_usage"], {key: GRANT[key] for key in capacity.LIVE_FIELDS})
        self.assertNotIn("worker", body["live_usage"])

    def test_running_ticket_thread_reports_its_containers_usage(self):
        self.store.upsert_ticket("t-fleet-ticket-1", contact_tier="local", repo="o/r", title="T", issue=1,
                                 container="fleet-ticket-1", started_at="2026-10-01T09:00:00Z", stopped_at=None)
        self.assertEqual(self.app()("t-fleet-ticket-1")[1]["live_usage"]["input_tokens"], 9)

    def test_idle_or_finished_threads_have_no_usage_and_skip_the_broker(self):
        queued = self.store.create_direct("local", "o/r", "x")
        tid, attempt = self.running_direct()
        self.store.update_attempt(attempt, finished_at="2026-10-01T10:00:00Z")
        self.store.upsert_ticket("t-done", contact_tier="local", repo="o/r", title="T", issue=1,
                                 container="fleet-ticket-1", started_at="2026-10-01T09:00:00Z",
                                 stopped_at="2026-10-01T09:30:00Z")
        get = self.app()
        self.assertIsNone(get(queued)[1]["live_usage"])
        self.assertIsNone(get("t-done")[1]["live_usage"])
        self.assertEqual(self.calls, [])
        self.assertIsNone(get(tid)[1]["live_usage"])  # running state, but the attempt is over

    def test_a_worker_without_a_grant_has_no_usage(self):
        tid, _ = self.running_direct(container="fleet-direct-local")
        self.assertIsNone(self.app()(tid)[1]["live_usage"])

    def test_unreachable_broker_never_fails_the_thread(self):
        tid, _ = self.running_direct()
        status, body = self.app(capacity.LiveUsage())(tid)  # the real client, at a socket that is not there
        self.assertEqual(status, 200)
        self.assertIsNone(body["live_usage"])
        for exc in (broker_client.BrokerUnavailable("down"), RuntimeError("bad reply")):
            with self.subTest(exc=exc):
                status, body = self.app(capacity.LiveUsage(fetch=MagicMock(side_effect=exc)))(tid)
                self.assertEqual((status, body["live_usage"]), (200, None))
        broken = MagicMock()
        broken.get.side_effect = KeyError("surprise")
        with patch("sys.stderr"):
            status, body = self.app(broken)(tid)
        self.assertEqual((status, body["live_usage"]), (200, None))

    def test_usage_is_cached_between_polls(self):
        now = [100.0]
        usage = capacity.LiveUsage(fetch=lambda: (self.calls.append(1), self.grants)[1], ttl=5, clock=lambda: now[0])
        tid, _ = self.running_direct()
        get = self.app(usage)
        get(tid)
        get(tid)
        self.assertEqual(len(self.calls), 1)
        self.grants["fleet-direct-1"]["input_tokens"] = 5000
        now[0] += 5
        self.assertEqual(get(tid)[1]["live_usage"]["input_tokens"], 5000)
        self.assertEqual(len(self.calls), 2)

    def test_a_broker_failure_is_cached_too(self):
        now = [0.0]
        fetch = MagicMock(side_effect=broker_client.BrokerUnavailable("down"))
        usage = capacity.LiveUsage(fetch=fetch, ttl=5, clock=lambda: now[0])
        self.assertIsNone(usage.get("fleet-direct-1"))
        self.assertIsNone(usage.get("fleet-direct-1"))
        self.assertEqual(fetch.call_count, 1)
        fetch.side_effect, fetch.return_value = None, self.grants
        now[0] += 5
        self.assertEqual(usage.get("fleet-direct-1")["budget"], 500000)


class ActivityTests(unittest.TestCase):
    """A busy thread carries its liveness: the newest event time and the tool still running."""

    setUp, app, running_direct = LiveUsageTests.setUp, LiveUsageTests.app, LiveUsageTests.running_direct

    def event(self, tid, eid, at, **fields):
        self.store.add_events(tid, [{"id": eid, "timestamp": at, **fields}])

    def test_a_running_thread_reports_its_last_event_and_running_tool(self):
        tid, _ = self.running_direct(container="fleet-direct-local")
        self.assertEqual(self.app()(tid)[1]["activity"], {"last_event_at": None, "tool": None})
        self.event(tid, "p", "2026-10-12T10:00:00+00:00", type="fleet.prompt", text="go")
        self.event(tid, "c1", "2026-10-12T10:00:05+00:00", type="tool_call", tool="read", callId="1", status="running")
        self.event(tid, "c1b", "2026-10-12T10:00:05+00:00", type="tool_call", tool="read", callId="1", status="completed")
        self.event(tid, "c2", "2026-10-12T10:01:00+00:00", type="tool_call", tool="bash", callId="2", status="running")
        self.assertEqual(self.app()(tid)[1]["activity"],
                         {"last_event_at": "2026-10-12T10:01:00+00:00", "tool": "bash"})
        # Claude Code's result names no tool, but closes the call all the same.
        self.event(tid, "c2b", "2026-10-12T10:02:00+00:00", type="tool_call", tool="", callId="2", status="completed")
        self.assertEqual(self.app()(tid)[1]["activity"],
                         {"last_event_at": "2026-10-12T10:02:00+00:00", "tool": None})

    def test_finished_stalled_or_waiting_threads_report_no_activity(self):
        tid, _ = self.running_direct(container="fleet-direct-local")
        self.event(tid, "c1", "2026-10-12T10:00:05+00:00", type="tool_call", tool="bash", callId="1", status="running")
        get = self.app()
        for state in ("stalled", "needs-you", "merged", "publishing"):
            with self.subTest(state=state):
                self.store.set_state(tid, state)
                self.assertIsNone(get(tid)[1]["activity"])
        self.store.upsert_ticket("t-done", contact_tier="local", repo="o/r", title="T", issue=1,
                                 container="fleet-ticket-1", started_at="2026-10-01T09:00:00Z",
                                 stopped_at="2026-10-01T09:30:00Z")
        self.assertIsNone(get("t-done")[1]["activity"])


class StreamTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        no_broker = patch.object(broker_client, "SOCKET", Path(self.dir.name) / "no-broker.sock")
        no_broker.start()
        self.addCleanup(no_broker.stop)
        self.store = Store(Path(self.dir.name) / "m.db")
        cfg = Config((Contact("local", "Local", "local", None, ("tickets", "direct")),),
                     ("o/r",), config.hash_password("pw"))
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


class ServeConnectionTests(unittest.TestCase):
    """serve() answers every connection once, then closes it (vap-2d0d)."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        no_broker = patch.object(broker_client, "SOCKET", Path(self.dir.name) / "no-broker.sock")
        no_broker.start()
        self.addCleanup(no_broker.stop)
        store = Store(Path(self.dir.name) / "m.db")
        self.addCleanup(store.close)
        cfg = Config((Contact("local", "Local", "local", None, ("tickets", "direct")),),
                     ("o/r",), config.hash_password("pw"))
        self.app = server.App(cfg, store, MagicMock(), wake=threading.Event(), ui_dir=None)

    def test_proxy_http_listener_sets_secure_cookie_and_guards_stream(self):
        self.app.exposure = "proxy"
        self.app.public_origin = "https://vapula.example.test"
        ready = []
        threading.Thread(target=server.serve, args=(self.app, "127.0.0.1", 0),
                         kwargs={"on_ready": ready.append}, daemon=True).start()
        while not ready:
            time.sleep(.01)
        self.addCleanup(ready[0].server_close)
        self.addCleanup(ready[0].shutdown)
        port = ready[0].server_port
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("POST", "/login", json.dumps({"password": "pw"}),
                     {"Host": "vapula.example.test", "X-Forwarded-Proto": "https",
                      "Origin": "https://vapula.example.test"})
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        self.assertIn("; Secure", response.getheader("Set-Cookie"))
        response.read()
        conn.request("GET", "/api/threads/x/stream", headers={"Host": "vapula.example.test"})
        response = conn.getresponse()
        self.assertEqual(response.status, 403)
        response.read()
        conn.close()

    def test_a_full_accept_backlog_delays_requests_but_never_drops_one_unanswered(self):
        # The accept loop is held until every client has tried to connect, so
        # more connections arrive than the listen backlog holds. The kernel
        # makes the extra clients retry their handshake; none of them sees
        # the "disconnected without sending a response" a loaded host showed.
        # In a cgroup with a tight pids.max (e.g. compute-pool containers at 256),
        # 3 * 128 client threads + server threads would exhaust pids.max before
        # filling the listen backlog; scale SERVE_BACKLOG down while keeping the
        # same 3x backlog-overflow assertion.
        backlog = server.SERVE_BACKLOG
        try:
            raw_pids = Path("/sys/fs/cgroup/pids.max").read_text().strip()
            if raw_pids.isdigit() and int(raw_pids) < backlog * 6:
                backlog = max(8, min(backlog, int(raw_pids) // 16))
        except OSError:
            pass
        release, ready = threading.Event(), []

        def hold(httpd):
            ready.append(httpd)
            release.wait(10)

        with patch.object(server, "SERVE_BACKLOG", backlog):
            threading.Thread(target=server.serve, args=(self.app, "127.0.0.1", 0),
                             kwargs={"on_ready": hold}, daemon=True).start()
            while not ready:
                time.sleep(.01)
        self.addCleanup(ready[0].server_close)
        self.addCleanup(ready[0].shutdown)
        self.addCleanup(release.set)
        count = ready[0].request_queue_size * 3
        replies, started = [None] * count, threading.Barrier(count + 1)

        def client(index):
            started.wait(5)
            with socket.create_connection(("127.0.0.1", ready[0].server_port), timeout=10) as sock:
                sock.sendall(b"GET /api/v1/coordination/sessions HTTP/1.1\r\nHost: x\r\n\r\n")
                reply = b""
                while chunk := sock.recv(65536):  # ends only when the server closes
                    reply += chunk
                replies[index] = reply

        clients = [threading.Thread(target=client, args=(i,), daemon=True) for i in range(count)]
        for thread in clients:
            thread.start()
        started.wait(5)
        time.sleep(.2)  # let the connects reach the full backlog
        release.set()
        for thread in clients:
            thread.join(15)
        # HTTP/1.0: one answered request per connection, then close, so no
        # client can reuse a kept-alive connection the server dropped.
        self.assertEqual([reply.split(b" ", 1)[0] for reply in replies], [b"HTTP/1.0"] * count)

    def test_a_burst_of_connections_is_answered_without_a_handshake_retry(self):
        # A backlog of 5 left most of a 15-client burst waiting ~1 s for the
        # kernel to retransmit their SYN (vap-hn6d); a larger backlog queues them.
        ready = []
        threading.Thread(target=server.serve, args=(self.app, "127.0.0.1", 0),
                         kwargs={"on_ready": ready.append}, daemon=True).start()
        while not ready:
            time.sleep(.01)
        self.addCleanup(ready[0].server_close)
        self.addCleanup(ready[0].shutdown)
        self.assertGreaterEqual(ready[0].request_queue_size, 64)
        count = 15
        replies, elapsed = [None] * count, [None] * count
        started = threading.Barrier(count)

        def client(index):
            started.wait(5)
            begin = time.monotonic()
            with socket.create_connection(("127.0.0.1", ready[0].server_port), timeout=10) as sock:
                sock.sendall(b"GET /api/v1/coordination/sessions HTTP/1.1\r\nHost: x\r\n\r\n")
                reply = b""
                while chunk := sock.recv(65536):
                    reply += chunk
            elapsed[index], replies[index] = time.monotonic() - begin, reply

        clients = [threading.Thread(target=client, args=(i,), daemon=True) for i in range(count)]
        for thread in clients:
            thread.start()
        for thread in clients:
            thread.join(15)
        self.assertEqual([reply.split(b" ", 1)[0] for reply in replies], [b"HTTP/1.0"] * count)
        # A SYN retransmit costs at least 1 s; a queued connection is answered well before.
        self.assertLess(max(elapsed), .9, elapsed)


class WorkerServerTests(unittest.TestCase):
    def serve(self, routes):
        httpd = server.worker_server("127.0.0.1", 0, routes)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return httpd.server_address

    def request(self, address, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection(*address, timeout=5)
        self.addCleanup(conn.close)
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        result = response.status, response.getheader("Content-Type"), response.read()
        conn.close()  # frees the server's connection slot
        return result

    def test_only_registered_paths_answer(self):
        seen = []

        def team(method, path, headers, body, connected):
            seen.append((method, path, headers.get("Authorization"), body, connected()))
            return 200, {"Content-Type": "application/json"}, b'{"ok": true}'

        address = self.serve({"/team-mcp": team})
        self.assertEqual(self.request(address, "POST", "/team-mcp?x=1", b"hi", {"Authorization": "Bearer w"}),
                         (200, "application/json", b'{"ok": true}'))
        self.assertEqual(seen, [("POST", "/team-mcp?x=1", "Bearer w", b"hi", True)])
        for method, path in (("GET", "/"), ("GET", "/assets/index.js"), ("POST", "/api/login"),
                             ("GET", "/api/threads"), ("POST", "/api/v1/jobs"), ("POST", "/mcp"),
                             ("POST", "/team-mcp/"), ("GET", "/api/threads/t/stream")):
            with self.subTest(method=method, path=path):
                status, kind, payload = self.request(address, method, path, b"{}" if method == "POST" else None)
                self.assertEqual((status, kind), (404, "application/json"))
                self.assertEqual(json.loads(payload), {"error": "not found"})
        self.assertEqual(len(seen), 1)

    def test_a_request_with_two_authorization_headers_reaches_its_route_with_none(self):
        seen = []
        address = self.serve({"/team-mcp": lambda method, path, headers, body, connected: seen.append(
            {k.lower(): v for k, v in headers.items()}) or (200, {}, b"")})
        conn = http.client.HTTPConnection(*address, timeout=5)
        self.addCleanup(conn.close)
        conn.putrequest("POST", "/team-mcp")
        for value in ("Bearer good", "Bearer other"):
            conn.putheader("Authorization", value)
        conn.putheader("Content-Length", "0")
        conn.endheaders()
        self.assertEqual(conn.getresponse().status, 200)
        conn.close()
        self.assertNotIn("authorization", seen[0])
        self.assertEqual(self.request(address, "POST", "/team-mcp", b"", {"Authorization": "Bearer one"})[0], 200)
        self.assertEqual(seen[1]["authorization"], "Bearer one")

    def test_with_no_routes_everything_is_404(self):
        address = self.serve({})
        self.assertEqual(self.request(address, "POST", "/team-mcp", b"{}")[0], 404)

    def test_an_oversized_body_is_refused_unread(self):
        called = []
        address = self.serve({"/team-mcp": lambda *args: called.append(args)})
        status, _, payload = self.request(address, "POST", "/team-mcp", None,
                                          {"Content-Length": str(server.MAX_BODY + 1)})
        self.assertEqual((status, json.loads(payload)), (413, {"error": "request body too large"}))
        self.assertEqual(called, [])

    def test_a_chunked_body_is_refused_with_411_unread(self):
        called = []
        address = self.serve({"/team-mcp": lambda *args: called.append(args)})
        conn = http.client.HTTPConnection(*address, timeout=5)
        self.addCleanup(conn.close)
        conn.request("POST", "/team-mcp", body=iter([b"{}"]), encode_chunked=True,
                     headers={"Transfer-Encoding": "chunked"})
        response = conn.getresponse()
        self.assertEqual((response.status, json.loads(response.read())),
                         (411, {"error": "Content-Length required"}))
        self.assertEqual(called, [])

    def test_idle_worker_connections_time_out(self):
        httpd = server.worker_server("127.0.0.1", 0, {})
        self.addCleanup(httpd.server_close)
        self.assertEqual(httpd.RequestHandlerClass.timeout, server.WORKER_TIMEOUT)
        self.assertLessEqual(server.WORKER_TIMEOUT, 60)

    def test_connections_past_the_cap_are_answered_503(self):
        gate, entered = threading.Event(), threading.Event()

        def slow(*_):
            entered.set()
            gate.wait(5)
            return 200, {"Content-Type": "application/json"}, b"{}"

        httpd = server.worker_server("127.0.0.1", 0, {"/team-mcp": slow}, connections=1)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        self.addCleanup(gate.set)
        first = threading.Thread(target=self.request, args=(httpd.server_address, "POST", "/team-mcp", b"{}"))
        first.start()
        self.assertTrue(entered.wait(5))
        status, _, payload = self.request(httpd.server_address, "POST", "/team-mcp", b"{}")
        self.assertEqual((status, json.loads(payload)), (503, {"error": "too many connections"}))
        gate.set()
        first.join(5)
        # The slot is free again once the first connection closes.
        for _ in range(50):
            status = self.request(httpd.server_address, "POST", "/team-mcp", b"{}")[0]
            if status == 200:
                break
            time.sleep(0.05)
        self.assertEqual(status, 200)

    def late_request(self, address, head, *late):
        """Send *head*, then each of *late* after a pause, so it reaches a
        server that has answered and closed its side, and read the reply.
        Before vap-yr12 the close reset the connection: the next send broke
        the pipe and the reply was lost."""
        sock = socket.create_connection(address, timeout=5)
        self.addCleanup(sock.close)
        sock.sendall(head)
        for data in late:
            time.sleep(0.3)
            sock.sendall(data)
        reply = b""
        while chunk := sock.recv(4096):
            reply += chunk
        return reply

    def test_a_refused_client_still_sending_reads_its_503(self):
        gate, entered = threading.Event(), threading.Event()
        httpd = server.worker_server("127.0.0.1", 0, {"/team-mcp": lambda *_: (
            entered.set(), gate.wait(5), (200, {}, b""))[-1]}, connections=1)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        self.addCleanup(gate.set)
        threading.Thread(target=self.request, args=(httpd.server_address, "POST", "/team-mcp", b"{}"),
                         daemon=True).start()
        self.assertTrue(entered.wait(5))
        reply = self.late_request(httpd.server_address, b"POST /team-mcp HTTP/1.1\r\nContent-Length: 2\r\n\r\n",
                                  b"{}", b"\r\n")
        self.assertTrue(reply.startswith(b"HTTP/1.1 503 "), reply)

    def test_a_chunked_client_still_sending_reads_its_411(self):
        # vap-8clb: the handler answers and closes while the client may still
        # be sending the body it never reads.
        address = self.serve({"/team-mcp": lambda *_: (200, {}, b"")})
        reply = self.late_request(address, b"POST /team-mcp HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n"
                                  b"2\r\n{}\r\n0\r\n\r\n", b"\r\n", b"\r\n")
        self.assertTrue(reply.startswith(b"HTTP/1.0 411 ") or reply.startswith(b"HTTP/1.1 411 "), reply)

    def test_a_failing_route_answers_500_without_details(self):
        def broken(*_):
            raise RuntimeError("secret detail")

        address = self.serve({"/team-mcp": broken})
        with patch("sys.stderr"):
            status, _, payload = self.request(address, "POST", "/team-mcp", b"{}")
        self.assertEqual((status, json.loads(payload)), (500, {"error": "internal error"}))


class ProjectsApiTests(unittest.TestCase):
    """GET /api/projects/repo: one repository's epics and beads from the shared beads server."""
    setUp, tearDown, call, json = ServerTests.setUp, ServerTests.tearDown, ServerTests.call, ServerTests.json

    ROWS = [{"id": "w-1", "title": "Parser", "status": "open", "issue_type": "epic", "labels": ["agent:claude"]},
            {"id": "w-1.1", "title": "Lexer", "status": "in_progress", "issue_type": "task", "parent": "w-1",
             "assignee": "fleet"},
            {"id": "w-1.2", "title": "Ask", "status": "open", "issue_type": "task", "parent": "w-1",
             "labels": ["human"]}]

    def test_owner_session_required(self):
        self.assertEqual(self.call("GET", "/api/projects/repo?repo=o/r", auth=False)[0], 401)

    def test_repository_must_be_owner_slash_name(self):
        for query in ("", "?repo=", "?repo=nope", "?repo=a/b/c", "?repo=o/r&repo=o/s"):
            with self.subTest(query=query):
                status, body = self.json("GET", f"/api/projects/repo{query}")
                self.assertEqual((status, body["field"]), (400, "repo"))

    def test_a_contacts_list_carries_each_runs_stage_and_its_beads_other_runs(self):
        """vap-z0az: the list can show one ticket per bead, with each run's stage."""
        run = dict(repo="o/r", title="Stay share", issue=7, stopped_at="2026-11-20T23:24:33Z")
        self.store.upsert_ticket("t-build", contact_tier="local", contact_id="local", container="b",
                                 started_at="2026-11-20T22:18:42Z", bead="fleet-89zx", attempt="normal",
                                 outcome="error; Candidate needs repair", **run)
        self.store.upsert_ticket("t-review", contact_tier="frontier", contact_id="frontier", container="r",
                                 started_at="2026-11-20T23:58:53Z", bead="fleet-89zx", attempt="review",
                                 outcome="finished", tokens=156_230, **run)
        status, body = self.json("GET", "/api/contacts/local/threads")
        self.assertEqual(status, 200)
        runs = {t["id"]: t for t in body if t["kind"] == "ticket"}
        self.assertEqual(set(runs), {"t-build", "t-review"})
        self.assertEqual({k: runs["t-review"][k] for k in ("ticket_bead", "ticket_attempt", "ticket_outcome",
                                                          "ticket_tokens", "contact")},
                         {"ticket_bead": "fleet-89zx", "ticket_attempt": "review", "ticket_outcome": "finished",
                          "ticket_tokens": 156_230, "contact": "frontier"})

    def test_view_of_an_enrolled_repository(self):
        self.engine.git.settings.return_value = {"beads": {"database": "watch"}}
        self.store.upsert_ticket("t-fleet-1", contact_tier="local", repo="o/r", title="w-1.1 Lexer", issue=None,
                                 container="fleet-1", started_at="2026-11-02T09:00:00Z", stopped_at=None)
        self.store.upsert_ticket("t-fleet-2", contact_tier="local", repo="o/other", title="w-1.2 Ask",
                                 issue=None, container="fleet-2", started_at="2026-11-02T09:00:00Z",
                                 stopped_at=None)
        with patch("vapula.server.server_beads.run_existing_json", return_value=self.ROWS) as read:
            status, body = self.json("GET", "/api/projects/repo?repo=o/r")
            self.json("GET", "/api/projects/repo?repo=o/r")
        self.assertEqual(status, 200)
        read.assert_called_once_with("watch", ["list", "--all", "--limit", "0"])  # cached between polls
        self.assertEqual((body["repo"], body["database"], body["state"]), ("o/r", "watch", "ok"))
        self.engine.git.settings.assert_called_with("o/r")
        view = body["view"]
        self.assertEqual(view["state"], "running")
        self.assertEqual([epic["id"] for epic in view["epics"]], ["w-1"])
        beads = {item["id"]: item for item in view["beads"]}
        self.assertEqual(beads["w-1.1"]["ticket"], {"thread_id": "t-fleet-1", "contact": "local",
                                                    "state": "running",
                                                    "live": {"thread_id": "t-fleet-1", "contact": "local"}})
        self.assertIsNone(beads["w-1.2"]["ticket"])  # another repository's run
        self.assertEqual([item["id"] for item in view["needs_owner"]], ["w-1.2"])

    def test_view_links_the_open_integration_pull_request(self):
        # vap-iriw: the epic headers link the integration -> default-branch pull request.
        from vapula.gitea import GiteaError
        self.engine.git.settings.return_value = {"beads": {"database": "watch"}, "integration_branch": "agent"}
        pull = {"number": 7, "url": "https://git.example/o/r/pulls/7"}
        for found, expected in ((pull, pull), (None, None), (GiteaError(500, "down"), None)):
            with self.subTest(found=found):
                self.app.project_beads = server.projects.BeadsCache(self.app.project_beads.load)
                self.engine.git.open_review_pull.reset_mock()
                if isinstance(found, Exception):
                    self.engine.git.open_review_pull.side_effect = found
                else:
                    self.engine.git.open_review_pull.side_effect = None
                    self.engine.git.open_review_pull.return_value = found
                with patch("vapula.server.server_beads.run_existing_json", return_value=self.ROWS):
                    status, body = self.json("GET", "/api/projects/repo?repo=o/r")
                self.assertEqual((status, body["state"]), (200, "ok"))
                self.assertEqual(body["view"]["integration_pull"], expected)
                self.engine.git.open_review_pull.assert_called_once_with("o/r", "agent")

    def test_codex_registry_tickets_route_to_vector_in_lists_projects_and_alerts(self):
        self.cfg = replace(self.cfg, contacts=(*self.cfg.contacts,
                           Contact("codex", "Vector", "frontier", "codex", ("direct", "tickets"))))
        self.app.cfg = self.cfg
        stamp = "2026-11-02T09:00:00Z"
        base = {"endpoint": "http://e", "key": "k", "conversation": "c", "tier": "frontier",
                "repo": "o/r", "started_at": stamp, "stopped_at": stamp, "agent_id": "codex"}
        bead = {**base, "container": "fleet-bead", "title": "Lexer", "issue": None,
                "source_bead": "w-1.1"}
        issue = {**base, "container": "fleet-issue", "title": "Fix", "issue": 12}
        with patch("fleet.view_registry.load", return_value={"fleet-bead": bead, "fleet-issue": issue}):
            tickets.sync(self.store)
        self.assertEqual({t["id"] for t in self.json("GET", "/api/contacts/codex/threads")[1]},
                         {"t-fleet-bead", "t-fleet-issue"})
        self.assertEqual(self.json("GET", "/api/contacts/frontier/threads"), (200, []))

        self.engine.git.settings.return_value = {"beads": {"database": "watch"}}
        with patch("vapula.server.server_beads.run_existing_json", return_value=self.ROWS):
            status, body = self.json("GET", "/api/projects/repo?repo=o/r")
        self.assertEqual(status, 200)
        linked = next(item for item in body["view"]["beads"] if item["id"] == "w-1.1")
        self.assertEqual(linked["ticket"], {"thread_id": "t-fleet-bead", "contact": "codex",
                                            "state": "finished", "live": None})

        view_registry.record_alert("Could not publish o/r#12: push rejected", at=stamp)
        self.assertEqual(self.json("GET", "/api/alerts")[1][0]["contact"], "codex")

    def test_repository_without_a_beads_database_gets_enrollment_steps(self):
        for settings in ({}, {"beads": None}, None):
            with self.subTest(settings=settings):
                self.engine.git.settings.return_value = settings
                with patch("vapula.server.server_beads.run_existing_json") as read:
                    status, body = self.json("GET", "/api/projects/repo?repo=acme/My-Tool")
                read.assert_not_called()
                self.assertEqual((status, body["state"], body["database"], body["view"]),
                                 (200, "no-config", None, None))
                self.assertEqual(body["enroll"]["command"], "beads-enroll My-Tool")
                self.assertEqual(body["enroll"]["fleet_json"], {"beads": {"database": "My_Tool"}})

    def test_database_not_on_the_server_or_server_down(self):
        self.engine.git.settings.return_value = {"beads": {"database": "watch"}}
        for failure, state in ((server.server_beads.NotFound("no"), "not-enrolled"),
                               (server.server_beads.NotEnrolled("bad stub"), "not-enrolled"),
                               (server.server_beads.Unreachable("down"), "unavailable"),
                               (RuntimeError("bd broke"), "unavailable"),
                               ([{"title": "no id"}], "unavailable")):
            with self.subTest(failure=failure):
                self.app.project_beads = server.projects.BeadsCache(self.app.project_beads.load)
                kwargs = ({"return_value": failure} if isinstance(failure, list) else {"side_effect": failure})
                with patch("vapula.server.server_beads.run_existing_json", **kwargs):
                    status, body = self.json("GET", "/api/projects/repo?repo=o/r")
                self.assertEqual((status, body["state"], body["view"]), (200, state, None))
                self.assertEqual(body["enroll"]["fleet_json"], {"beads": {"database": "watch"}})

    def test_gitea_failure_is_a_bad_gateway(self):
        from vapula.gitea import GiteaError
        self.engine.git.settings.side_effect = GiteaError(500, "down")
        status, body = self.json("GET", "/api/projects/repo?repo=o/r")
        self.assertEqual(status, 502)
        self.assertIn("Gitea", body["error"])



class ProjectStartApiTests(unittest.TestCase):
    """Projects from existing epics (vap-a2dx.6 slice C): owner routes that write agent and
    usage labels on the chosen epics as Vapula, and record what did not get written."""
    call, json = ServerTests.call, ServerTests.json

    ROWS = [{"id": "w-1", "title": "Parser", "status": "open", "issue_type": "epic"},
            {"id": "w-1.1", "title": "Lexer", "status": "open", "issue_type": "task", "parent": "w-1",
             "labels": ["agent:codex"]},
            {"id": "w-2", "title": "Docs", "status": "open", "issue_type": "epic", "labels": ["agent:local"]},
            {"id": "w-3", "title": "Team", "status": "open", "issue_type": "epic", "labels": ["team:docs"]}]

    def setUp(self):
        ServerTests.setUp(self)
        self.addCleanup(self.dir.cleanup)
        from fleet import settings as fleet_settings
        from settings_fixture import sample
        raw = sample()
        raw["agents"][2]["archived"] = True  # codex
        path = Path(self.dir.name) / "fleet-settings.json"
        path.write_text(json.dumps(fleet_settings.validate(raw).to_json()))
        self.app = server.App(self.cfg, self.store, self.engine, wake=self.wake, ui_dir=None, settings_path=path)
        status, headers, _ = self.call("POST", "/login", {"password": "pw"}, auth=False)
        self.cookie = headers["Set-Cookie"].split(";")[0]
        self.engine.git.settings.return_value = {"beads": {"database": "watch"}}
        self.labels = {row["id"]: list(row.get("labels") or []) for row in self.ROWS}
        self.writes, self.failing, self.after_write = [], set(), lambda: None

        def read(database, args, actor=None):
            if args[0] == "list":
                return [{**row, "labels": self.labels[row["id"]]} for row in self.ROWS]
            if args[1] in self.failing:
                raise RuntimeError("bd timed out")
            row = next(row for row in self.ROWS if row["id"] == args[1])
            return [{**row, "labels": self.labels[row["id"]]}]

        def run(database, args, actor=None):
            self.writes.append((database, args, actor))
            self.after_write()
            for flag, label in zip(args[2::2], args[3::2]):
                if flag == "--add-label":
                    self.labels[args[1]].append(label)
                else:
                    self.labels[args[1]].remove(label)
            return ""

        self.attached = []

        def attached(database):
            self.attached.append(database)
            return (lambda args, actor=None: run(database, args, actor)), (lambda args, actor=None: read(database, args))

        for name, fake in (("run_existing_json", read), ("attached", attached)):
            patcher = patch(f"vapula.server.server_beads.{name}", side_effect=fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        # Label writes run off the request thread; here they wait until drain() runs them.
        self.queued = []
        self.app.run_project_write = self.queued.append

    def drain(self):
        while self.queued:
            self.queued.pop(0)()

    def start(self, drain=True, **body):
        reply = self.json("POST", "/api/projects", {"repo": "o/r", "epics": ["w-1"], "agent": "claude", **body})
        if drain:
            self.drain()
        return reply

    def project(self, project_id):
        return next(p for p in self.json("GET", "/api/projects")[1]["projects"] if p["id"] == project_id)

    def test_owner_session_and_csrf_are_required(self):
        for method, path in (("GET", "/api/projects"), ("POST", "/api/projects"),
                             ("GET", "/api/projects/p-000000000000"),
                             ("POST", "/api/projects/p-000000000000/labels"),
                             ("POST", "/api/projects/p-000000000000/cancel"),
                             ("POST", "/api/projects/p-000000000000/release"),
                             ("POST", "/api/projects/p-000000000000/handoff"),
                             ("POST", "/api/projects/p-000000000000/beads/w-1.1/agent"),
                             ("PUT", "/api/projects/p-000000000000/usage-gate"),
                             ("POST", "/api/projects/plan"),
                             ("POST", "/api/projects/p-000000000000/messages")):
            with self.subTest(path=path):
                self.assertEqual(self.call(method, path, {}, auth=False)[0], 401)
        status, _, _ = self.app.handle("POST", "/api/projects", {"Cookie": self.cookie, "Content-Type": "text/plain"},
                                       b"{}")
        self.assertEqual(status, 415)

    def test_a_start_pins_the_epics_to_the_agent_as_vapula(self):
        status, body = self.start(drain=False, epics=["w-1"], past_usage_gate="on")
        self.assertEqual(status, 201, body)
        project = body["project"]
        self.assertEqual({k: project[k] for k in ("repo", "database", "epics", "agent", "past_gate", "labels",
                                                  "writing")},
                         {"repo": "o/r", "database": "watch", "epics": ["w-1"], "agent": "claude",
                          "past_gate": "on", "labels": "pending", "writing": True})
        self.assertEqual(self.writes, [])  # written in the background, not on the request
        self.assertEqual(body["other_pins"], [{"id": "w-1.1", "epic": "w-1", "agent": "codex", "team": None}])
        self.drain()
        self.assertEqual(self.writes, [
            ("watch", ["update", "w-1", "--add-label", "agent:claude", "--add-label", "usage:past-gate"], "vapula")])
        self.assertEqual(self.attached, ["watch"])
        self.assertEqual((self.project(project["id"])["labels"], self.project(project["id"])["writing"]),
                         ("applied", False))
        # The page reads the new labels at once, not after the cache runs out.
        _, page = self.json("GET", "/api/projects/repo?repo=o/r")
        self.assertEqual(page["view"]["epics"][0]["agent"], "claude")

    def test_an_epic_pinned_to_another_agent_is_taken_over_only_when_asked(self):
        status, body = self.start(epics=["w-1", "w-2"])
        self.assertEqual((status, body["field"], body["pins"]), (409, "replace", [{"epic": "w-2", "agent": "local"}]))
        self.assertEqual((self.writes, self.store.projects()), ([], []))
        self.assertEqual(self.start(epics=["w-2"], replace="yes")[1]["field"], "replace")
        status, body = self.start(epics=["w-1", "w-2"], replace=True)
        self.assertEqual((status, body["replaced"]), (201, [{"epic": "w-2", "agent": "local"}]))
        self.assertEqual(self.writes[-1], ("watch", ["update", "w-2", "--add-label", "agent:claude",
                                                     "--remove-label", "agent:local"], "vapula"))
        project_id = body["project"]["id"]
        self.assertEqual(self.project(project_id)["labels"], "applied")
        # The owner pins w-2 to codex later: a retry does not take it over again.
        self.labels["w-2"] = ["agent:codex"]
        self.json("POST", f"/api/projects/{project_id}/labels", {})
        self.drain()
        got = self.project(project_id)
        self.assertEqual((got["labels"], got["labels_failed"]),
                         ("partial", [{"epic": "w-2", "error": "w-2 is pinned to agent codex"}]))
        self.assertEqual(self.labels["w-2"], ["agent:codex"])

    def test_refusals_name_the_field(self):
        for body, field in (({"repo": "nope"}, "repo"), ({"agent": "codex"}, "agent"), ({"agent": "ghost"}, "agent"),
                            ({"epics": []}, "epics"), ({"epics": ["w-9"]}, "epics"), ({"epics": ["w-3"]}, "epics"),
                            ({"past_usage_gate": "maybe"}, "past_usage_gate"), ({"approval": True}, "approval")):
            with self.subTest(body=body):
                status, reply = self.start(**body)
                self.assertEqual((status, reply.get("field")), (400, field), reply)
        self.assertEqual((self.writes, self.store.projects()), ([], []))
        self.engine.git.settings.return_value = {}
        self.assertEqual(self.start()[1]["field"], "repo")

    def test_an_epic_in_another_project_is_a_conflict(self):
        _, first = self.start()
        status, body = self.start(epics=["w-2", "w-1"], replace=True)
        self.assertEqual((status, body["project"]), (409, first["project"]["id"]))
        self.assertEqual(len(self.store.projects()), 1)

    def test_a_partial_start_is_recorded_shown_and_retried(self):
        self.failing = {"w-2"}
        status, body = self.start(epics=["w-1", "w-2"], replace=True)
        self.assertEqual(status, 201)
        project = self.project(body["project"]["id"])
        self.assertEqual((project["labels"], project["labels_failed"]),
                         ("partial", [{"epic": "w-2", "error": "bd timed out"}]))
        _, listed = self.json("GET", "/api/projects?repo=o/r")
        self.assertEqual(listed["projects"][0]["labels"], "partial")
        self.failing = set()
        status, body = self.json("POST", f"/api/projects/{project['id']}/labels", {})
        self.assertEqual((status, body["project"]["labels"], body["project"]["writing"]), (200, "partial", True))
        self.drain()
        self.assertEqual(self.project(project["id"])["labels"], "applied")
        self.assertEqual(self.labels["w-2"], ["agent:claude"])
        self.assertEqual(self.json("POST", "/api/projects/p-000000000000/labels", {})[0], 404)

    def test_the_usage_gate_is_changed_on_the_epics(self):
        _, body = self.start(epics=["w-1"], past_usage_gate="on")
        project_id = body["project"]["id"]
        status, body = self.json("PUT", f"/api/projects/{project_id}/usage-gate", {"past_usage_gate": "off"})
        self.assertEqual((status, body["project"]["past_gate"], body["project"]["labels"]), (200, "off", "pending"))
        self.drain()
        self.assertEqual(self.project(project_id)["labels"], "applied")
        self.assertEqual(self.labels["w-1"], ["agent:claude", "usage:gated"])
        self.assertEqual(self.json("PUT", f"/api/projects/{project_id}/usage-gate", {"past_usage_gate": 1})[0], 400)
        self.assertEqual(self.json("PUT", "/api/projects/p-000000000000/usage-gate",
                                   {"past_usage_gate": "on"})[0], 404)

    def test_a_gate_change_during_a_write_is_written_after_it(self):
        _, body = self.start(drain=False, epics=["w-1"], past_usage_gate="on")
        project_id = body["project"]["id"]
        seen = []

        def during_write():  # the owner changes the gate while the "on" write runs
            seen.append(self.app._project_lock(project_id).locked())
            if len(seen) == 1:
                self.json("PUT", f"/api/projects/{project_id}/usage-gate", {"past_usage_gate": "off"})
                self.assertEqual(self.project(project_id)["writing"], True)
        self.after_write = during_write
        self.assertEqual(len(self.queued), 1)
        self.queued.pop(0)()  # the one write goes again for the change; no second thread
        self.assertEqual(self.queued, [])
        got = self.project(project_id)
        self.assertEqual((got["past_gate"], got["labels"], got["writing"]), ("off", "applied", False))
        self.assertEqual(self.labels["w-1"], ["agent:claude", "usage:gated"])
        self.assertEqual(seen, [True, True])  # each write holds the project's lock

    def test_writes_for_one_project_are_coalesced(self):
        _, body = self.start(drain=False, epics=["w-1"])
        project_id = body["project"]["id"]
        for value in ("on", "off", "inherit"):
            self.json("PUT", f"/api/projects/{project_id}/usage-gate", {"past_usage_gate": value})
        self.json("POST", f"/api/projects/{project_id}/labels", {})
        self.assertEqual(len(self.queued), 1)  # one queued write reads the latest choices
        self.drain()
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.project(project_id)["labels"], "applied")

    def test_a_cancel_takes_off_only_its_own_labels_then_frees_the_epics(self):
        self.labels["w-1"].append("usage:gated")  # the owner's own label, replaced by the "on" override
        _, body = self.start(epics=["w-1"], past_usage_gate="on")
        project_id = body["project"]["id"]
        self.labels["w-1"].append("size:l")
        _, other = self.start(epics=["w-2"], agent="local")  # w-2 already carried agent:local
        status, body = self.json("POST", f"/api/projects/{project_id}/cancel", {})
        self.assertEqual((status, body["project"]["state"], body["project"]["labels"]), (200, "releasing", "pending"))
        self.assertEqual(self.json("PUT", f"/api/projects/{project_id}/usage-gate", {"past_usage_gate": "off"})[0], 409)
        self.assertEqual(self.start(drain=False, epics=["w-1"], agent="local")[0], 409)  # held until the labels are off
        self.drain()
        self.assertEqual(self.labels["w-1"], ["size:l"])
        got = self.project(project_id)
        self.assertEqual((got["state"], got["labels"]), ("released", "applied"))
        self.assertEqual(self.json("POST", f"/api/projects/{project_id}/cancel", {})[1]["project"]["state"], "released")
        self.assertEqual(self.queued, [])  # nothing left to take off
        self.assertEqual(self.start(epics=["w-1"], agent="local")[0], 201)  # free for another project
        self.json("POST", f"/api/projects/{other['project']['id']}/cancel", {})
        self.drain()
        self.assertEqual(self.labels["w-2"], ["agent:local"])  # the owner's pin, not Vapula's: kept
        self.assertEqual(self.json("POST", "/api/projects/p-000000000000/cancel", {})[0], 404)

    def test_a_release_holds_the_projects_work_before_taking_its_pins_off(self):
        self.ROWS = [*self.ROWS, {"id": "w-1.2", "title": "Run", "status": "in_progress", "issue_type": "task",
                                  "parent": "w-1"},
                     {"id": "w-1.3", "title": "Done", "status": "closed", "issue_type": "task", "parent": "w-1"}]
        self.labels.update({"w-1.2": [], "w-1.3": []})
        _, body = self.start(epics=["w-1"])
        project_id = body["project"]["id"]
        self.writes.clear()
        self.failing.add("w-1.2")
        status, body = self.json("POST", f"/api/projects/{project_id}/release", {})
        self.assertEqual((status, body["project"]["state"]), (200, "releasing"))
        self.drain()
        # w-1.1 runs on codex by its own pin, w-1.3 is closed: only w-1.2 is the project's.
        self.assertEqual(self.writes, [])  # one hold failed: the pins stay on until every hold is in
        got = self.project(project_id)
        self.assertEqual((got["state"], got["labels"], got["labels_failed"]),
                         ("releasing", "partial", [{"epic": "w-1.2", "error": "bd timed out"}]))
        self.failing.clear()
        self.json("POST", f"/api/projects/{project_id}/labels", {})
        self.drain()
        self.assertEqual([w[1] for w in self.writes], [["update", "w-1.2", "--add-label", "fleet:held"],
                                                       ["update", "w-1", "--remove-label", "agent:claude"]])
        self.assertEqual(self.project(project_id)["state"], "released")
        self.assertEqual(self.json("POST", "/api/projects/p-000000000000/release", {})[0], 404)

    def test_a_start_gives_the_held_work_under_its_epics_back_to_the_fleet(self):
        self.ROWS = [*self.ROWS, {"id": "w-1.2", "title": "Run", "status": "open", "issue_type": "task", "parent": "w-1"},
                     {"id": "w-2.1", "title": "Other", "status": "open", "issue_type": "task", "parent": "w-2"}]
        self.labels.update({"w-1.2": ["fleet:held"], "w-2.1": ["fleet:held"]})
        _, body = self.start(epics=["w-1"])
        project_id = body["project"]["id"]
        self.assertEqual(self.labels["w-1.2"], [])
        self.assertEqual(self.labels["w-2.1"], ["fleet:held"])  # not under this project's epics
        got = self.project(project_id)
        self.assertEqual((got["unheld"], got["unhold_pending"]), (["w-1.2"], False))
        self.labels["w-1.2"].append("fleet:held")  # the owner holds it again later
        self.json("PUT", f"/api/projects/{project_id}/usage-gate", {"past_usage_gate": "off"})
        self.drain()
        self.assertEqual(self.labels["w-1.2"], ["fleet:held"])  # only a start or hand-off gives work back
        self.json("POST", f"/api/projects/{project_id}/handoff", {"agent": "local"})
        self.drain()
        self.assertEqual(self.labels["w-1.2"], [])

    def test_a_release_after_a_failed_hand_off_holds_the_old_agents_work(self):
        self.ROWS = [*self.ROWS, {"id": "w-1.2", "title": "Run", "status": "open", "issue_type": "task", "parent": "w-1"}]
        self.labels["w-1.2"] = []
        _, body = self.start(epics=["w-1"])
        project_id = body["project"]["id"]
        self.failing.add("w-1")
        self.json("POST", f"/api/projects/{project_id}/handoff", {"agent": "local"})
        self.drain()
        self.assertEqual(self.labels["w-1"], ["agent:claude"])  # the hand-off did not reach w-1
        self.failing.clear()
        self.json("POST", f"/api/projects/{project_id}/release", {})
        self.drain()
        self.assertEqual(self.labels["w-1.2"], ["fleet:held"])
        self.assertEqual(self.labels["w-1"], [])  # the old agent's pin Vapula wrote comes off too

    def test_a_cancel_is_a_release(self):
        _, body = self.start(epics=["w-1"])
        status, body = self.json("POST", f"/api/projects/{body['project']['id']}/cancel", {})
        self.assertEqual((status, body["project"]["state"]), (200, "releasing"))

    def test_a_hand_off_moves_the_project_to_another_live_agent(self):
        _, body = self.start(epics=["w-1"], past_usage_gate="on")
        project_id = body["project"]["id"]
        self.writes.clear()
        for agent, field in (("codex", "agent"), ("nobody", "agent"), ("claude", "agent"), (None, "agent")):
            with self.subTest(agent=agent):
                status, body = self.json("POST", f"/api/projects/{project_id}/handoff", {"agent": agent})
                self.assertEqual((status, body.get("field")), (400, field))
        status, body = self.json("POST", f"/api/projects/{project_id}/handoff", {"agent": "local"})
        self.assertEqual((status, body["project"]["agent"], body["project"]["labels"]), (200, "local", "pending"))
        self.drain()
        self.assertEqual([w[1] for w in self.writes], [["update", "w-1", "--add-label", "agent:local",
                                                        "--remove-label", "agent:claude"]])
        self.assertEqual(self.labels["w-1"], ["usage:past-gate", "agent:local"])
        self.assertEqual(self.project(project_id)["labels"], "applied")
        self.json("POST", f"/api/projects/{project_id}/release", {})
        self.drain()
        self.assertEqual(self.labels["w-1"], [])  # the hand-off's pin is Vapula's too
        self.assertEqual(self.json("POST", f"/api/projects/{project_id}/handoff", {"agent": "claude"})[0], 409)
        self.assertEqual(self.json("POST", "/api/projects/p-000000000000/handoff", {"agent": "claude"})[0], 404)

    def scans(self):
        trigger = MagicMock()
        trigger.status.return_value = "starting"
        self.app.scan_trigger = trigger
        return trigger.request

    def test_a_hand_off_asks_for_one_scan_once_its_labels_are_written(self):
        # vap-4l0m: work starts within moments of the owner's change, not at the next timer pass.
        request = self.scans()
        _, body = self.start(drain=False)
        project_id = body["project"]["id"]
        request.assert_not_called()  # the scan must see the new labels
        self.drain()
        self.assertEqual(request.call_count, 1)
        self.json("POST", f"/api/projects/{project_id}/handoff", {"agent": "local"})
        self.json("PUT", f"/api/projects/{project_id}/usage-gate", {"past_usage_gate": "on"})
        self.assertEqual(request.call_count, 1)
        self.drain()  # both changes are one coalesced write, so one scan
        self.assertEqual(request.call_count, 2)
        self.assertEqual(self.project(project_id)["scan"], "starting")

    def test_a_failed_label_write_asks_for_no_scan(self):
        request = self.scans()
        with patch.object(self.app, "_write_project_labels", side_effect=RuntimeError("bd down")), \
                patch("builtins.print"):
            self.start()
        request.assert_not_called()

    def test_a_bead_pin_asks_for_a_scan(self):
        project_id = self.with_open_bead()
        request = self.scans()
        with patch("builtins.print"):
            self.assertEqual(self.pin(project_id, "w-1.2", "local")[0], 200)
        request.assert_called_once()

    def test_without_a_trigger_the_page_says_no_scan(self):
        project_id = self.start()[1]["project"]["id"]
        self.assertEqual(self.project(project_id)["scan"], "")

    def with_open_bead(self):
        self.ROWS = [*self.ROWS, {"id": "w-1.2", "title": "Parse", "status": "open", "issue_type": "task",
                                  "parent": "w-1"},
                     {"id": "w-1.3", "title": "Run", "status": "in_progress", "issue_type": "task", "parent": "w-1"},
                     {"id": "w-2.1", "title": "Other", "status": "open", "issue_type": "task", "parent": "w-2"}]
        self.labels.update({"w-1.2": [], "w-1.3": [], "w-2.1": []})
        return self.start(epics=["w-1"])[1]["project"]["id"]

    def pin(self, project_id, bead_id, agent):
        return self.json("POST", f"/api/projects/{project_id}/beads/{bead_id}/agent", {"agent": agent})

    def test_one_bead_is_given_to_another_agent_and_the_rest_of_its_epic_stays(self):
        project_id = self.with_open_bead()
        self.writes.clear()
        status, body = self.pin(project_id, "w-1.2", "local")
        self.assertEqual((status, body["bead"], body["agent"], body["before"], body["retried"]),
                         (200, "w-1.2", "local", None, False), body)
        self.assertEqual([w[1] for w in self.writes], [["update", "w-1.2", "--add-label", "agent:local"]])
        self.assertEqual(body["project"]["bead_pins"], {"w-1.2": "local"})
        self.assertEqual(self.labels["w-1"], ["agent:claude"])  # the epic keeps the project's agent
        _, page = self.json("GET", "/api/projects/repo?repo=o/r")  # read fresh, not from the cache
        self.assertEqual({b["id"]: b["agent"] for b in page["view"]["beads"]}["w-1.2"], "local")
        # Back to the epic's agent: the bead's own pin comes off and the project forgets it.
        status, body = self.pin(project_id, "w-1.2", None)
        self.assertEqual((status, body["before"], body["project"]["bead_pins"]), (200, "local", {}))
        self.assertEqual(self.labels["w-1.2"], [])

    def test_a_bead_pin_is_refused_for_running_foreign_or_unknown_beads(self):
        project_id = self.with_open_bead()
        self.writes.clear()
        for bead_id, agent, status in (("w-1.3", "local", 409), ("w-2.1", "local", 409), ("w-1", "local", 409),
                                       ("w-1.2", "codex", 400), ("w-1.2", "ghost", 400)):
            with self.subTest(bead=bead_id, agent=agent):
                self.assertEqual(self.pin(project_id, bead_id, agent)[0], status)
        self.assertEqual(self.json("POST", f"/api/projects/{project_id}/beads/w-1.2/agent", {})[0], 400)
        self.assertEqual(self.pin("p-000000000000", "w-1.2", "local")[0], 404)
        self.assertEqual(self.writes, [])
        self.failing.add("w-1.2")
        status, body = self.pin(project_id, "w-1.2", "local")
        self.assertEqual((status, body["error"]), (502, "bd timed out"))
        # Not knowing whether it landed, the project records it: a release skips a pin that is not there.
        self.assertEqual(self.project(project_id)["bead_pins"], {"w-1.2": "local"})
        self.failing.clear()
        self.json("POST", f"/api/projects/{project_id}/release", {})
        self.assertEqual(self.pin(project_id, "w-1.2", "local")[0], 409)  # releasing: no new pins

    def test_a_failed_bead_given_to_an_agent_is_tried_again_there(self):
        project_id = self.with_open_bead()
        self.labels["w-1.2"] = ["fleet:failed", "human"]
        status, body = self.pin(project_id, "w-1.2", "local")
        self.assertEqual((status, body["retried"], self.labels["w-1.2"]), (200, True, ["agent:local"]), body)
        self.assertEqual(body["project"]["bead_pins"], {"w-1.2": "local"})

    def test_the_owners_own_pin_is_not_taken_over_by_the_project(self):
        project_id = self.with_open_bead()
        self.labels["w-1.2"] = ["agent:local"]  # set by hand before
        self.writes.clear()
        status, body = self.pin(project_id, "w-1.2", "local")
        self.assertEqual((status, body["before"], body["project"]["bead_pins"], self.writes), (200, "local", {}, []))
        self.json("POST", f"/api/projects/{project_id}/release", {})
        self.drain()
        self.assertEqual(self.labels["w-1.2"], ["agent:local"])  # left as the owner set it

    def test_a_write_that_landed_before_bd_failed_is_still_recorded(self):
        project_id = self.with_open_bead()

        def landed_then_failed():  # bd wrote the label, then timed out answering
            self.after_write = lambda: None
            self.labels["w-1.2"].append("agent:local")
            raise RuntimeError("bd timed out")
        self.after_write = landed_then_failed
        status, _ = self.pin(project_id, "w-1.2", "local")
        self.assertEqual(status, 502)
        self.assertEqual(self.project(project_id)["bead_pins"], {"w-1.2": "local"})

    def test_a_release_during_the_pin_write_holds_that_bead_too(self):
        project_id = self.with_open_bead()

        def release_now():
            self.after_write = lambda: None
            self.json("POST", f"/api/projects/{project_id}/release", {})
        self.after_write = release_now
        status, body = self.pin(project_id, "w-1.2", "local")
        self.assertEqual(status, 409, body)
        self.assertEqual(self.project(project_id)["bead_pins"], {"w-1.2": "local"})
        self.drain()
        self.assertEqual((self.labels["w-1.2"], self.project(project_id)["state"]), (["fleet:held"], "released"))

    def test_a_hand_off_keeps_the_bead_pin_and_a_release_takes_it_off(self):
        project_id = self.with_open_bead()
        self.pin(project_id, "w-1.2", "local")
        self.json("POST", f"/api/projects/{project_id}/handoff", {"agent": "frontier"})
        self.drain()
        self.assertEqual((self.labels["w-1"], self.labels["w-1.2"]), (["agent:frontier"], ["agent:local"]))
        self.writes.clear()
        self.json("POST", f"/api/projects/{project_id}/release", {})
        self.drain()
        self.assertEqual([w[1] for w in self.writes], [["update", "w-1.2", "--add-label", "fleet:held"],
                                                       ["update", "w-1.3", "--add-label", "fleet:held"],
                                                       ["update", "w-1.2", "--remove-label", "agent:local"],
                                                       ["update", "w-1", "--remove-label", "agent:frontier"]])
        got = self.project(project_id)
        self.assertEqual((got["state"], got["bead_pins"]), ("released", {}))

    def plan(self, **body):
        return self.json("POST", "/api/projects/plan", {"repo": "o/r", "agent": "claude", "kind": "concept",
                                                        "text": "A calculator", **body})

    def test_a_spec_or_concept_starts_a_planning_chat_on_the_projects_agent(self):
        status, body = self.plan(past_usage_gate="on", approval=True)
        self.assertEqual(status, 201, body)
        project = body["project"]
        self.assertEqual({k: project[k] for k in ("repo", "database", "epics", "agent", "past_gate", "source", "state",
                                                  "needs_approval", "brief", "breakdown")},
                         {"repo": "o/r", "database": "watch", "epics": [], "agent": "claude", "past_gate": "on",
                          "source": "concept", "state": "planning", "needs_approval": True, "brief": "A calculator",
                          "breakdown": None})
        thread = self.store.thread(project["planning_thread"])
        self.assertEqual((thread["contact"], thread["past_gate"], thread["project_id"], thread["state"]),
                         ("claude", "on", project["id"], "queued"))
        self.assertEqual(project["planning"]["state"], "queued")
        self.assertTrue(self.wake.is_set())
        self.assertEqual((self.writes, self.queued), ([], []))  # no bead and no label is written while planning

    def test_a_plan_needs_a_kind_text_and_live_agent(self):
        for body, field in (({"kind": "beads"}, "kind"), ({"text": ""}, "text"), ({"text": "x" * 20001}, "text"),
                            ({"text": 3}, "text"), ({"agent": "codex"}, "agent"), ({"approval": "yes"}, "approval"),
                            ({"repo": "nope"}, "repo")):
            with self.subTest(body=body):
                status, reply = self.plan(**body)
                self.assertEqual((status, reply.get("field")), (400, field), reply)
        self.engine.git.settings.return_value = {}
        self.assertEqual(self.plan()[1].get("field"), "repo")
        self.assertEqual(self.store.projects(), [])

    def test_the_owner_answers_in_the_projects_chat(self):
        project = self.plan()[1]["project"]
        self.wake.clear()
        status, reply = self.json("POST", f"/api/projects/{project['id']}/messages", {"text": "bash"})
        self.assertEqual(status, 202, reply)
        self.engine.post_message.assert_called_once_with(project["planning_thread"], "bash")
        self.assertTrue(self.wake.is_set())
        self.engine.post_message.side_effect = ValueError("message must be 1-8000 characters")
        self.assertEqual(self.json("POST", f"/api/projects/{project['id']}/messages", {"text": ""})[0], 400)
        # Only a planning project has a chat.
        active = self.start()[1]["project"]
        self.assertEqual(self.json("POST", f"/api/projects/{active['id']}/messages", {"text": "x"})[0], 409)
        self.assertEqual(self.json("POST", "/api/projects/p-000000000000/messages", {"text": "x"})[0], 404)

    def test_the_chat_shows_owner_messages_and_planner_replies_in_order(self):
        project = self.plan()[1]["project"]
        self.store.record_project_plan(project["id"], breakdown={"summary": "One part", "questions": ["Which shell?"],
                                                                 "epics": []}, spec="# Calc", note="", turn=1)
        self.store.add_message(project["planning_thread"], "bash")
        self.store.set_state(project["planning_thread"], "planned", "the planner has questions for you")
        _, body = self.json("GET", f"/api/projects/{project['id']}")
        planning = body["project"]["planning"]
        self.assertEqual((planning["state"], planning["reason"]), ("planned", "the planner has questions for you"))
        self.assertEqual([(m["role"], m.get("text") or m.get("summary")) for m in planning["messages"]],
                         [("planner", "One part"), ("owner", "bash")])
        self.assertEqual(body["project"]["spec"], "# Calc")

    def test_releasing_a_planning_project_stops_its_chat_at_once(self):
        project = self.plan()[1]["project"]
        status, body = self.json("POST", f"/api/projects/{project['id']}/release", {})
        self.assertEqual((status, body["project"]["state"]), (200, "released"))
        self.engine.stop.assert_called_once_with(project["planning_thread"])
        self.assertEqual(self.queued, [])
        self.assertEqual(self.json("POST", f"/api/projects/{project['id']}/messages", {"text": "x"})[0], 409)

    def test_a_planning_projects_usage_gate_is_its_chats(self):
        project = self.plan()[1]["project"]
        status, body = self.json("PUT", f"/api/projects/{project['id']}/usage-gate", {"past_usage_gate": "off"})
        self.assertEqual((status, body["project"]["past_gate"]), (200, "off"))
        self.assertEqual(self.store.thread(project["planning_thread"])["past_gate"], "off")
        self.assertEqual(self.queued, [])  # no labels: it has no epics yet
        self.assertEqual(self.json("POST", f"/api/projects/{project['id']}/labels", {})[0], 409)
        self.assertEqual(self.json("POST", f"/api/projects/{project['id']}/handoff", {"agent": "local"})[0], 409)

    def test_a_project_reads_its_own_epics_live(self):
        _, body = self.start(epics=["w-1"])
        project_id = body["project"]["id"]
        status, body = self.json("GET", f"/api/projects/{project_id}")
        self.assertEqual((status, body["state"]), (200, "ok"))
        self.assertEqual([epic["id"] for epic in body["view"]["epics"]], ["w-1"])
        _, listed = self.json("GET", "/api/projects")
        self.assertEqual(listed["projects"][0]["run"], {"state": "queued", "usage_wait_until": None, "needs_owner": 0})
        self.app.project_beads = server.projects.BeadsCache(lambda database: (_ for _ in ()).throw(RuntimeError("down")))
        status, body = self.json("GET", f"/api/projects/{project_id}")
        self.assertEqual((status, body["state"], body["view"]), (200, "unavailable", None))
        self.assertIsNone(self.json("GET", "/api/projects")[1]["projects"][0]["run"])
        self.assertEqual(self.json("GET", "/api/projects/p-000000000000")[0], 404)


if __name__ == "__main__":
    unittest.main()


class ProjectCreateBeadsApiTests(unittest.TestCase):
    """E2: a planned breakdown written as beads by Vapula, then approved, revised or released."""
    call, json = ServerTests.call, ServerTests.json
    BREAKDOWN = {"summary": "s", "questions": [], "epics": [
        {"key": "core", "title": "Core", "description": "The core.", "children": [
            {"key": "lex", "title": "Lexer", "description": "Tokens.", "acceptance": "tests pass", "priority": 1,
             "depends_on": []},
            {"key": "parse", "title": "Parser", "description": "Trees.", "acceptance": "tests pass", "priority": 2,
             "depends_on": ["lex"]}]}]}
    ROWS = []

    def setUp(self):
        from test_vapula_projects import FakeBd
        ProjectStartApiTests.setUp(self)
        self.bd = FakeBd()
        for name, fake in (("attached", self.bd.attached),
                           ("run_existing_json", lambda database, args, actor=None: self.bd.read(args))):
            patcher = patch(f"vapula.server.server_beads.{name}", side_effect=fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        _, body = self.json("POST", "/api/projects/plan", {"repo": "o/r", "agent": "claude", "kind": "spec",
                                                           "text": "A calculator", "approval": True})
        self.project = body["project"]
        self.pid = self.project["id"]
        self.store.record_project_plan(self.pid, breakdown=self.BREAKDOWN, spec=None, note="", turn=1)
        self.store.set_state(self.project["planning_thread"], "planned", "breakdown ready")

    drain = ProjectStartApiTests.drain

    def post(self, action, body=None):
        return self.json("POST", f"/api/projects/{self.pid}/{action}", body or {})

    def row(self):
        return self.store.project(self.pid)

    def test_create_writes_pending_beads_and_waits_for_approval(self):
        status, body = self.post("create-beads")
        self.assertEqual((status, body["project"]["state"], body["project"]["writing"]), (202, "creating", True))
        self.drain()
        row = self.row()
        self.assertEqual(row["state"], "awaiting-approval")
        self.assertEqual(row["epics"], [row["plan_beads"]["core"]])
        self.assertTrue(all("plan:pending" in r["labels"] for r in self.bd.rows.values()))
        self.assertFalse(any(a[0] == "update" and "--add-label" in a and "agent:claude" in a for a, _, _ in self.bd.calls))
        # Approval: pins and override on the epic, then plan:pending off every bead.
        self.assertEqual(self.post("approve")[0], 200)
        self.drain()
        row = self.row()
        self.assertEqual((row["state"], row["labels"], row["plan_pending"]), ("active", "applied", False))
        self.assertTrue(all("plan:pending" not in r["labels"] for r in self.bd.rows.values()))
        self.assertIn(("vapula", ["update", row["epics"][0], "--add-label", "agent:claude"]),
                      [(actor, args) for args, actor, _ in self.bd.calls])
        pins = [i for i, (args, _, _) in enumerate(self.bd.calls) if "agent:claude" in args]
        cleared = [i for i, (args, _, _) in enumerate(self.bd.calls) if "--remove-label" in args]
        self.assertLess(max(pins), min(cleared))  # pinned before any bead is released to the fleet
        self.assertEqual(self.post("approve")[0], 409)

    def test_without_approval_pins_are_written_at_once(self):
        with self.store._connect() as db:
            db.execute("UPDATE projects SET needs_approval = 0 WHERE id = ?", (self.pid,))
        self.post("create-beads")
        self.drain()
        row = self.row()
        self.assertEqual((row["state"], row["labels"], row["plan_pending"]), ("active", "applied", False))
        self.assertTrue(all("plan:pending" not in r["labels"] for r in self.bd.rows.values()))

    def test_a_partial_create_is_recorded_and_its_retry_duplicates_nothing(self):
        self.bd.fail_on = {"Parser"}
        self.post("create-beads")
        self.drain()
        row = self.row()
        self.assertEqual((row["state"], row["labels"], [f["epic"] for f in row["labels_failed"]]),
                         ("creating", "partial", ["parse"]))
        self.bd.fail_on = set()
        self.assertEqual(self.post("labels")[0], 200)
        self.drain()
        self.assertEqual(self.row()["state"], "awaiting-approval")
        self.assertEqual(len(self.bd.rows), 3)

    def test_create_needs_a_finished_breakdown(self):
        self.store.set_state(self.project["planning_thread"], "planning")
        self.assertEqual(self.post("create-beads")[0], 409)  # the planner is still working
        self.store.set_state(self.project["planning_thread"], "planned")
        with self.store._connect() as db:
            db.execute("UPDATE projects SET breakdown_json = ? WHERE id = ?",
                       (json.dumps({"summary": "", "questions": ["q"], "epics": []}), self.pid))
        self.assertEqual(self.post("create-beads")[1].get("field"), "breakdown")
        self.assertEqual(self.json("POST", "/api/projects/p-000000000000/create-beads", {})[0], 404)

    def test_revise_returns_to_the_chat_and_the_next_create_reconciles(self):
        self.post("create-beads")
        self.drain()
        first = self.row()["plan_beads"]
        self.engine.post_message.reset_mock()
        status, body = self.post("revise", {"text": "drop the parser"})
        self.assertEqual((status, body["project"]["state"]), (200, "planning"))
        self.engine.post_message.assert_called_once_with(self.project["planning_thread"], "drop the parser")
        smaller = json.loads(json.dumps(self.BREAKDOWN))
        smaller["epics"][0]["children"] = smaller["epics"][0]["children"][:1]
        self.store.record_project_plan(self.pid, breakdown=smaller, spec=None, note="", turn=2)
        self.post("create-beads")
        self.drain()
        row = self.row()
        self.assertEqual(row["state"], "awaiting-approval")
        self.assertEqual(self.bd.rows[first["parse"]]["close_reason"], "dropped in planning")
        self.assertEqual(set(row["plan_beads"]), {"core", "lex"})
        self.assertEqual(len(self.bd.rows), 3)

    def test_releasing_an_unapproved_plan_closes_its_beads(self):
        self.post("create-beads")
        self.drain()
        status, body = self.post("release")
        self.assertEqual(body["project"]["state"], "releasing")
        self.engine.stop.assert_not_called()  # its chat is idle: nothing to stop
        self.drain()
        self.assertEqual(self.row()["state"], "released")
        self.assertEqual({r["status"] for r in self.bd.rows.values()}, {"closed"})
        self.assertEqual({r["close_reason"] for r in self.bd.rows.values()},
                         {"dropped: project released before its plan was approved"})

    def test_releasing_a_revised_plan_still_closes_the_beads_it_wrote(self):
        self.post("create-beads")
        self.drain()
        self.post("revise")
        status, body = self.post("release")
        self.assertEqual(body["project"]["state"], "releasing")
        self.engine.stop.assert_called_once_with(self.project["planning_thread"])
        self.drain()
        self.assertEqual(self.row()["state"], "released")
        self.assertEqual({r["status"] for r in self.bd.rows.values()}, {"closed"})

    def test_an_approved_plan_releases_like_any_project(self):
        self.post("create-beads")
        self.drain()
        self.post("approve")
        self.drain()
        self.post("release")
        self.drain()
        self.assertEqual(self.row()["state"], "released")
        self.assertEqual({r["status"] for r in self.bd.rows.values()}, {"open"})
        self.assertFalse(any("agent:claude" in r["labels"] for r in self.bd.rows.values()))

    def once(self, action):
        def hook(bead_id):
            self.bd.after_create = lambda bead_id: None
            self.post(action)
        self.bd.after_create = hook

    def test_releasing_during_the_first_create_closes_its_beads(self):
        self.post("create-beads")
        self.once("release")  # while the write runs, so before it recorded anything
        self.drain()
        self.assertEqual(self.row()["state"], "released")
        self.assertEqual(len(self.bd.rows), 3)
        self.assertEqual({r["status"] for r in self.bd.rows.values()}, {"closed"})

    def test_a_revise_during_the_first_create_then_a_release_closes_its_beads(self):
        self.post("create-beads")
        self.once("revise")
        self.drain()  # the revise lands mid-write: its beads are still recorded
        self.assertEqual(self.row()["state"], "planning")
        self.assertEqual(set(self.row()["plan_beads"]), {"core", "lex", "parse"})
        with self.store._connect() as db:  # even a record that was lost: found by external ref
            db.execute("UPDATE projects SET plan_beads_json = '{}' WHERE id = ?", (self.pid,))
        self.assertEqual(self.post("release")[1]["project"]["state"], "releasing")
        self.drain()
        self.assertEqual(self.row()["state"], "released")
        self.assertEqual({r["status"] for r in self.bd.rows.values()}, {"closed"})

    def test_a_release_after_approval_but_before_the_pins_landed_closes_the_pending_beads(self):
        self.post("create-beads")
        self.drain()
        self.post("approve")
        self.post("release")  # the approval's write has not run
        self.drain()
        row = self.row()
        self.assertEqual((row["state"], row["plan_pending"]), ("released", False))
        self.assertEqual({r["status"] for r in self.bd.rows.values()}, {"closed"})
        self.assertFalse(any("plan:pending" in r["labels"] and r["status"] != "closed" for r in self.bd.rows.values()))


class PendingBeadsApiTests(unittest.TestCase):
    """vap-acjf: plan:pending beads no planning chat owns (review themes), approved or dismissed from
    the Projects page with the owner's session."""
    call, json = ServerTests.call, ServerTests.json
    ROWS = []

    def setUp(self):
        from test_vapula_projects import FakeBd
        ProjectStartApiTests.setUp(self)
        self.bd = FakeBd()
        for name, fake in (("attached", self.bd.attached),
                           ("run_existing_json", lambda database, args, actor=None: self.bd.read(args))):
            patcher = patch(f"vapula.server.server_beads.{name}", side_effect=fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.bd.add("w-7", title="Theme: wrap long lines", labels=["review-theme", "plan:pending"])
        _, body = self.json("POST", "/api/projects/plan", {"repo": "o/r", "agent": "claude", "kind": "spec",
                                                           "text": "A calculator", "approval": True})
        self.pid = body["project"]["id"]
        self.bd.add("w-8", title="Planned", labels=["plan:pending"], external_ref=f"vapula-project:{self.pid}:lex")

    def listed(self):
        status, body = self.json("GET", "/api/projects/repo?repo=o/r")
        self.assertEqual(status, 200, body)
        return [item["id"] for item in body["view"]["pending_approval"]]

    def act(self, action, bead="w-7", repo="o/r"):
        return self.json("POST", f"/api/projects/pending/{action}", {"repo": repo, "bead": bead})

    def test_owner_session_is_required(self):
        for action in ("approve", "dismiss"):
            with self.subTest(action=action):
                self.assertEqual(self.call("POST", f"/api/projects/pending/{action}", {}, auth=False)[0], 401)
                status, _, _ = self.app.handle("POST", f"/api/v1/projects/pending/{action}",
                                               {"Authorization": "Bearer nope"}, b"{}")
                self.assertIn(status, (401, 403, 404))
        self.assertEqual(self.bd.calls, [])

    def test_the_repository_view_lists_beads_no_planning_chat_owns(self):
        self.assertEqual(self.listed(), ["w-7"])

    def test_approve_takes_plan_pending_off_and_the_page_sees_it_at_once(self):
        self.listed()  # cached
        status, body = self.act("approve")
        self.assertEqual((status, body), (200, {"bead": "w-7", "state": "approved"}))
        self.assertEqual(self.bd.rows["w-7"]["labels"], ["review-theme"])
        self.assertEqual(self.listed(), [])

    def test_dismiss_closes_the_bead(self):
        status, body = self.act("dismiss")
        self.assertEqual((status, body), (200, {"bead": "w-7", "state": "dismissed"}))
        self.assertEqual((self.bd.rows["w-7"]["status"], self.bd.rows["w-7"]["close_reason"]),
                         ("closed", "dismissed by owner"))
        self.assertEqual(self.listed(), [])

    def test_a_planning_chats_bead_is_refused(self):
        status, body = self.act("approve", bead="w-8")
        self.assertEqual(status, 409)
        self.assertIn("planning chat", body["error"])
        self.assertEqual(self.bd.rows["w-8"]["labels"], ["plan:pending"])

    def test_bad_input_is_refused(self):
        for bead, repo, field in (("--all", "o/r", "bead"), ("", "o/r", "bead"), (None, "o/r", "bead"),
                                  ("w-7", "nope", "repo")):
            with self.subTest(bead=bead, repo=repo):
                status, body = self.act("approve", bead=bead, repo=repo)
                self.assertEqual((status, body["field"]), (400, field))
        self.assertEqual(self.bd.calls, [])

    def test_a_beads_server_error_is_shown_not_raised(self):
        self.bd.fail_on = {"w-7"}
        status, body = self.act("dismiss")
        self.assertEqual(status, 502)
        self.assertEqual(body["error"], "bd failed: bd timed out")
        self.assertEqual(self.bd.rows["w-7"]["status"], "open")
