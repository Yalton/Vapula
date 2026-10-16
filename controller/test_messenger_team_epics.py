"""Epic jobs cross the HTTP route, real Store, TeamRunner, and worker transitions."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from threading import Event, Thread
from unittest.mock import MagicMock, patch

from messenger import lead, server
from messenger.store import now
from team_fixture import TEAM, TeamCase, piece


def epic(eid):
    return {"id": eid, "title": f"Epic {eid}", "description": f"deliver {eid}",
            "acceptance": f"{eid} works"}


def scoped_piece(pid):
    return {"add_pieces": [piece(pid)],
            "serial_reason": "This scoped epic contains one atomic feature that one builder can complete."}


class EpicTests(TeamCase):
    def setUp(self):
        super().setUp()
        self.job = self.store.create_team("o/r", "Ship two features", dict(TEAM), ["o/r", "o/kit"],
                                          epic_mode=True, standing_team_id="main")

    def merge(self, pid):
        self.finish("builder", pid)
        self.tick()
        self.review(pid, "approve")
        self.git.pull.return_value = {"state": "open", "merged": True}
        self.tick()

    def approve_review(self):
        self.finish("final-review", files={".fleet-final-review.json": {"verdict": "approve"}})
        self.tick()
        self.tick()

    def test_epics_advance_only_after_scoped_review_then_whole_job_review(self):
        self.tick()
        self.lead_says({"plan_epics": [epic("e1"), epic("e2")]},
                       scoped_piece("p1"))
        self.assertEqual(self.store.piece(self.job, "p1")["epic_id"], "e1")
        self.assertEqual(self.store.epics(self.job)[1]["state"], "pending")
        self.merge("p1")
        self.lead_says({"final_review": True})
        self.approve_review()
        self.lead_says({"done": "Epic one complete"})
        self.assertEqual([e["state"] for e in self.store.epics(self.job)], ["merged", "active"])
        self.tick()
        self.lead_says(scoped_piece("p2"))
        self.assertEqual(self.store.piece(self.job, "p2")["epic_id"], "e2")
        self.merge("p2")
        self.lead_says({"final_review": True})
        self.approve_review()
        self.lead_says({"done": "Epic two complete"})
        self.assertEqual(self.thread()["state"], "final-review")
        self.approve_review()
        self.lead_says({"done": "All features shipped"})
        self.assertEqual(self.thread()["state"], "merged")
        context = self.store.standing_teams()[0]["context_json"]
        self.assertIn("All features shipped", context)

    def test_new_piece_invalidates_epic_approval(self):
        self.tick()
        self.lead_says({"plan_epics": [epic("e1")]}, scoped_piece("p1"))
        self.merge("p1")
        self.lead_says({"final_review": True})
        self.approve_review()
        self.store.add_pieces(self.job, [dict(piece("p2"), epic_id="e1")])
        self.assertFalse(self.eng.team._approved(self.thread()))

    def test_restart_after_last_epic_commit_retries_whole_job_review(self):
        self.tick()
        self.lead_says({"plan_epics": [epic("e1")]}, scoped_piece("p1"))
        self.merge("p1")
        self.lead_says({"final_review": True})
        self.approve_review()
        with patch.object(self.eng.team, "_start_final", side_effect=RuntimeError("controller crash")):
            self.lead_says({"done": "Epic complete"})
        self.assertEqual(self.thread()["state"], "epic-final-pending")
        self.assertEqual(self.store.epics(self.job)[0]["state"], "merged")
        self.eng.team.tick()
        self.assertEqual(self.thread()["state"], "final-review")
        self.assertIsNotNone(self.live("final-review"))

    def test_epic_transition_rolls_back_if_next_state_write_fails(self):
        self.store.add_epics(self.job, [epic("e1")])
        scope = self.store.review_scope(self.job, self.store.active_epic(self.job))
        self.store.add_review(self.job, "e1", "epic", 1, "frontier", "model", "approve", [], scope_hash=scope)
        with closing(self.store._connect()) as db, db:
            db.execute("CREATE TRIGGER interrupt_epic BEFORE UPDATE ON threads "
                       "WHEN NEW.state = 'epic-final-pending' BEGIN SELECT RAISE(ABORT, 'crash'); END")
        with self.assertRaises(sqlite3.DatabaseError):
            self.store.finish_epic(self.job, "e1")
        self.assertEqual(self.store.epics(self.job)[0]["state"], "pending")
        self.assertEqual(self.thread()["state"], "queued")

    def test_epic_beads_are_parent_of_piece_beads(self):
        self.eng.mirror = MagicMock()
        self.eng.mirror.create_parent.return_value = "msg-job"
        self.eng.mirror.create_epic.return_value = "msg-epic"
        self.eng.mirror.create_piece.return_value = "msg-piece"
        self.tick()
        self.lead_says({"plan_epics": [epic("e1")]}, scoped_piece("p1"))
        self.assertEqual(self.store.epics(self.job)[0]["bd_id"], "msg-epic")
        args = self.eng.mirror.create_piece.call_args
        self.assertEqual(args.args[2], "msg-epic")
        self.assertEqual(args.kwargs["external_ref"], f"messenger-{self.job}-p1")

    def test_mirror_retries_close_after_temporary_outage(self):
        self.eng.mirror = MagicMock()
        self.eng.mirror.create_parent.return_value = "msg-job"
        self.eng.mirror.create_epic.return_value = "msg-epic"
        self.eng.mirror.create_piece.return_value = "msg-piece"
        self.tick()
        self.lead_says({"plan_epics": [epic("e1")]}, scoped_piece("p1"))
        self.store.update_piece(self.job, "p1", state="merged")
        self.eng.mirror.close.side_effect = [RuntimeError("bd down"), None]
        self.eng.team._reconcile_mirrors(force=True)
        self.assertEqual(self.eng.mirror.close.call_count, 1)
        self.eng.team._mirror_failed_until[self.job] = 0
        self.eng.team._reconcile_mirrors(force=True)
        self.assertEqual(self.eng.mirror.close.call_count, 2)
        self.assertEqual(self.store.piece(self.job, "p1")["bd_closed"], 1)
        self.eng.team._reconcile_mirrors(force=True)
        self.assertEqual(self.eng.mirror.close.call_count, 2)

    def test_mirror_timeout_defers_historical_closures_without_blocking_stop(self):
        self.eng.mirror = MagicMock()
        for index in range(3):
            old = self.store.create_team("o/r", f"Old {index}", dict(TEAM), ["o/r"], epic_mode=True)
            self.store.add_epics(old, [epic(f"e{index}")])
            self.store.update_epic(old, f"e{index}", state="merged", bd_id=f"epic-{index}")
            self.store.set_state(old, "merged", "", bd_parent=f"parent-{index}")
        self.eng.mirror.close.side_effect = TimeoutError("bd unavailable")
        self.eng.team._reconcile_mirrors(force=True)
        self.assertEqual(self.eng.mirror.close.call_count, 1)
        self.eng.team._reconcile_mirrors()
        self.assertEqual(self.eng.mirror.close.call_count, 1)
        self.eng.stop(self.job)
        self.assertEqual(self.thread()["state"], "stopped")
        self.assertEqual(self.eng.mirror.close.call_count, 1)

    def test_persistently_failing_mirror_job_does_not_starve_next_job(self):
        clock = [0]
        self.eng.clock = lambda: clock[0]
        self.eng.mirror = MagicMock()
        for label in ("healthy", "bad"):
            old = self.store.create_team("o/r", label, dict(TEAM), ["o/r"], epic_mode=True)
            self.store.add_epics(old, [epic(label)])
            self.store.update_epic(old, label, state="merged", bd_id=label)
            self.store.set_state(old, "merged", "", bd_parent=f"parent-{label}")
        targets = []

        def close(bead, reason):
            targets.append(bead)
            if bead == "bad":
                raise TimeoutError("bd unavailable")

        self.eng.mirror.close.side_effect = close
        self.eng.team._reconcile_mirrors(force=True)
        clock[0] = 61
        self.eng.team._reconcile_mirrors()
        self.assertEqual(targets, ["bad", "healthy"])

    def test_api_job_runs_lead_with_standing_team_snapshot(self):
        self.store.record_team_outcome(self.job, "ignored before merge")
        self.store.set_state(self.job, "merged", "")
        self.store.record_team_outcome(self.job, "Earlier job delivered auth")
        app = server.App(self.cfg, self.store, self.eng, wake=MagicMock(), ui_dir=None,
                         settings_path=self.root / "fleet.json")
        app.sessions.add("epic-test")
        headers = {"Cookie": "fm_session=epic-test", "Content-Type": "application/json"}
        request = {"kind": "team", "instruction": "Ship reporting", "repos": ["o/r"],
                   "team": TEAM, "epic_mode": True, "standing_team_id": "main"}
        status, _, raw = app.handle("POST", "/api/threads", headers, json.dumps(request).encode())
        self.assertEqual(status, 201)
        self.job = json.loads(raw)["thread"]["id"]
        self.eng.team.tick()
        attempt = self.live("lead")
        state = json.loads((Path(attempt["workspace"]) / ".fleet-lead-state.json").read_text())
        self.assertEqual(state["team_context"][0]["summary"], "Earlier job delivered auth")
        self.finish("lead", files={".fleet-lead.json": {"actions": [
            {"plan_epics": [epic("e1")]}, scoped_piece("p1")]}})
        self.eng.team.tick()
        self.assertEqual(self.store.epics(self.job)[0]["state"], "active")
        self.assertEqual(self.store.piece(self.job, "p1")["epic_id"], "e1")
        status, _, raw = app.handle("GET", "/api/standing-teams", headers, b"")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)[0]["context_count"], 1)
        other = self.store.create_team("o/r", "Other team", dict(TEAM), ["o/r"], epic_mode=True,
                                       standing_team_id="other")
        self.assertEqual(json.loads(self.store.thread(other)["context_json"]), [])

    def test_api_epic_only_plan_wakes_lead_to_create_parallel_pieces(self):
        settings = json.loads((self.root / "fleet.json").read_text())
        settings["fleet"]["max_direct_workers"] = 2
        (self.root / "fleet.json").write_text(json.dumps(settings))
        app = server.App(self.cfg, self.store, self.eng, wake=MagicMock(), ui_dir=None,
                         settings_path=self.root / "fleet.json")
        app.sessions.add("epic-test")
        headers = {"Cookie": "fm_session=epic-test", "Content-Type": "application/json"}
        request = {"kind": "team", "instruction": "Build an endpoint health tool", "repos": ["o/r"],
                   "team": TEAM, "epic_mode": True}
        status, _, raw = app.handle("POST", "/api/threads", headers, json.dumps(request).encode())
        self.assertEqual(status, 201)
        self.job = json.loads(raw)["thread"]["id"]

        self.tick()
        first = self.finish("lead", files={".fleet-lead.json": {"actions": [
            {"plan_epics": [epic("e1")]}]}})
        self.tick()
        self.assertEqual(self.thread()["state"], "leading")
        self.assertEqual(self.store.epics(self.job)[0]["state"], "active")
        self.tick()
        second = self.live("lead")
        self.assertIsNotNone(second)
        self.assertNotEqual(second["id"], first["id"])
        self.finish("lead", files={".fleet-lead.json": {"actions": [
            {"say": "Core first; the sample and README follow after it merges."},
            {"add_pieces": [piece("p1")]}]}})
        self.tick()
        self.assertEqual(self.store.pieces(self.job), [])
        self.assertEqual(self.thread()["invalid_batches"], 1)
        self.tick()
        self.assertTrue(self.woke("initial epic plan has only 1 ready piece"))
        self.finish("lead", files={".fleet-lead.json": {"actions": [
            {"add_pieces": [piece("p1"), piece("p2"), piece("p3")]}]}})
        self.tick()
        states = [p["state"] for p in self.store.pieces(self.job)]
        self.assertEqual(states.count("building"), 2)
        self.assertEqual(states.count("pending"), 1)
        self.assertEqual(self.thread()["state"], "running")

    def test_genuine_serial_prerequisite_can_start_with_one_ready_piece(self):
        self.tick()
        self.lead_says({"plan_epics": [epic("e1")]},
                       {"add_pieces": [piece("p1"), piece("p2", deps=["p1"])],
                        "serial_reason": "p2 must import the generated module that p1 adds after merge."})
        self.assertEqual([p["state"] for p in self.store.pieces(self.job)], ["building", "pending"])
        self.assertEqual(self.thread()["invalid_batches"], 0)

    def test_actions_after_read_repos_cannot_fill_initial_parallel_plan(self):
        self.tick()
        self.lead_says({"plan_epics": [epic("e1")]}, {"add_pieces": [piece("p1")]},
                       {"read_repos": ["o/kit"]},
                       {"add_pieces": [piece("p2")],
                        "serial_reason": "A later action is dropped after read_repos."})
        self.assertEqual(self.store.epics(self.job), [])
        self.assertEqual(self.store.pieces(self.job), [])
        self.assertEqual(self.thread()["invalid_batches"], 1)

    def test_stuck_dependency_does_not_count_as_ready(self):
        self.store.add_epics(self.job, [epic("e0")])
        self.store.update_epic(self.job, "e0", state="merged")
        self.store.add_pieces(self.job, [dict(piece("p0"), epic_id="e0")])
        self.store.update_piece(self.job, "p0", state="stuck")
        self.tick()
        self.lead_says({"plan_epics": [epic("e1")]},
                       {"add_pieces": [piece("p1", deps=["p0"]), piece("p2", deps=["p0"])]})
        self.assertIsNone(self.store.piece(self.job, "p1"))
        self.assertEqual(self.thread()["invalid_batches"], 1)

    def test_one_worker_capacity_does_not_require_serial_reason(self):
        self.store.set_team(self.job, dict(TEAM, max_parallel=1), ["o/r", "o/kit"])
        self.tick()
        self.lead_says({"plan_epics": [epic("e1")]}, {"add_pieces": [piece("p1")]})
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "building")
        self.assertEqual(self.thread()["invalid_batches"], 0)

    def test_combined_epic_and_pieces_do_not_start_an_extra_lead(self):
        self.tick()
        self.lead_says({"plan_epics": [epic("e1")]}, scoped_piece("p1"))
        self.assertEqual(self.store.checkpoints(self.job), [])
        self.tick()
        self.assertIsNone(self.live("lead"))
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "building")

    def test_change_team_updates_saved_roster_for_next_job(self):
        app = server.App(self.cfg, self.store, self.eng, wake=MagicMock(), ui_dir=None,
                         settings_path=self.root / "fleet.json")
        app.sessions.add("epic-test")
        headers = {"Cookie": "fm_session=epic-test", "Content-Type": "application/json"}
        changed = dict(TEAM, max_parallel=1)
        payload = json.dumps({"team": changed, "repos": ["o/r", "o/kit"]}).encode()
        status, _, _ = app.handle("PUT", f"/api/threads/{self.job}/team", headers, payload)
        self.assertEqual(status, 200)
        status, _, raw = app.handle("GET", "/api/standing-teams", headers, b"")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)[0]["team"], changed)
        request = {"kind": "team", "instruction": "Follow-up", "repos": ["o/r"],
                   "epic_mode": True, "standing_team_id": "main"}
        status, _, raw = app.handle("POST", "/api/threads", headers, json.dumps(request).encode())
        self.assertEqual(status, 201)
        self.assertEqual(self.store.team(self.store.thread(json.loads(raw)["thread"]["id"])), changed)

    def test_owner_message_after_approval_check_prevents_epic_completion(self):
        self.tick()
        self.lead_says({"plan_epics": [epic("e1")]}, scoped_piece("p1"))
        self.merge("p1")
        self.lead_says({"final_review": True})
        self.approve_review()
        self.finish("lead", files={".fleet-lead.json": {"actions": [{"done": "Epic done"}]}})
        entered, proceed = Event(), Event()
        approved = self.eng.team._approved

        def checked(job):
            result = approved(job)
            entered.set()
            self.assertTrue(proceed.wait(5))
            return result

        app = server.App(self.cfg, self.store, self.eng, wake=MagicMock(), ui_dir=None,
                         settings_path=self.root / "fleet.json")
        app.sessions.add("epic-test")
        headers = {"Cookie": "fm_session=epic-test", "Content-Type": "application/json"}
        with patch.object(self.eng.team, "_approved", side_effect=checked):
            runner = Thread(target=self.tick)
            runner.start()
            self.assertTrue(entered.wait(5))
            status, _, _ = app.handle("POST", f"/api/threads/{self.job}/messages", headers,
                                      json.dumps({"text": "Change acceptance"}).encode())
            proceed.set()
            runner.join(5)
        self.assertFalse(runner.is_alive())
        self.assertEqual(status, 202)
        self.assertEqual(self.store.epics(self.job)[0]["state"], "active")
        self.assertTrue(any("recheck epic approval" in c for c in self.store.checkpoints(self.job)))

    def test_whole_job_completion_rechecks_review_in_store(self):
        scope = self.store.review_scope(self.job)
        self.store.add_review(self.job, "", "final", 1, "frontier", "model", "approve", [], scope_hash=scope)
        self.eng.post_message(self.job, "Change acceptance")
        with self.assertRaisesRegex(ValueError, "stale"):
            self.store.set_state(self.job, "merged", require_review=True)
        self.assertEqual(self.thread()["state"], "queued")

    def test_restart_recovers_standing_team_summary_after_merged_state(self):
        self.store.set_state(self.job, "merged", "", completion_summary="Shipped after review")
        self.eng.team.recover()
        new = self.store.create_team("o/r", "Next request", dict(TEAM), ["o/r"], epic_mode=True,
                                     standing_team_id="main")
        self.assertEqual(json.loads(self.store.thread(new)["context_json"])[0]["summary"],
                         "Shipped after review")

    def test_accepted_epic_piece_cannot_be_reassigned_or_started_later(self):
        self.store.add_epics(self.job, [epic("e1"), epic("e2")])
        self.store.update_epic(self.job, "e1", "merged")
        self.store.update_epic(self.job, "e2", "active")
        self.store.add_pieces(self.job, [dict(piece("p1"), epic_id="e1")])
        self.store.update_piece(self.job, "p1", state="stuck")
        problems = lead.validate([{"reassign": {"p1": "local"}}], pieces=self.store.pieces(self.job),
                                 repos=["o/r", "o/kit"], builders=TEAM["builders"], readable=lambda _: True,
                                 piece_limit=10, approved=False, epic_mode=True, epics=self.store.epics(self.job))
        self.assertIn("piece p1 is outside the active epic", problems)
        self.store.update_piece(self.job, "p1", state="pending")
        self.assertEqual(self.eng.team._startable(self.thread(), self.store.pieces(self.job)), [])
        problems = lead.validate([{"done": "ship"}], pieces=self.store.pieces(self.job),
                                 repos=["o/r", "o/kit"], builders=TEAM["builders"], readable=lambda _: True,
                                 piece_limit=10, approved=True, epic_mode=True, epics=[])
        self.assertTrue(any("p1" in problem for problem in problems))

    def test_quota_review_restart_uses_fresh_checkout_after_scope_change(self):
        self.tick()
        self.lead_says({"plan_epics": [epic("e1")]}, scoped_piece("p1"))
        self.eng.team._start_final(self.thread(), TEAM, self.cfg.settings())
        # The reviewer is launched while p1 is still building.
        prior = self.live("final-review")
        self.assertIsNotNone(prior)
        self.store.update_attempt(prior["id"], status="quota-switch", finished_at=now())
        self.store.update_piece(self.job, "p1", state="merged", commit_sha="new-merge")
        self.eng.team._start_final(self.thread(), TEAM, self.cfg.settings())
        current = self.live("final-review")
        self.assertIsNotNone(current)
        self.assertEqual(current["continuation_of"], 0)
        self.assertNotEqual(current["review_scope_hash"], prior["review_scope_hash"])
        self.assertEqual(self.store.attempt(prior["id"])["status"], "scope-changed")

    def test_api_marks_approval_stale_after_owner_message(self):
        self.store.add_epics(self.job, [epic("e1")])
        active = self.store.active_epic(self.job)
        scope = self.store.review_scope(self.job, active)
        self.store.add_review(self.job, "e1", "epic", 1, "frontier", "model", "approve", [],
                              scope_hash=scope)
        app = server.App(self.cfg, self.store, self.eng, wake=MagicMock(), ui_dir=None,
                         settings_path=self.root / "fleet.json")
        app.sessions.add("epic-test")
        headers = {"Cookie": "fm_session=epic-test"}
        status, _, raw = app.handle("GET", f"/api/threads/{self.job}", headers, b"")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["epics"][0]["approved"])
        self.eng.post_message(self.job, "Change acceptance")
        _, _, raw = app.handle("GET", f"/api/threads/{self.job}", headers, b"")
        self.assertFalse(json.loads(raw)["epics"][0]["approved"])
