import contextlib
import dataclasses
import io
import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fleet import recovery
from vapula import agents, capacity, engine, lead, server, team_messages
from vapula.config import ApiClient
from team_fixture import SETTINGS, TEAM, TeamCase, piece


class StartTests(TeamCase):
    def test_local_lead_waits_for_slot_without_spending_a_run(self):
        raw = json.loads((self.root / "fleet.json").read_text())
        raw["team"]["lead"] = "local"
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.store.set_team(self.job, raw["team"], ["o/r", "o/kit"])
        busy = [True]
        self.cap.local_wait.side_effect = lambda model, endpoint: (
            capacity.LOCAL_SLOT_WAIT if busy[0] else None)
        self.tick()
        self.assertIsNone(self.live("lead"))
        self.assertEqual(self.thread()["lead_runs"], 0)
        self.assertIn(capacity.LOCAL_SLOT_WAIT, self.thread()["reason"])
        self.assertEqual(self.store.attempts(self.job), [])
        busy[0] = False
        self.tick()
        self.assertIsNotNone(self.live("lead"))
        self.assertEqual(self.thread()["lead_runs"], 1)

    def test_lead_waits_for_its_worker_capacity_without_spending_a_run(self):
        others = [self.store.create_direct("frontier", "o/r", f"other task {i}")
                  for i in range(self.workers)]
        for other in others:
            self.store.set_state(other, "running")
        self.tick()
        self.assertIsNone(self.live("lead"))
        self.assertEqual(self.thread()["lead_runs"], 0)
        self.assertEqual(self.thread()["reason"],
                         f"waiting: frontier has {self.workers} jobs running (limit {self.workers})")
        self.store.set_state(others[0], "merged")
        self.tick()
        self.assertEqual(self.live("lead")["agent"], "frontier")

    def test_lead_knows_one_builder_can_fill_parallel_worker_slots(self):
        raw = json.loads((self.root / "fleet.json").read_text())
        raw["team"]["builders"] = ["local"]
        raw["agents"][0]["max_concurrent"] = 2
        raw["team"]["max_parallel"] = 2
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.store.set_team(self.job, raw["team"], ["o/r", "o/kit"])
        self.tick()
        state = json.loads((Path(self.live("lead")["workspace"]) / lead.STATE_FILE).read_text())
        self.assertEqual(state["limits"]["parallel_pieces"], 2)
        self.assertIn("One builder agent can run several pieces concurrently", self.launch.call_args.args[1])

    def test_lead_without_engine_does_not_launch_default_model(self):
        with patch.object(self.cfg, "engine_for", return_value=None):
            self.tick()
        self.assertIsNone(self.live("lead"))
        self.assertEqual(self.store.attempts(self.job), [])
        self.assertIn("agent frontier has no engine", self.thread()["reason"])
        self.launch.assert_not_called()

    def test_lead_state_bounds_historical_merged_pieces(self):
        self.store.add_pieces(self.job, [piece(f"p{i}") for i in range(200)] + [piece("pending")])
        for i in range(200):
            self.store.update_piece(self.job, f"p{i}", state="merged", pr_url=f"https://g/pulls/{i}")
        self.tick()
        state_file = Path(self.live("lead")["workspace"]) / lead.STATE_FILE
        state = json.loads(state_file.read_text())
        self.assertEqual(state["older_merged_by_repo"], {"o/r": 180})
        self.assertEqual(len(state["pieces"]), 21)
        self.assertEqual(state["pieces"][-1]["id"], "pending")
        self.assertLess(state_file.stat().st_size, 15000)

    def test_resolved_repo_from_http_api_reaches_the_lead_worker(self):
        self.git.find_writable_repos.return_value = ["o/new-docs"]
        app = server.App(self.cfg, self.store, self.eng, wake=MagicMock(), ui_dir=None,
                         can_write=lambda repo: repo.startswith("o/"), settings_path=self.root / "fleet.json")
        app.sessions.add("test-session")
        headers = {"Cookie": "fm_session=test-session", "Content-Type": "application/json"}
        status, _, raw = app.handle("GET", "/api/repositories/resolve?q=new-docs", headers, b"")
        self.assertEqual((status, json.loads(raw)["matches"]), (200, ["o/new-docs"]))
        payload = {"kind": "team", "instruction": "Write the guide", "repos": ["o/new-docs"]}
        status, _, raw = app.handle("POST", "/api/threads", headers, json.dumps(payload).encode())
        self.assertEqual(status, 201)
        job = json.loads(raw)["thread"]["id"]
        self.eng.team.step(self.store.thread(job))
        thread = self.store.thread(job)
        self.assertEqual(thread["state"], "leading")
        self.assertIn("o/new-docs", json.loads(thread["bases_json"]))
        self.assertIsNotNone(self.eng.team._live(thread, "lead"))
        self.git.clone_url.assert_any_call("o/new-docs")

    def test_a_new_job_starts_its_lead_read_only_with_every_repository(self):
        self.tick()
        job = self.thread()
        self.assertEqual((job["state"], job["lead_runs"]), ("leading", 1))
        attempt = self.live("lead")
        args, kwargs = self.launch.call_args
        self.assertEqual(args[2], "claude")
        self.assertEqual((kwargs["read_only"], kwargs["writable"]), (True, (".fleet-lead.json",)))
        self.assertEqual(kwargs["settings"]["broker_budget"], 3_000_000)  # no team cap by default
        state = json.loads((Path(attempt["workspace"]) / lead.STATE_FILE).read_text())
        self.assertEqual(state["request"], "Add co-op mode")
        self.assertTrue(self.woke("start"))
        self.assertEqual([b["agent"] for b in state["builders"]], ["local", "codex"])
        self.assertTrue((Path(attempt["workspace"]) / ".fleet-repos" / "o__kit" / ".git").is_dir())
        self.assertEqual(set(json.loads(job["bases_json"])), {"o/r", "o/kit"})

    def test_a_team_with_an_archived_lead_needs_you_before_anything_starts(self):
        raw = json.loads((self.root / "fleet.json").read_text())
        next(a for a in raw["agents"] if a["id"] == "frontier")["archived"] = True
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.tick()
        job = self.thread()
        self.assertEqual(job["state"], "needs-you")
        self.assertIn("archived", job["reason"])
        self.assertIsNone(self.live("lead"))

    def test_an_archived_lead_stays_needs_you_across_ticks(self):
        raw = json.loads((self.root / "fleet.json").read_text())
        next(a for a in raw["agents"] if a["id"] == "frontier")["archived"] = True
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.eng.team.tick()
        version = self.thread()["version"]
        self.assertEqual(self.thread()["state"], "needs-you")
        self.eng.team.tick()
        self.eng.team.tick()
        self.assertEqual((self.thread()["state"], self.thread()["version"]), ("needs-you", version))

    def test_a_lead_that_cannot_start_keeps_its_checkpoints_and_run(self):
        real = agents.LiveConfig.engine_for
        calls = []

        def flaky(cfg, contact_id, provider):
            calls.append(contact_id)
            if len(calls) == 1:
                raise RuntimeError("settings unreadable")
            return real(cfg, contact_id, provider)

        with patch.object(agents.LiveConfig, "engine_for", flaky):
            self.tick()
            job = self.thread()
            self.assertEqual((self.store.checkpoints(self.job), job["lead_runs"]), (["start"], 0))
            self.assertIn("could not start", job["reason"])
            self.assertEqual(self.store.attempts(self.job), [])
            self.tick()
        self.assertIsNotNone(self.live("lead"))
        self.assertEqual(self.thread()["lead_runs"], 1)
        self.assertTrue(self.woke("start"))

    def test_an_unreadable_repository_keeps_the_checkpoints_and_run(self):
        reads = []

        def settings(repo):
            reads.append(repo)
            if repo == "o/kit" and reads.count(repo) == 1:
                raise ConnectionError("gitea down")
            return SETTINGS

        self.git.settings.side_effect = settings
        with contextlib.redirect_stderr(io.StringIO()):  # step() logs the failure
            self.tick()
        job = self.thread()
        self.assertEqual((self.store.checkpoints(self.job), job["lead_runs"]), (["start"], 0))
        self.assertIn("gitea down", job["reason"])
        self.tick()
        self.assertIsNotNone(self.live("lead"))
        self.assertEqual(self.thread()["lead_runs"], 1)
        self.assertEqual(reads.count("o/kit"), 2)  # once per lead start, not once per use


