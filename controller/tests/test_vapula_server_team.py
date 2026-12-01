"""Team jobs over Vapula HTTP API, tested through App.handle without sockets."""

from __future__ import annotations

import http.client
import io
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import broker_client
from vapula import agents, config, gitea, server
from vapula.gitea import GiteaError
from vapula.config import Config
from vapula.store import JobLimit, Store
from settings_fixture import SAMPLE, write_settings
from team_fixture import TEAM, TeamCase, piece
from test_vapula_jobapi import TOKEN, client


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
        self.cfg = agents.LiveConfig(Config((), ("o/r",), config.hash_password("pw")), self.settings_path)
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


class BlankRepositoryJobTests(TeamCase):
    """The owner API and actual team runner create a repository before the lead starts."""

    def setUp(self):
        super().setUp()
        owner = agents.LiveConfig(Config((), ("o/r", "o/kit"), config.hash_password("pw")),
                                  self.root / "fleet.json")
        self.app = server.App(owner, self.store, self.eng, wake=threading.Event(), ui_dir=None,
                              can_write=lambda repo: repo in {"o/r", "o/kit"},
                              settings_path=self.root / "fleet.json")
        status, headers, _ = self.app.handle("POST", "/login", {"Content-Type": "application/json"},
                                             b'{"password":"pw"}')
        self.assertEqual(status, 200)
        self.cookie = headers["Set-Cookie"].split(";")[0]

    def submit(self):
        status, _, raw = self.app.handle("POST", "/api/threads",
                                         {"Content-Type": "application/json", "Cookie": self.cookie},
                                         json.dumps({"kind": "team", "instruction": "Build acmeorg-status",
                                                     "repos": [], "epic_mode": True}).encode())
        self.assertEqual(status, 201, raw)
        self.job = json.loads(raw)["thread"]["id"]
        return self.store.thread(self.job)

    def test_blank_repository_is_created_and_used_by_the_lead(self):
        self.assertEqual((self.submit()["repo"], Store.repos(self.thread())), ("", []))
        self.tick()
        job = self.thread()
        self.assertTrue(job["repo"].startswith("fleet/build-acmeorg-status-"))
        self.assertEqual(Store.repos(job), [job["repo"]])
        self.assertEqual((job["repo_created"], job["state"]), (1, "leading"))
        self.git.create_org_repo.assert_called_once_with("fleet", job["repo"].split("/", 1)[1],
                                                         f"fleet thread {self.job}")
        self.git.ensure_branch.assert_called_once_with(job["repo"], "integration")
        self.assertIn(job["repo"], self.launch.call_args.args[1])
        self.assertEqual(self.live("lead")["role"], "lead")
        self.lead_says({"plan_epics": [{"id": "e1", "title": "Checker", "description": "probe targets",
                                          "acceptance": "checks work"}]},
                       {"add_pieces": [piece("p1", repo=job["repo"])],
                        "serial_reason": "This scoped checker is one atomic piece of work."})
        self.assertEqual(self.store.piece(self.job, "p1")["repo"], job["repo"])
        self.assertEqual(self.live("builder", "p1")["role"], "builder")

    def test_lost_database_write_adopts_only_the_repo_marked_for_this_job(self):
        self.submit()
        with patch.object(self.store, "set_team_repo", side_effect=OSError("database unavailable")):
            self.tick()
        self.assertEqual((self.thread()["repo"], Store.repos(self.thread())), ("", []))
        self.git.create_org_repo.side_effect = GiteaError(422, "name exists")
        self.git.request.return_value = {"description": f"fleet thread {self.job}"}
        self.tick()
        self.assertEqual(self.thread()["state"], "leading")
        self.assertEqual(self.git.create_org_repo.call_args_list[0], self.git.create_org_repo.call_args_list[1])
        self.assertEqual(Store.repos(self.thread()), [self.thread()["repo"]])

    def test_existing_name_without_this_jobs_marker_uses_another_name(self):
        self.submit()
        self.git.create_org_repo.side_effect = [GiteaError(409, "name exists"), {"full_name": "unused"}]
        self.git.request.return_value = {"description": "another job"}
        self.tick()
        self.assertEqual(self.thread()["state"], "leading")
        self.assertEqual(self.git.create_org_repo.call_count, 2)
        self.assertNotEqual(self.git.create_org_repo.call_args_list[0].args[1],
                            self.git.create_org_repo.call_args_list[1].args[1])

    def test_retry_after_creation_failures_creates_the_repo_before_leading(self):
        self.submit()
        self.eng._failures[self.job] = (4, self.eng.clock() - 2000)
        self.git.create_org_repo.side_effect = GiteaError(403, "org unavailable")
        self.tick()
        self.assertEqual(self.thread()["state"], "needs-you")
        self.git.create_org_repo.side_effect = None
        self.eng.retry(self.job)
        self.eng.team.tick()
        self.assertEqual(self.thread()["state"], "leading")
        self.assertEqual(Store.repos(self.thread()), [self.thread()["repo"]])
        self.assertIsNotNone(self.live("lead"))

    def test_lost_write_after_fallback_adopts_the_same_repository(self):
        self.submit()
        marker = f"fleet thread {self.job}"
        self.git.create_org_repo.side_effect = [GiteaError(409, "first name taken"), {},
                                                GiteaError(409, "first name taken"),
                                                GiteaError(422, "fallback already created")]
        self.git.request.side_effect = [{"description": "another job"}, {"description": "another job"},
                                        {"description": marker}]
        with patch.object(self.store, "set_team_repo", side_effect=OSError("database unavailable")):
            self.tick()
        self.assertEqual(self.thread()["repo"], "")
        self.tick()
        names = [call.args[1] for call in self.git.create_org_repo.call_args_list]
        self.assertEqual(names[0], names[2])
        self.assertEqual(names[1], names[3])
        self.assertNotEqual(names[0], names[1])
        self.assertEqual(Store.repos(self.thread()), [self.thread()["repo"]])


