"""Team jobs over the Messenger HTTP API, tested through App.handle without sockets."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import broker_client
from messenger import agents, config, server
from messenger.config import Config
from messenger.store import JobLimit, Store
from settings_fixture import SAMPLE, write_settings
from team_fixture import TEAM, piece


class ServerCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        no_broker = patch.object(broker_client, "SOCKET", Path(self.dir.name) / "no-broker.sock")
        no_broker.start()
        self.addCleanup(no_broker.stop)
        self.settings_path = Path(self.dir.name) / "fleet.json"
        write_settings(self.settings_path)
        self.store = Store(Path(self.dir.name) / "m.db")
        self.cfg = agents.LiveConfig(Config((), ("o/r",), config.hash_password("pw"), 2), self.settings_path)
        self.engine = MagicMock()
        self.engine.post_message.return_value = "queued"
        self.wake = threading.Event()
        self.app = server.App(self.cfg, self.store, self.engine, wake=self.wake, ui_dir=None,
                              can_write=lambda repo: repo.startswith("o/"), settings_path=self.settings_path)
        status, headers, _ = self.app.handle("POST", "/login", {"Content-Type": "application/json"},
                                             json.dumps({"password": "pw"}).encode())
        self.assertEqual(status, 200)
        self.cookie = headers["Set-Cookie"].split(";")[0]

    def json(self, method, path, body=None):
        headers = {"Content-Type": "application/json", "Cookie": self.cookie}
        raw = json.dumps(body).encode() if body is not None else b""
        status, _, payload = self.app.handle(method, path, headers, raw)
        return status, json.loads(payload or b"null")

    def create(self, **body):
        return self.json("POST", "/api/threads", {"kind": "team", "instruction": "x", "repos": ["o/r"], **body})


class TeamApiTests(ServerCase):
    def test_creating_a_team_job_uses_the_default_team(self):
        status, body = self.create(instruction="Add co-op", repos=["o/r", "o/kit"])
        self.assertEqual(status, 201)
        self.assertTrue(self.wake.is_set())
        thread = body["thread"]
        self.assertEqual((thread["kind"], thread["state"], thread["readonly"]), ("team", "queued", False))
        detail = self.json("GET", f"/api/threads/{thread['id']}")[1]
        self.assertEqual(detail["repos"], ["o/r", "o/kit"])
        self.assertEqual(detail["team"], SAMPLE["team"])
        self.assertEqual(detail["team"]["max_parallel"], 2)
        self.assertEqual((detail["pieces"], detail["reviews"], detail["lead_runs"], detail["final_rounds"]),
                         ([], [], 0, 0))

    def test_a_chosen_team_is_kept(self):
        status, body = self.create(team=dict(TEAM))
        self.assertEqual(status, 201)
        self.assertEqual(self.store.team(self.store.thread(body["thread"]["id"])), TEAM)

    def test_bad_input_names_the_field(self):
        cases = [({"instruction": "", "repos": ["o/r"]}, "instruction"),
                 ({"instruction": "x" * 20_001, "repos": ["o/r"]}, "instruction"),
                 ({"instruction": "x", "repos": []}, "repos"),
                 ({"instruction": "x", "repos": "o/r"}, "repos"),
                 ({"instruction": "x", "repos": ["o/r"] * 6}, "repos"),
                 ({"instruction": "x", "repos": ["o/r", "o/r"]}, "repos"),
                 ({"instruction": "x", "repos": [7]}, "repos"),
                 ({"instruction": "x", "repos": ["not a repo"]}, "repos"),
                 ({"instruction": "x", "repos": ["nope/repo"]}, "repos"),
                 ({"instruction": "x", "repos": ["o/r"], "team": {"lead": "ghost"}}, "team"),
                 ({"instruction": "x", "repos": ["o/r"], "team": dict(SAMPLE["team"], lead="ghost")}, "team.lead"),
                 ({"instruction": "x", "repos": ["o/r"], "team": dict(SAMPLE["team"], max_parallel=9)},
                  "team.max_parallel")]
        for payload, field in cases:
            with self.subTest(field=field, payload=str(payload)[:80]):
                status, body = self.json("POST", "/api/threads", {"kind": "team", **payload})
                self.assertEqual((status, body.get("field")), (400, field))
                self.assertTrue(body["error"])
        status, body = self.json("POST", "/api/threads", {"instruction": "x", "repos": ["o/r"]})
        self.assertEqual((status, body.get("field")), (400, "kind"))
        self.assertEqual(self.store.team_threads(), [])
        self.assertFalse(self.wake.is_set())

    def test_listing_team_jobs_leaves_the_chat_list_alone(self):
        self.store.create_direct("local", "o/r", "chat")
        first = self.create()[1]["thread"]["id"]
        second = self.create()[1]["thread"]["id"]
        status, body = self.json("GET", "/api/threads?kind=team")
        self.assertEqual(status, 200)
        self.assertEqual([t["id"] for t in body["threads"]], [second, first])
        self.assertTrue(all(not t["readonly"] for t in body["threads"]))
        chats = self.json("GET", "/api/contacts/local/threads")[1]
        self.assertEqual([t["kind"] for t in chats], ["direct"])
        self.assertEqual(self.json("GET", "/api/threads")[0], 400)

    def test_the_team_list_counts_merged_pieces(self):
        job = self.create()[1]["thread"]["id"]
        empty = self.create()[1]["thread"]["id"]
        self.store.add_pieces(job, [piece("p1"), piece("p2"), piece("p3")])
        self.store.update_piece(job, "p1", state="merged")
        listed = {t["id"]: t for t in self.json("GET", "/api/threads?kind=team")[1]["threads"]}
        self.assertEqual((listed[job]["pieces_merged"], listed[job]["pieces_total"]), (1, 3))
        self.assertEqual((listed[empty]["pieces_merged"], listed[empty]["pieces_total"]), (0, 0))

    def test_changing_the_team_wakes_the_lead(self):
        job = self.create()[1]["thread"]
        self.wake.clear()
        team = dict(self.json("GET", f"/api/threads/{job['id']}")[1]["team"], max_parallel=1)
        status, body = self.json("PUT", f"/api/threads/{job['id']}/team", {"team": team, "repos": ["o/r", "o/kit"]})
        self.assertEqual(status, 200)
        self.assertEqual(body["thread"]["id"], job["id"])
        row = self.store.thread(job["id"])
        self.assertEqual((self.store.team(row)["max_parallel"], self.store.repos(row)), (1, ["o/r", "o/kit"]))
        self.assertIn("team-changed", self.store.checkpoints(job["id"]))
        self.assertTrue(self.wake.is_set())

    def test_changing_the_team_is_checked_like_creating_one(self):
        job = self.create()[1]["thread"]["id"]
        status, body = self.json("PUT", f"/api/threads/{job}/team",
                                 {"team": dict(SAMPLE["team"], builders=["ghost"]), "repos": ["o/r"]})
        self.assertEqual((status, body["field"]), (400, "team.builders.0"))
        self.assertEqual(self.store.checkpoints(job), [])

    def test_a_repository_with_unfinished_pieces_stays_on_the_job(self):
        job = self.create(repos=["o/r", "o/kit"])[1]["thread"]["id"]
        self.store.add_pieces(job, [piece("p1", "o/kit"), piece("p2", "o/kit")])
        self.store.update_piece(job, "p1", state="merged")
        put = {"team": dict(SAMPLE["team"]), "repos": ["o/r"]}
        status, body = self.json("PUT", f"/api/threads/{job}/team", put)
        self.assertEqual((status, body["field"]), (400, "repos"))
        self.assertIn("o/kit", body["error"])
        self.assertEqual(self.store.repos(self.store.thread(job)), ["o/r", "o/kit"])
        self.store.update_piece(job, "p2", state="cancelled")  # finished pieces do not hold a repository
        self.assertEqual(self.json("PUT", f"/api/threads/{job}/team", put)[0], 200)

    def test_only_an_unfinished_team_job_changes_its_team(self):
        chat = self.store.create_direct("local", "o/r", "chat")
        put = {"team": dict(SAMPLE["team"]), "repos": ["o/r"]}
        self.assertEqual(self.json("PUT", f"/api/threads/{chat}/team", put)[0], 404)
        self.assertEqual(self.json("PUT", "/api/threads/j-000000000000/team", put)[0], 404)
        job = self.create()[1]["thread"]["id"]
        for final in ("merged", "failed"):
            with self.subTest(final=final):
                self.store.set_state(job, final)
                self.assertEqual(self.json("PUT", f"/api/threads/{job}/team", put)[0], 409)
        self.assertEqual(self.store.checkpoints(job), [])

    def test_messages_reach_team_jobs(self):
        job = self.create()[1]["thread"]
        status, _ = self.json("POST", f"/api/threads/{job['id']}/messages", {"text": "hello"})
        self.assertEqual(status, 202)
        self.engine.post_message.assert_called_once_with(job["id"], "hello")

    def test_a_finished_team_job_takes_no_messages(self):
        job = self.create()[1]["thread"]["id"]
        for final in ("merged", "failed"):
            with self.subTest(final=final):
                self.store.set_state(job, final)
                status, body = self.json("POST", f"/api/threads/{job}/messages", {"text": "hello"})
                self.assertEqual((status, body["error"]), (409, "this job has finished"))
        self.engine.post_message.assert_not_called()

    def test_detail_lists_pieces_and_reviews(self):
        job = self.create()[1]["thread"]["id"]
        self.store.add_pieces(job, [piece("p1"), piece("p2", deps=["p1"])])
        self.store.update_piece(job, "p1", state="review", branch="team/p1", pr_number=4, pr_url="u")
        self.store.add_review(job, "p1", "piece", 1, "claude", "opus", "changes", ["fix it"])
        detail = self.json("GET", f"/api/threads/{job}")[1]
        self.assertEqual(detail["pieces"][0].pop("state_changed_at"), self.store.piece(job, "p1")["state_changed_at"])
        self.assertTrue(self.store.piece(job, "p1")["state_changed_at"])
        self.assertEqual(detail["pieces"][0], {
            "id": "p1", "repo": "o/r", "title": "Piece p1", "description": "build p1", "acceptance": "p1 works",
            "builder": "local", "depends_on": [], "state": "review", "note": "", "branch": "team/p1",
            "pr_number": 4, "pr_url": "u", "review_rounds": 0, "rebases": 0})
        self.assertEqual(detail["pieces"][1]["depends_on"], ["p1"])
        self.assertEqual(detail["reviews"], [{"piece_id": "p1", "kind": "piece", "round": 1, "agent": "claude",
                                              "model": "opus", "verdict": "changes", "notes": ["fix it"]}])

    def test_events_carry_piece_and_role(self):
        job = self.store.create_team("o/r", "x", dict(TEAM), ["o/r"])
        self.store.add_events(job, [{"id": "e1", "timestamp": "2026-10-07T10:00:00"}], piece_id="p1", role="builder")
        item = self.json("GET", f"/api/threads/{job}/events")[1]["items"][0]
        self.assertEqual((item["piece_id"], item["role"]), ("p1", "builder"))
        chat = self.store.create_direct("local", "o/r", "chat")
        self.store.add_events(chat, [{"id": "e2"}])
        item = self.json("GET", f"/api/threads/{chat}/events")[1]["items"][0]
        self.assertEqual((item["piece_id"], item["role"]), ("", ""))

    def test_stream_frames_carry_piece_and_role(self):
        job = self.store.create_team("o/r", "x", dict(TEAM), ["o/r"])
        self.store.add_events(job, [{"id": "e1"}], piece_id="p1", role="piece-review")
        frames, ticks = [], iter(range(2))
        with patch("messenger.server.time.sleep"):
            self.app.stream(job, 0, frames.append, lambda: next(ticks) < 1)
        event = next(f for f in frames if f and f["type"] == "event")
        self.assertEqual((event["piece_id"], event["role"]), ("p1", "piece-review"))
        thread = next(f for f in frames if f and f["type"] == "thread")["thread"]
        self.assertEqual((thread["kind"], thread["repos"]), ("team", ["o/r"]))

    def test_team_and_direct_jobs_share_one_open_limit(self):
        self.store.create_team("o/r", "x", dict(TEAM), ["o/r"], api_client="ci", client_ref="a", max_open=2)
        self.store.create_job("ci", "b", "local", "o/r", "y", "", 2)
        with self.assertRaises(JobLimit):
            self.store.create_team("o/r", "z", dict(TEAM), ["o/r"], api_client="ci", client_ref="c", max_open=2)
        with self.assertRaises(JobLimit):
            self.store.create_job("ci", "d", "local", "o/r", "y", "", 2)
        self.store.create_team("o/r", "w", dict(TEAM), ["o/r"], api_client="other", max_open=2)


if __name__ == "__main__":
    unittest.main()