class ActionTests(TeamCase):
    def test_repeated_tool_loop_reason_reaches_the_lead_checkpoint(self):
        self.tick()
        attempt = self.live("lead")
        self.store.update_attempt(attempt["id"], runtime="opencode-worker")
        for n in range(16):
            path = "/workspace" if n % 2 else "/workspace/.fleet-repos/cli"
            event = {"id": f"grep-{n}", "type": "tool_call", "tool": "grep",
                     "args": {"pattern": "missing", "path": path},
                     "callId": f"call-{n}", "status": "completed", "output": "No files found"}
            self.store.add_events(self.job, [event], role="lead")
        self.tick()
        self.assertEqual(self.store.attempt(attempt["id"])["status"], "ERROR")
        self.assertEqual(self.thread()["invalid_batches"], 1)
        self.assertIn("repeated identical tool results", self.thread()["reason"])
        self.assertTrue(any(e["event"].get("error", "").startswith("lead repeated the same tool call")
                            for e in self.store.events(self.job)))

    def test_add_pieces_starts_the_ready_ones_and_say_reaches_the_timeline(self):
        self.tick()
        self.lead_says({"say": "Two pieces."},
                       {"add_pieces": [piece("p1"), piece("p2", deps=["p1"]), piece("p3", "o/kit", "codex")]})
        states = {p["id"]: p["state"] for p in self.store.pieces(self.job)}
        self.assertEqual(states, {"p1": "building", "p2": "pending", "p3": "building"})
        self.assertEqual(self.thread()["state"], "running")
        says = [e for e in self.store.events(self.job) if e["event"].get("type") == "fleet.say"]
        self.assertEqual((says[0]["event"]["text"], says[0]["role"]), ("Two pieces.", "lead"))

    def test_an_invalid_batch_is_refused_whole_and_the_lead_reruns_with_the_reasons(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2", "x/y")]})
        self.assertEqual(self.store.pieces(self.job), [])
        self.assertEqual(self.thread()["invalid_batches"], 1)
        self.tick()  # the rejection checkpoint wakes the lead again
        self.assertIsNotNone(self.live("lead"))
        self.assertTrue(self.woke("not one of this job's repositories"))

    def test_malformed_json_reports_location_and_allows_corrected_batch(self):
        self.tick()
        self.finish("lead", files={".fleet-lead.json": '{"actions": []}]}'})
        self.tick()
        self.assertEqual(self.store.pieces(self.job), [])
        self.assertEqual(self.thread()["invalid_batches"], 1)
        self.tick()
        self.assertIsNotNone(self.live("lead"))
        self.assertTrue(self.woke("not valid JSON"))
        self.assertTrue(self.woke("column"))
        self.lead_says({"add_pieces": [piece("p1")]})
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "building")
        self.assertEqual(self.thread()["invalid_batches"], 0)

    def test_two_invalid_batches_in_a_row_need_you(self):
        self.tick()
        self.lead_says({"done": "nothing"})
        self.tick()
        self.lead_says({"done": "nothing"})
        self.assertEqual(self.thread()["state"], "needs-you")

    def test_repeating_a_piece_cancellation_does_not_spend_invalid_batch_budget(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2")]})
        self.store.add_checkpoint(self.job, "owner-message")
        self.tick()
        self.lead_says({"cancel_pieces": ["p1"], "why": "not needed"})
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "cancelled")
        self.store.add_checkpoint(self.job, "owner-message")
        self.tick()
        self.lead_says({"cancel_pieces": ["p1"], "why": "already resolved"})
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "cancelled")
        self.assertEqual(self.thread()["invalid_batches"], 0)
        self.assertNotEqual(self.thread()["state"], "needs-you")

    def test_read_repos_stops_the_batch_and_reruns_the_lead_with_them_checked_out(self):
        self.git.repo_exists.return_value = True
        self.tick()
        self.lead_says({"read_repos": ["o/lib"]}, {"add_pieces": [piece("p1")]})
        self.assertEqual(self.store.pieces(self.job), [])  # stopped at read_repos
        self.tick()
        self.assertTrue(self.woke("read-repos-ready"))
        workspace = Path(self.live("lead")["workspace"])
        self.assertTrue((workspace / ".fleet-repos" / "o__lib" / ".git").is_dir())

    def test_an_unclonable_readable_repository_is_dropped_and_the_lead_still_starts(self):
        self.git.repo_exists.return_value = True
        self.tick()
        self.lead_says({"read_repos": ["o/lib", "o/gone"]})
        real = recovery.prepare

        def prepare(workdir, *args, **kwargs):
            if Path(workdir).name == "o__gone":
                raise subprocess.CalledProcessError(128, "git clone", stderr="fatal: repository not found")
            return real(workdir, *args, **kwargs)

        with patch("fleet.recovery.prepare", side_effect=prepare):
            self.tick()
        attempt = self.live("lead")
        self.assertIsNotNone(attempt)
        self.assertEqual(json.loads(self.thread()["readable_repos_json"]), ["o/lib"])
        self.assertTrue(any(c.startswith("read-repos-failed:o/gone: ") and "not found" in c
                            for c in self.store.checkpoints(self.job)))
        self.assertTrue((Path(attempt["workspace"]) / ".fleet-repos" / "o__lib" / ".git").is_dir())
        prompt = self.launch.call_args.args[1]
        self.assertIn(".fleet-repos/o__lib/", prompt)
        self.assertNotIn("o/gone", prompt)
        self.assertNotIn("o__gone", prompt)

    def test_read_repos_stays_inside_an_api_clients_repositories(self):
        scoped = ApiClient("ancilla", "0" * 64, ("frontier",), ("o/*",))
        self.cfg._cfg = dataclasses.replace(self.cfg._cfg, api_clients=(scoped,))
        self.job = self.store.create_team("o/r", "Add co-op mode", dict(TEAM), ["o/r", "o/kit"],
                                          api_client="ancilla")
        self.git.repo_exists.return_value = True
        self.tick()
        self.lead_says({"read_repos": ["x/secret"]})
        self.assertEqual(json.loads(self.thread()["readable_repos_json"] or "[]"), [])
        self.tick()
        self.assertTrue(self.woke("x/secret cannot be read"))
        self.lead_says({"read_repos": ["o/lib"]})
        self.assertEqual(json.loads(self.thread()["readable_repos_json"]), ["o/lib"])

    def test_an_error_after_the_lead_finished_reruns_the_lead(self):
        self.tick()
        with patch.object(lead, "validate", side_effect=ConnectionError("gitea down")), \
                contextlib.redirect_stderr(io.StringIO()):
            self.lead_says({"add_pieces": [piece("p1")]})
        self.assertIn("lead-batch-lost: gitea down", self.store.checkpoints(self.job))
        self.assertNotEqual(self.thread()["state"], "needs-you")
        self.tick()
        self.assertIsNotNone(self.live("lead"))
        self.assertTrue(self.woke("lead-batch-lost: gitea down"))

    def test_the_lead_run_limit_needs_you(self):
        self.store.set_state(self.job, "leading", "", lead_runs=25)
        self.store.add_checkpoint(self.job, "start")
        self.tick()
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("25", self.thread()["reason"])

    def test_the_lead_run_limit_holds_across_real_ticks(self):
        self.store.set_state(self.job, "leading", "", lead_runs=25)
        self.store.add_checkpoint(self.job, "start")
        self.eng.team.tick()
        self.eng.team.tick()
        job = self.thread()
        self.assertEqual((job["state"], job["lead_runs"]), ("needs-you", 25))
        self.assertIsNone(self.live("lead"))

    def test_owner_messages_wake_the_lead_and_reach_its_state(self):
        self.tick()
        self.lead_says({"say": "waiting"})
        self.eng.post_message(self.job, "also add a lobby")
        self.tick()
        state = json.loads((Path(self.live("lead")["workspace"]) / lead.STATE_FILE).read_text())
        self.assertEqual(state["messages"], ["also add a lobby"])
        self.assertTrue(self.woke("owner-message"))

    def test_an_error_never_overwrites_a_job_that_ended_or_needs_you(self):
        for state, reason in (("needs-you", "the lead used all 25 runs"), ("merged", "")):
            for repeated in (False, True):
                with self.subTest(state=state, repeated=repeated):
                    def boom(job):
                        self.store.set_state(self.job, state, reason)
                        raise RuntimeError("boom")

                    if repeated:  # the give-up path too
                        self.eng._failures[self.job] = (engine.MAX_STEP_FAILURES, self.eng.clock() - 10 ** 6)
                    with patch.object(self.eng.team, "_advance", boom), contextlib.redirect_stderr(io.StringIO()):
                        self.eng.team.step(self.thread())
                    self.assertEqual((self.thread()["state"], self.thread()["reason"]), (state, reason))

    def test_a_merged_job_refuses_messages(self):
        self.store.set_state(self.job, "merged", "")
        with self.assertRaises(PermissionError):
            self.eng.post_message(self.job, "one more thing")
        self.assertEqual((self.store.messages(self.job), self.store.checkpoints(self.job)), ([], []))

    def test_a_lead_that_leaves_nothing_to_do_needs_you(self):
        self.tick()
        self.lead_says({"say": "hmm"})
        self.assertEqual(self.thread()["state"], "needs-you")