class TeamApiTests(ServerCase):
    def test_contacts_show_frontier_fallback_model_before_job_starts(self):
        raw = json.loads(self.settings_path.read_text())
        next(a for a in raw["agents"] if a["id"] == "frontier")["engine"]["fallback_model"] = "test-local-model"
        self.settings_path.write_text(json.dumps(raw))
        contacts = self.json("GET", "/api/contacts")[1]
        self.assertEqual(next(c for c in contacts if c["id"] == "frontier")["fallback_model"],
                         "test-local-model")

    def test_detail_shows_the_actual_models_used_by_team_roles(self):
        job = self.create()[1]["thread"]["id"]
        self.store.add_pieces(job, [piece("p1")])
        for role, piece_id, agent, model in (("lead", "", "frontier", "test-local-model"),
                                             ("builder", "p1", "local", "test-local-model"),
                                             ("piece-review", "p1", "local", "test-local-model")):
            self.store.new_attempt(job, "team/test", "/w", "local", model=model,
                                   piece_id=piece_id, role=role, agent=agent)
        detail = self.json("GET", f"/api/threads/{job}")[1]
        self.assertEqual([(a["role"], a["agent"], a["provider"], a["model"])
                          for a in detail["team_attempts"]],
                         [("lead", "frontier", "local", "test-local-model"),
                          ("builder", "local", "local", "test-local-model"),
                          ("piece-review", "local", "local", "test-local-model")])

    def test_detail_keeps_every_builder_model_that_contributed_to_a_piece(self):
        # A retried build that switched models still counts the earlier model, so a
        # reviewer on that model is flagged as sharing the builder's model.
        job = self.create()[1]["thread"]["id"]
        self.store.add_pieces(job, [piece("p1")])
        for role, model in (("builder", "test-local-model"), ("builder", "claude-opus"),
                            ("builder", "claude-opus"), ("piece-review", "test-local-model"),
                            ("piece-review", "gpt-5")):
            self.store.new_attempt(job, "team/test", "/w", "local", model=model,
                                   piece_id="p1", role=role, agent="local")
        detail = self.json("GET", f"/api/threads/{job}")[1]
        self.assertEqual(sorted((a["role"], a["model"]) for a in detail["team_attempts"]),
                         [("builder", "claude-opus"), ("builder", "test-local-model"),
                          ("piece-review", "gpt-5")])

    def test_real_gitea_client_search_create_then_start_team(self):
        class Reply(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        created = False
        calls = []

        def fake_gitea(req, timeout):
            nonlocal created
            path = req.full_url.removeprefix("https://git.example/api/v1")
            calls.append((req.get_method(), path))
            if path.startswith("/repos/search?"):
                data = {"ok": True, "data": []}
            elif path == "/repos/fleet/new-docs":
                if not created:
                    raise urllib.error.HTTPError(req.full_url, 404, "missing", {}, io.BytesIO(b""))
                data = {"full_name": "fleet/new-docs", "permissions": {"push": True}}
            elif path == "/orgs/fleet/repos" and req.get_method() == "POST":
                payload = json.loads(req.data)
                self.assertEqual((payload["name"], payload["private"]), ("new-docs", True))
                created = True
                data = {"full_name": "fleet/new-docs"}
            else:
                self.fail(f"unexpected Gitea request: {req.get_method()} {path}")
            return Reply(json.dumps(data).encode())

        self.engine.git = gitea.Client("https://git.example", "TOKEN")
        self.app.can_write = self.engine.git.can_write
        with patch("urllib.request.urlopen", side_effect=fake_gitea):
            status, body = self.json("GET", "/api/repositories/resolve?q=new-docs")
            self.assertEqual((status, body["create_target"]), (200, "fleet/new-docs"))
            self.assertFalse(created)
            self.assertEqual(self.json("POST", "/api/repositories", {"name": "new-docs"}),
                             (201, {"repo": "fleet/new-docs"}))
            status, body = self.create(repos=["fleet/new-docs"])
            self.assertEqual(status, 201)
            self.assertEqual(self.json("GET", f"/api/threads/{body['thread']['id']}")[1]["repos"],
                             ["fleet/new-docs"])
        self.assertTrue(created)
        self.assertTrue(self.wake.is_set())
        self.assertIn(("POST", "/orgs/fleet/repos"), calls)

    def test_repository_lookup_does_not_create_and_can_feed_team_job(self):
        self.engine.git.find_writable_repos.return_value = ["o/team-lab-docs"]
        status, body = self.json("GET", "/api/repositories/resolve?q=team-lab-docs")
        self.assertEqual((status, body), (200, {"matches": ["o/team-lab-docs"], "create_target": None}))
        self.engine.git.create_org_repo.assert_not_called()
        status, body = self.create(repos=[body["matches"][0]])
        self.assertEqual(status, 201)
        self.assertEqual(self.json("GET", f"/api/threads/{body['thread']['id']}")[1]["repos"],
                         ["o/team-lab-docs"])

    def test_missing_repository_requires_separate_creation_request(self):
        self.engine.git.find_writable_repos.return_value = []
        self.engine.git.repo_exists.return_value = False
        self.engine.git.create_org_repo.return_value = {"full_name": "fleet/new-docs"}
        self.app.can_write = lambda repo: repo == "fleet/new-docs"
        status, body = self.json("GET", "/api/repositories/resolve?q=new-docs")
        self.assertEqual((status, body), (200, {"matches": [], "create_target": "fleet/new-docs"}))
        self.engine.git.create_org_repo.assert_not_called()
        status, body = self.json("POST", "/api/repositories", {"name": "new-docs"})
        self.assertEqual((status, body), (201, {"repo": "fleet/new-docs"}))
        self.engine.git.create_org_repo.assert_called_once()
        status, body = self.create(repos=["fleet/new-docs"])
        self.assertEqual(status, 201)
        self.assertEqual(self.json("GET", f"/api/threads/{body['thread']['id']}")[1]["repos"],
                         ["fleet/new-docs"])

    def test_lookup_failure_never_offers_creation(self):
        self.engine.git.find_writable_repos.side_effect = GiteaError(502, "down")
        status, body = self.json("GET", "/api/repositories/resolve?q=new-docs")
        self.assertEqual(status, 502)
        self.assertNotIn("create_target", body)
        self.assertEqual(self.json("POST", "/api/repositories", {"name": "new-docs"})[0], 502)
        self.engine.git.create_org_repo.assert_not_called()

    def test_creation_refuses_a_new_match_or_existing_target(self):
        self.engine.git.find_writable_repos.return_value = ["o/new-docs"]
        self.assertEqual(self.json("POST", "/api/repositories", {"name": "new-docs"})[0], 409)
        self.engine.git.find_writable_repos.return_value = []
        self.engine.git.repo_exists.return_value = True
        self.assertEqual(self.json("POST", "/api/repositories", {"name": "new-docs"})[0], 409)
        self.engine.git.create_org_repo.assert_not_called()

    def test_creating_a_team_job_uses_the_default_team(self):
        status, body = self.create(instruction="Add co-op", repos=["o/r", "o/kit"])
        self.assertEqual(status, 201)
        self.assertTrue(self.wake.is_set())
        thread = body["thread"]
        self.assertEqual((thread["kind"], thread["state"], thread["readonly"]), ("team", "queued", False))
        detail = self.json("GET", f"/api/threads/{thread['id']}")[1]
        self.assertEqual(detail["repos"], ["o/r", "o/kit"])
        self.assertEqual(detail["team"], SAMPLE["team"])
        self.assertEqual(detail["team"]["max_parallel"], 3)
        self.assertEqual((detail["pieces"], detail["reviews"], detail["lead_runs"], detail["final_rounds"]),
                         ([], [], 0, 0))

    def test_a_chosen_team_is_kept(self):
        status, body = self.create(team=dict(TEAM))
        self.assertEqual(status, 201)
        self.assertEqual(self.store.team(self.store.thread(body["thread"]["id"])), TEAM)

    def test_bad_input_names_the_field(self):
        cases = [({"instruction": "", "repos": ["o/r"]}, "instruction"),
                 ({"instruction": "x" * 20_001, "repos": ["o/r"]}, "instruction"),
                 ({"instruction": "x"}, "repos"),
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
        with patch.object(self.store, "pieces", side_effect=AssertionError("one query per job")):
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

    def test_an_agent_on_an_open_team_job_cannot_be_deleted(self):
        long = "Rebuild the billing exporter so every invoice carries its tax lines and totals " * 2
        open_job = self.store.create_team("o/r", long, dict(TEAM), ["o/r"])
        done = self.store.create_team("o/r", "old work", dict(TEAM), ["o/r"])
        self.store.set_state(done, "merged")
        other = self.store.create_team("o/r", "no codex", {**TEAM, "builders": ["local"]}, ["o/r"])
        status, body = self.json("DELETE", "/api/agents/codex")
        self.assertEqual(status, 409)
        self.assertIn(open_job, body["error"])
        self.assertIn(long[:40], body["error"])
        self.assertNotIn(long, body["error"])
        self.assertNotIn(done, body["error"])
        self.assertNotIn(other, body["error"])
        self.assertIsNotNone(self.cfg.contact("codex"))
        self.store.set_state(open_job, "failed")  # a finished job does not hold its agents
        self.assertEqual(self.json("DELETE", "/api/agents/codex")[0], 204)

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
        for role, agent in (("builder", "local"), ("builder", "codex"), ("piece-review", "claude"), ("builder", ""),
                            ("piece-review", "local")):
            attempt = self.store.new_attempt(job, "team/p1", "/w", "local", piece_id="p1", role=role, agent=agent)
        self.store.update_attempt(attempt, status="launch-failed")  # it never reviewed, so it is not listed
        detail = self.json("GET", f"/api/threads/{job}")[1]
        self.assertEqual(detail["pieces"][0].pop("state_changed_at"), self.store.piece(job, "p1")["state_changed_at"])
        self.assertTrue(self.store.piece(job, "p1")["state_changed_at"])
        self.assertEqual(detail["pieces"][0], {
            "id": "p1", "repo": "o/r", "title": "Piece p1", "description": "build p1", "acceptance": "p1 works",
            "builder": "local", "depends_on": [], "state": "review", "note": "", "branch": "team/p1",
            "pr_number": 4, "pr_url": "u", "review_rounds": 0, "rebases": 0, "epic_id": "", "builder_agent": "codex",
            "review_attempts": [{"event_seq": 0, "agent": "claude"}]})
        self.assertEqual((detail["pieces"][1]["depends_on"], detail["pieces"][1]["builder_agent"],
                          detail["pieces"][1]["review_attempts"]), (["p1"], "", []))
        self.assertEqual(detail["reviews"], [{"piece_id": "p1", "kind": "piece", "round": 1, "agent": "claude",
                                              "model": "opus", "verdict": "changes", "notes": ["fix it"],
                                              "risk": "high", "risk_reasons": []}])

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
        with patch("vapula.server.time.sleep"):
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


class OwnerAgentMessageTests(ServerCase):
    """POST /api/threads/<id>/agent-messages (spec 2026-10-12-team-agent-messaging-design:
    Owner messages to one agent)."""

    def setUp(self):
        super().setUp()
        self.cfg = agents.LiveConfig(Config((), ("o/r",), config.hash_password("pw"),
                                            api_clients=(client(repos=("o/*",)),),
                                            team_limits=(("messages_per_job", 4),)), self.settings_path)
        self.app.cfg = self.cfg
        self.job = self.store.create_team("o/r", "x", dict(TEAM), ["o/r"], api_client="cibot", client_ref="r1")
        self.store.add_pieces(self.job, [piece("p1"), piece("p2")])
        self.path = f"/api/threads/{self.job}/agent-messages"

    def send(self, **body):
        return self.json("POST", self.path, {"to": "p1", "text": "use v2", **body})

    def rows(self):
        return [(m["from_role"], m["to_role"], m["to_piece"], m["text"]) for m in self.store.agent_messages(self.job)]

    def test_the_owner_messages_one_builder_without_waking_the_lead(self):
        status, body = self.send(urgent=True)
        self.assertEqual(status, 202)
        self.assertEqual((body["ok"], [m["to"] for m in body["messages"]], body["left"], body["woke"]),
                         (True, ["p1"], None, False))
        self.assertEqual(self.rows(), [("owner", "builder", "p1", "use v2")])
        self.assertTrue(self.store.agent_messages(self.job)[0]["urgent"])
        self.assertEqual(self.store.checkpoints(self.job), [])  # the lead has nothing to wake for
        self.assertTrue(self.wake.is_set())  # the engine; the live push of an urgent one lands with vap-ggvs.12
        self.engine.post_message.assert_not_called()

    def test_builders_and_reviewers_are_addressable(self):
        status, body = self.send(to="builders", text="all of you")
        self.assertEqual((status, [m["to"] for m in body["messages"]]), (202, ["p1", "p2"]))
        self.assertEqual(self.send(to="reviewer:p2")[0], 202)
        self.assertEqual(self.send(to="final-reviewer")[0], 202)

    def test_the_lead_is_refused(self):
        self.wake.clear()
        status, body = self.send(to="lead")
        self.assertEqual((status, body["refused"]), (403, "not-allowed"))
        self.assertEqual((self.rows(), self.wake.is_set()), ([], False))

    def test_a_bad_address_or_text_is_400(self):
        for body in ({"to": "p9"}, {"to": "owner"}, {"text": "  "}, {"text": "x" * 5000}):
            with self.subTest(body=body):
                self.assertEqual(self.send(**body)[0], 400)
        for field, value in (("to", None), ("text", 3), ("urgent", "yes")):
            with self.subTest(field=field):
                status, body = self.send(**{field: value})
                self.assertEqual((status, body["field"]), (400, field))
        self.assertEqual(self.rows(), [])

    def test_a_finished_job_is_refused(self):
        for final in ("stopping", "merged", "failed"):
            with self.subTest(final=final):
                self.store.set_state(self.job, final)
                status, body = self.send()
                self.assertEqual((status, body["refused"]), (409, "finished"))
        self.assertEqual(self.rows(), [])

    def test_a_repeat_is_409(self):
        self.assertEqual(self.send()[0], 202)
        status, headers, payload = self.app.handle("POST", self.path, {"Content-Type": "application/json",
                                                                       "Cookie": self.cookie},
                                                   json.dumps({"to": "p1", "text": "use v2"}).encode())
        body = json.loads(payload)
        self.assertEqual((status, body["refused"], body["error"]),
                         (409, "repeat", "you sent this message to that address in the last 10 minutes"))
        self.assertNotIn("Retry-After", headers)
        self.assertEqual(self.send(to="p2")[0], 202)  # the same text to another address is no repeat
        self.assertEqual(len(self.rows()), 2)

    def test_a_limit_is_429(self):
        for n in range(4):
            self.assertEqual(self.send(text=f"note {n}")[0], 202)
        status, _, payload = self.app.handle("POST", self.path, {"Content-Type": "application/json",
                                                                 "Cookie": self.cookie},
                                             json.dumps({"to": "p2", "text": "one more"}).encode())
        self.assertEqual((status, json.loads(payload)["refused"]), (429, "messages_per_job"))
        refused = {"ok": False, "refused": "message_interval_seconds", "error": "wait", "retry_after": 7}
        with patch("vapula.server.team_messages.send", return_value=refused):
            status, headers, _ = self.app.handle("POST", self.path, {"Content-Type": "application/json",
                                                                     "Cookie": self.cookie},
                                                 json.dumps({"to": "p2", "text": "x"}).encode())
        self.assertEqual((status, headers["Retry-After"]), (429, "7"))

    def test_only_a_team_job_takes_them(self):
        chat = self.store.create_direct("local", "o/r", "chat")
        self.assertEqual(self.json("POST", f"/api/threads/{chat}/agent-messages", {"to": "p1", "text": "x"})[0], 404)
        self.assertEqual(self.json("POST", "/api/threads/nope/agent-messages", {"to": "p1", "text": "x"})[0], 404)

    def test_it_needs_the_owners_session(self):
        raw = json.dumps({"to": "p1", "text": "x"}).encode()
        for headers, expected in (({"Content-Type": "application/json"}, 401),
                                  ({"Content-Type": "application/json", "Authorization": f"Bearer {TOKEN}"}, 401),
                                  ({"Content-Type": "application/json", "Cookie": "fm_session=forged"}, 401),
                                  ({"Content-Type": "application/json", "Cookie": self.cookie,
                                    "Origin": "http://evil.example", "Host": "ctrlhost:8800"}, 403),
                                  ({"Content-Type": "text/plain", "Cookie": self.cookie}, 415)):
            with self.subTest(headers=headers):
                self.assertEqual(self.app.handle("POST", self.path, headers, raw)[0], expected)
        self.assertEqual(self.rows(), [])

    def test_the_job_api_does_not_offer_it(self):
        raw = json.dumps({"to": "p1", "text": "x"}).encode()
        for path in (f"/api/v1/jobs/{self.job}/agent-messages", f"/api/v1/threads/{self.job}/agent-messages"):
            for auth in ({"Authorization": f"Bearer {TOKEN}"}, {"Cookie": self.cookie}):
                with self.subTest(path=path, auth=auth):
                    status = self.app.handle("POST", path, {"Content-Type": "application/json", **auth}, raw)[0]
                    self.assertIn(status, (401, 404))
        self.assertEqual(self.rows(), [])

    def test_mcp_does_not_offer_it(self):
        headers = {"Content-Type": "application/json", "Accept": "application/json",
                   "Authorization": f"Bearer {TOKEN}"}

        def rpc(method, params):
            raw = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
            status, _, payload = self.app.handle("POST", "/mcp", headers, raw)
            self.assertEqual(status, 200)
            return json.loads(payload)

        for tool in rpc("tools/list", {})["result"]["tools"]:
            with self.subTest(tool=tool["name"]):
                self.assertNotIn("to", tool["inputSchema"].get("properties", {}))
        rpc("tools/call", {"name": "send_message", "arguments": {"job_id": self.job, "to": "p1", "text": "x"}})
        self.assertEqual(self.rows(), [])
        status = self.app.handle("POST", f"/mcp/threads/{self.job}/agent-messages",
                                 {**headers, "Cookie": self.cookie}, b"{}")[0]
        self.assertEqual(self.rows(), [])
        self.assertNotEqual(status, 202)

    def test_the_worker_listener_does_not_offer_it(self):
        reached = []
        httpd = server.worker_server("127.0.0.1", 0, {"/team-mcp": lambda *args: reached.append(args)})
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        conn = http.client.HTTPConnection(*httpd.server_address, timeout=5)
        self.addCleanup(conn.close)
        conn.request("POST", self.path, body=json.dumps({"to": "p1", "text": "x"}),
                     headers={"Content-Type": "application/json", "Cookie": self.cookie})
        response = conn.getresponse()
        response.read()
        self.assertEqual((response.status, reached, self.rows()), (404, [], []))


if __name__ == "__main__":
    unittest.main()