class LeadMessageTests(TeamCase):
    def limits(self, **values):
        self.cfg._cfg = dataclasses.replace(self.cfg._cfg, team_limits=tuple(values.items()))

    def sent(self):
        return [(m["from_role"], m["from_attempt"], m["to_role"], m["to_piece"], m["text"], m["urgent"])
                for m in self.store.agent_messages(self.job)]

    def says(self):
        return [e["event"]["text"] for e in self.store.events(self.job) if e["event"].get("type") == "fleet.say"]

    def lead_state(self):
        return json.loads((Path(self.live("lead")["workspace"]) / lead.STATE_FILE).read_text())

    def test_a_lead_adds_a_piece_and_messages_its_builder_in_one_batch(self):
        self.tick()
        lead_id = self.live("lead")["id"]
        self.lead_says({"add_pieces": [piece("p1"), piece("p2")]},
                       {"message": {"to": "p1", "text": "the kit has a helper", "urgent": True}},
                       {"message": {"to": "builders", "text": "rebase on integration"}})
        self.assertEqual(self.sent(), [("lead", lead_id, "builder", "p1", "the kit has a helper", 1),
                                       ("lead", lead_id, "builder", "p1", "rebase on integration", 0),
                                       ("lead", lead_id, "builder", "p2", "rebase on integration", 0)])
        events = [e for e in self.store.events(self.job) if e["event"].get("type") == "fleet.agent-message"]
        self.assertEqual([(e["event"]["from"], e["event"]["to"], e["role"]) for e in events],
                         [("lead", "p1", "lead"), ("lead", "p1", "lead"), ("lead", "p2", "lead")])
        self.assertEqual({p["state"] for p in self.store.pieces(self.job)}, {"building"})

    def test_a_message_to_the_lead_or_a_merged_piece_refuses_the_whole_batch(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        self.store.update_piece(self.job, "p1", state="merged")
        for to in ("lead", "p1", "p7", "owner"):
            with self.subTest(to=to):
                self.store.set_state(self.job, "leading", "", invalid_batches=0)
                self.store.add_checkpoint(self.job, "owner-message")
                self.tick()
                self.lead_says({"say": "about to message"}, {"message": {"to": to, "text": "hi"}})
                self.assertEqual((self.sent(), self.says()), ([], []))
                self.assertIn("the lead's plan was refused", self.thread()["reason"])
                self.assertEqual(self.thread()["invalid_batches"], 1)

    def test_a_batch_that_would_pass_the_jobs_message_total_is_refused(self):
        self.limits(messages_per_job=2)
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2")]}, {"message": {"to": "p1", "text": "a"}},
                       {"message": {"to": "builders", "text": "b"}})
        self.assertEqual((self.sent(), self.store.pieces(self.job)), ([], []))
        self.assertIn("the batch sends 3 messages and the job may send 2 more", self.thread()["reason"])

    def test_a_message_refused_when_applied_skips_only_itself_and_tells_the_next_run(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]}, {"message": {"to": "p1", "text": "same"}},
                       {"message": {"to": "p1", "text": "same"}}, {"say": "after the messages"})
        self.assertEqual([m[4] for m in self.sent()], ["same"])  # the second is a repeat
        self.assertEqual(self.says(), ["after the messages"])
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "building")
        self.assertTrue(self.woke("message-refused:p1: you sent this message to this address already"))
        self.assertEqual(self.thread()["invalid_batches"], 1)  # counted as a refused batch would be
        self.tick()
        self.assertEqual(self.lead_state()["message_refusals"],
                         [{"to": "p1", "text": "same", "error": "you sent this message to this address already"}])
        self.lead_says({"say": "fine"})  # a clean batch clears the count
        self.assertEqual(self.thread()["invalid_batches"], 0)

    def test_the_same_refused_message_again_wakes_nobody_and_refusals_stop_at_the_batch_limit(self):
        self.limits(invalid_batches=3)
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]}, {"message": {"to": "p1", "text": "same"}})
        self.store.add_checkpoint(self.job, "owner-message")
        self.tick()
        self.lead_says({"message": {"to": "p1", "text": "same"}})
        self.assertEqual(self.thread()["invalid_batches"], 1)
        self.assertTrue(self.woke("message-refused:p1: you sent this message to this address already"))
        self.tick()
        self.lead_says({"message": {"to": "p1", "text": "same"}})  # the previous batch had it refused too
        self.assertEqual(self.thread()["invalid_batches"], 2)
        self.assertEqual(self.store.checkpoints(self.job), [])
        self.assertIsNone(self.live("lead"))
        self.eng.post_message(self.job, "status?")
        self.tick()
        self.assertEqual([r["to"] for r in self.lead_state()["message_refusals"]], ["p1"])
        self.lead_says({"message": {"to": "p1", "text": "same"}})
        job = self.thread()
        self.assertEqual(job["state"], "needs-you")
        self.assertIn("refused 3 times: message to p1 refused", job["reason"])

    def test_actions_after_read_repos_are_named_in_the_next_run(self):
        self.git.repo_exists.return_value = True
        self.tick()
        self.lead_says({"read_repos": ["o/lib"]}, {"add_pieces": [piece("p1")]}, {"say": "x"})
        self.assertEqual(self.store.pieces(self.job), [])
        self.tick()
        self.assertTrue(self.woke("read-repos-ready"))
        self.assertTrue(self.woke("read-repos-dropped: not applied after read_repos, send again if still wanted:"
                                  " add_pieces, say"))

    def test_teammates_messages_reach_the_lead_state_once_then_as_earlier(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        builder = self.live("builder", "p1")
        sent = team_messages.send(self.store, self.cfg, self.job, builder["id"], "lead", "which API?")
        self.assertEqual((sent["ok"], sent["woke"]), (True, False))  # not urgent: it waits for a run
        self.assertIsNone(self.live("lead"))
        self.eng.post_message(self.job, "status?")
        self.tick()
        lead_id = self.live("lead")["id"]
        state = self.lead_state()
        self.assertEqual([(m["from"], m["piece"], m["text"], m["urgent"], m["earlier"])
                          for m in state["agent_messages"]], [("p1", "p1", "which API?", False, False)])
        self.assertEqual(state["limits"]["agent_wakes_left"], self.cfg.limit("agent_wakes"))
        self.assertIsNone(self.store.agent_messages(self.job)[0]["delivered_attempt"])  # not until its batch
        self.lead_says({"message": {"to": "p1", "text": "the REST one"}})
        row = self.store.agent_messages(self.job)[0]
        self.assertEqual((row["delivered_attempt"], row["delivered_by"]), (lead_id, "lead-state"))
        self.assertEqual(self.sent()[-1][:5], ("lead", lead_id, "builder", "p1", "the REST one"))
        self.eng.post_message(self.job, "and now?")
        self.tick()
        self.assertEqual([(m["text"], m["earlier"]) for m in self.lead_state()["agent_messages"]],
                         [("which API?", True)])

    def test_a_lead_run_that_ends_without_a_batch_leaves_its_messages_new(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        builder = self.live("builder", "p1")
        team_messages.send(self.store, self.cfg, self.job, builder["id"], "lead", "which API?", urgent=True)
        for status in ("ERROR", "TIMED_OUT"):
            with self.subTest(status=status):
                self.tick()
                self.assertEqual([(m["text"], m["earlier"]) for m in self.lead_state()["agent_messages"]],
                                 [("which API?", False)])
                self.finish("lead", status=status)
                self.tick()
                self.assertIsNone(self.store.agent_messages(self.job)[0]["delivered_attempt"])
                self.store.add_checkpoint(self.job, "owner-message")

    def test_a_rejected_batch_leaves_its_messages_new(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        builder = self.live("builder", "p1")
        team_messages.send(self.store, self.cfg, self.job, builder["id"], "lead", "which API?", urgent=True)
        self.tick()
        self.lead_says({"message": {"to": "lead", "text": "hi"}})
        self.assertIsNone(self.store.agent_messages(self.job)[0]["delivered_attempt"])
        self.tick()
        self.assertEqual([m["earlier"] for m in self.lead_state()["agent_messages"]], [False])

    def test_an_urgent_teammate_message_wakes_the_lead_within_the_budget(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        builder = self.live("builder", "p1")
        sent = team_messages.send(self.store, self.cfg, self.job, builder["id"], "lead", "blocked on auth",
                                  urgent=True)
        self.assertEqual((sent["woke"], sent["wakes_left"]), (True, self.cfg.limit("agent_wakes") - 1))
        self.tick()
        self.assertTrue(self.woke("agent-message:p1"))
        state = self.lead_state()
        self.assertEqual(state["limits"]["agent_wakes_left"], self.cfg.limit("agent_wakes") - 1)
        self.assertEqual([(m["text"], m["urgent"]) for m in state["agent_messages"]], [("blocked on auth", True)])


class MirrorTests(TeamCase):
    def setUp(self):
        super().setUp()
        self.eng.mirror = MagicMock()
        self.eng.mirror.create_parent.return_value = "vap-10"
        self.eng.mirror.create_piece.side_effect = lambda title, *a, **kw: f"vap-{title[-2:]}"
        self.eng.mirror.missing_links.return_value = {}

    def test_pieces_become_child_beads_with_their_dependencies(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2", deps=["p1"])]})
        self.assertEqual(self.eng.mirror.create_piece.call_args_list[1].args[2], "vap-10")
        self.assertEqual(self.eng.mirror.depend.call_args_list[1].args, ("vap-p2", ["vap-p1"]))
        self.assertEqual(self.store.piece(self.job, "p2")["bd_id"], "vap-p2")
        self.assertEqual(self.thread()["bd_parent"], "vap-10")

    def test_a_failed_dependency_keeps_the_bead_and_mirrors_the_rest(self):
        def depend(bead, deps):
            if bead == "vap-p2":
                raise RuntimeError("bd dep add failed")
        self.eng.mirror.depend.side_effect = depend
        self.tick()
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.lead_says({"add_pieces": [piece("p1"), piece("p2", deps=["p1"]), piece("p3", deps=["p2"])]})
        self.assertEqual([self.store.piece(self.job, p)["bd_id"] for p in ("p1", "p2", "p3")],
                         ["vap-p1", "vap-p2", "vap-p3"])
        self.assertEqual(self.eng.mirror.depend.call_args.args, ("vap-p3", ["vap-p2"]))
        self.assertIn("p2", err.getvalue())
        self.assertEqual(self.eng.team._mirror_failed_until.get(self.job, 0), 0)

    def fail_first_link(self):
        """depend() fails for vap-p2 once; bd then reports every link not added through depend() as missing."""
        linked = set()

        def depend(bead, deps):
            if bead == "vap-p2" and not hasattr(depend, "failed"):
                depend.failed = True
                raise RuntimeError("bd dep add failed")
            linked.update((bead, d) for d in deps)
        self.eng.mirror.depend.side_effect = depend
        self.eng.mirror.missing_links.side_effect = lambda wanted: {
            bead: gaps for bead, deps in wanted.items() if (gaps := [d for d in deps if (bead, d) not in linked])}
        return linked

    def test_a_failed_dependency_is_linked_on_a_later_reconcile(self):
        linked = self.fail_first_link()
        self.tick()
        with contextlib.redirect_stderr(io.StringIO()):
            self.lead_says({"add_pieces": [piece("p1"), piece("p2", deps=["p1"])]})
        self.assertNotIn(("vap-p2", "vap-p1"), linked)
        self.eng._reconcile_mirror_links(force=True)
        self.assertIn(("vap-p2", "vap-p1"), linked)
        self.eng._reconcile_mirror_links(force=True)
        self.assertEqual(self.eng.mirror.missing_links.call_count, 1)  # once seen linked, never checked again
        self.assertEqual(self.eng.mirror.depend.call_count, 3)  # p1, p2 failed, p2 linked by the reconcile

    def test_a_failed_dependency_is_linked_after_a_restart(self):
        linked = self.fail_first_link()
        self.tick()
        with contextlib.redirect_stderr(io.StringIO()):
            self.lead_says({"add_pieces": [piece("p1"), piece("p2", deps=["p1"])]})
        restarted = engine.Engine(self.store, self.cfg, self.git, self.cap, workspace_root=self.root / "ws",
                                  token="T", mirror=self.eng.mirror)
        restarted.recover()
        self.assertIn(("vap-p2", "vap-p1"), linked)
        self.assertEqual(self.eng.mirror.missing_links.call_args.args, ({"vap-p2": ["vap-p1"]},))

    def test_link_reconcile_runs_at_most_once_a_minute_and_skips_without_gaps(self):
        now = [1000.0]
        self.eng.clock = lambda: now[0]
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2", deps=["p1"])]})
        self.eng._reconcile_mirror_links()
        self.eng._reconcile_mirror_links()
        self.assertEqual(self.eng.mirror.missing_links.call_count, 1)
        now[0] += 61
        self.eng._reconcile_mirror_links()
        self.assertEqual(self.eng.mirror.missing_links.call_count, 1)  # every link already seen in bd

    def test_a_failed_first_mirror_is_created_by_a_later_reconcile(self):
        self.eng.mirror.create_parent.side_effect = [RuntimeError("bd down"), "vap-10"]
        self.tick()
        with contextlib.redirect_stderr(io.StringIO()):
            self.lead_says({"add_pieces": [piece("p1"), piece("p2", deps=["p1"])]})
        self.assertEqual((self.thread()["bd_parent"], self.store.piece(self.job, "p1")["bd_id"]), ("", ""))
        self.eng.team._mirror_failed_until.clear()
        for _ in range(3):  # one bd operation per pass: the parent, then each piece
            self.eng.team._reconcile_mirrors(force=True)
        self.assertEqual(self.thread()["bd_parent"], "vap-10")
        self.assertEqual([self.store.piece(self.job, p)["bd_id"] for p in ("p1", "p2")], ["vap-p1", "vap-p2"])
        p2 = self.eng.mirror.create_piece.call_args_list[-1]
        self.assertEqual((p2.args[2:], p2.kwargs),
                         (("vap-10", ["vap-p1"]), {"external_ref": f"messenger-{self.job}-p2"}))

    def test_a_job_from_before_the_team_mirror_is_left_alone(self):
        self.store.add_pieces(self.job, [piece("p1")])
        with contextlib.closing(self.store._connect()) as db, db:
            db.execute("UPDATE threads SET created_at = '2026-10-07T12:00:00+00:00' WHERE id = ?", (self.job,))
        self.assertEqual(self.store.mirror_pending_jobs(), [])
        self.eng.team._reconcile_mirrors(force=True)
        self.eng.mirror.create_parent.assert_not_called()

    def test_the_workspace_is_ensured_once_before_the_first_team_mirror_call(self):
        self.eng.mirror.ensure.side_effect = [RuntimeError("bd init failed"), None]
        self.tick()
        with contextlib.redirect_stderr(io.StringIO()):
            self.lead_says({"add_pieces": [piece("p1")]})
        self.eng.mirror.create_parent.assert_not_called()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "building")
        self.eng.team._mirror_failed_until.clear()
        self.eng.team._mirror_pieces(self.thread(), self.store.pieces(self.job))
        self.eng.team._reconcile_mirrors(force=True)
        self.assertEqual([c[0] for c in self.eng.mirror.mock_calls[:3]], ["ensure", "ensure", "create_parent"])
        self.assertEqual(self.eng.mirror.ensure.call_count, 2)  # ready after the first success

    def test_a_mirror_failure_never_stops_the_job(self):
        self.eng.mirror.create_parent.side_effect = RuntimeError("bd down")
        self.tick()
        with contextlib.redirect_stderr(io.StringIO()):
            self.lead_says({"add_pieces": [piece("p1")]})
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "building")


if __name__ == "__main__":
    unittest.main()
