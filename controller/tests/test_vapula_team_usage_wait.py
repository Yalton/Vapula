"""Team members pause at a vendor usage limit, save their work, and resume at the reset (vap-6e0u)."""

import time
from pathlib import Path
from unittest.mock import MagicMock, patch

from fleet import recovery
from vapula import capacity, engine
from vapula.store import now
from team_fixture import TEAM, TeamCase, _prepared, piece

LIMIT = "You've hit your usage limit. Try again later."


class UsageCase(TeamCase):
    def setUp(self):
        super().setUp()
        self.blocked = {"codex": None, "claude": None}  # provider -> reset epoch while blocked
        self.cap.decide.side_effect = self.decide
        self.cap.blocked_until.side_effect = lambda c: (self.blocked.get(c.provider) if c.provider
                                                         else self.blocked.get("claude"))
        self.cap.over_fleet_gate.return_value = False
        self.saved = MagicMock(side_effect=lambda workspace, ref, message, **kw: "wipsha")
        for p in (patch("fleet.recovery.save_wip", self.saved),
                  patch("fleet.recovery.import_candidate", side_effect=self.imported),
                  patch("fleet.recovery.prepare_resume", side_effect=_prepared),
                  patch("fleet.recovery.delete_wip_refs")):
            started = p.start()
            self.addCleanup(p.stop)
            if p.attribute == "delete_wip_refs":
                self.deleted = started
            if p.attribute == "prepare_resume":
                self.resumed_from = started

    @staticmethod
    def imported(source, workdir, *args, **kwargs):
        _prepared(workdir)
        return MagicMock(workspace=Path(workdir), changed=True)

    def decide(self, contact):
        if contact.tier == "local":
            return "local", ""
        provider = contact.provider or "claude"
        if self.blocked.get(provider):
            return None, f"{provider} at 7d 100% (gate 70%)"
        return provider, ""

    def plan(self, *new):
        self.tick()
        self.lead_says({"add_pieces": list(new)})

    def hit_limit(self, role, piece_id=""):
        """The live *role* worker ends ERROR on a vendor usage-limit error; returns the attempt."""
        attempt = self.live(role, piece_id)
        self.assertIsNotNone(attempt, f"no live {role} {piece_id}")
        Path(attempt["workspace"]).mkdir(parents=True, exist_ok=True)
        self.store.add_events(self.job, [{"id": f"lim-{attempt['id']}", "type": "error", "error": LIMIT}],
                              piece_id=piece_id, role=role)
        self.status[attempt["id"]] = "ERROR"
        return attempt


class BuilderPauseTests(UsageCase):
    def test_a_codex_builder_at_its_limit_saves_its_work_and_waits_instead_of_going_local(self):
        self.plan(piece("p1", builder="codex"))
        self.blocked["codex"] = time.time() + 3600
        first = self.hit_limit("builder", "p1")
        self.launch.reset_mock()
        self.tick()
        paused = self.store.attempt(first["id"])
        self.assertEqual(paused["status"], "usage-wait")
        self.assertEqual(paused["wip_sha"], "wipsha")
        self.assertEqual(self.saved.call_args.args[1], recovery.wip_ref(self.job, first["id"]))
        self.assertEqual(self.saved.call_args.kwargs["remote_url"], "https://g/o/r.git")
        self.assertIsNone(self.live("builder", "p1"))
        self.launch.assert_not_called()
        p = self.store.piece(self.job, "p1")
        self.assertEqual(p["state"], "building")
        self.assertIn("waiting for usage reset", p["note"])

    def test_a_job_with_every_piece_paused_shows_usage_wait_with_the_reset_time(self):
        self.plan(piece("p1", builder="codex"))
        reset = time.time() + 3600
        self.blocked["codex"] = reset
        self.hit_limit("builder", "p1")
        self.tick()
        self.tick()
        job = self.thread()
        self.assertEqual(job["state"], "usage-wait", job["reason"])
        self.assertIn("waiting for usage reset", job["reason"])
        self.assertEqual(job["resume_at"], engine._iso(reset))
        self.assertIsNone(self.live("builder", "p1"))

    def test_at_the_reset_the_same_builder_resumes_on_its_provider_with_a_continue_prompt(self):
        self.plan(piece("p1", builder="codex"))
        self.blocked["codex"] = time.time() + 3600
        first = self.hit_limit("builder", "p1")
        self.tick()
        self.tick()
        self.blocked["codex"] = None
        self.launch.reset_mock()
        self.tick()
        resumed = self.live("builder", "p1")
        self.assertIsNotNone(resumed)
        self.assertEqual((resumed["agent"], resumed["provider"]), ("codex", "codex"))
        self.assertEqual(resumed["continuation_of"], first["id"])
        self.assertIn("Continue where you left off", self.launch.call_args.args[1])
        self.assertEqual(self.store.attempt(first["id"])["status"], "continued")
        self.assertNotEqual(self.thread()["state"], "usage-wait")
        self.assertEqual(self.thread()["resume_at"], "")

    def test_a_resume_whose_checkout_is_gone_starts_from_the_wip_ref(self):
        self.plan(piece("p1", builder="codex"))
        self.blocked["codex"] = time.time() + 3600
        first = self.hit_limit("builder", "p1")
        self.tick()
        import shutil
        shutil.rmtree(first["workspace"])
        self.blocked["codex"] = None
        self.tick()
        self.assertIsNotNone(self.live("builder", "p1"))
        kwargs = self.resumed_from.call_args.kwargs
        self.assertEqual(kwargs["wip_ref"], recovery.wip_ref(self.job, first["id"]))
        self.assertEqual(kwargs["wip_sha"], "wipsha")
        self.assertEqual(kwargs["base"], first["starting_sha"])

    def test_only_the_paused_piece_waits_while_another_keeps_building(self):
        self.plan(piece("p1", builder="codex"), piece("p2", builder="local"))
        self.blocked["codex"] = time.time() + 3600
        self.hit_limit("builder", "p1")
        self.tick()
        self.tick()
        self.assertEqual(self.thread()["state"], "running")
        self.assertIsNotNone(self.live("builder", "p2"))
        self.assertIn("waiting for usage reset", self.store.piece(self.job, "p1")["note"])

    def test_limit_errors_while_usage_reads_available_are_bounded(self):
        self.plan(piece("p1", builder="codex"))
        for _ in range(engine.USAGE_PAUSE_LIMIT):
            attempt = self.hit_limit("builder", "p1")
            self.tick()
            if self.thread()["state"] == "needs-you":
                break
            self.assertIsNone(self.live("builder", "p1"))  # a misread pause still waits a recheck
            self.tick()
            self.assertIsNone(self.live("builder", "p1"))
            self.store.update_attempt(attempt["id"], finished_at=engine._iso(
                time.time() - capacity.USAGE_RECHECK_SECONDS - 1))
            self.tick()
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("usage-limit error while its usage read as available", self.thread()["reason"])

    def test_merging_the_job_deletes_its_wip_refs_per_repository(self):
        self.plan(piece("p1", repo="o/kit", builder="codex"))
        self.blocked["codex"] = time.time() + 3600
        first = self.hit_limit("builder", "p1")
        self.tick()
        self.assertEqual(self.saved.call_args.kwargs["remote_url"], "https://g/o/kit.git")
        self.eng._drop_wip_refs(self.thread())
        self.deleted.assert_called_once_with("https://g/o/kit.git", [recovery.wip_ref(self.job, first["id"])],
                                             token="T")
        self.assertEqual(self.store.attempt(first["id"])["wip_sha"], "")

    def test_a_job_that_finishes_deletes_its_wip_refs(self):
        self.plan(piece("p1", builder="codex"))
        self.blocked["codex"] = time.time() + 3600
        first = self.hit_limit("builder", "p1")
        self.tick()
        self.blocked["codex"] = None
        self.tick()
        self.finish("builder", "p1")
        self.tick()
        self.review("p1", "approve")
        self.git.pull.return_value = {"state": "open", "merged": True}
        self.tick()
        self.lead_says({"final_review": True})
        self.finish("final-review", files={".fleet-final-review.json": {"verdict": "approve"}})
        self.tick()
        self.tick()
        self.deleted.assert_not_called()
        self.lead_says({"done": "Co-op is in."})
        self.assertEqual(self.thread()["state"], "merged")
        self.deleted.assert_called_once_with("https://g/o/r.git", [recovery.wip_ref(self.job, first["id"])],
                                             token="T")

    def test_an_auto_builder_with_a_local_fallback_still_continues_locally(self):
        self.plan(piece("p1", builder="codex"))
        attempt = self.hit_limit("builder", "p1")
        with patch.object(self.eng, "quota_fallback", return_value=True):
            self.tick()
        self.assertEqual(self.store.attempt(attempt["id"])["status"], "quota-switch")
        self.saved.assert_not_called()


class LeadAndReviewPauseTests(UsageCase):
    def test_a_paused_lead_resumes_on_its_frontier_provider_not_local(self):
        self.tick()
        self.blocked["claude"] = time.time() + 3600
        first = self.hit_limit("lead")
        self.tick()
        self.tick()
        self.assertEqual(self.store.attempt(first["id"])["status"], "usage-wait")
        self.assertIsNone(self.live("lead"))
        self.assertEqual(self.thread()["state"], "usage-wait", self.thread()["reason"])
        self.saved.assert_not_called()  # a lead holds no code
        settled = self.thread()
        self.tick()
        self.assertEqual(self.thread()["version"], settled["version"])  # a wait writes nothing per tick
        self.assertEqual(self.thread()["reason"], settled["reason"])
        self.blocked["claude"] = None
        self.tick()
        resumed = self.live("lead")
        self.assertIsNotNone(resumed)
        self.assertEqual(resumed["provider"], "claude")
        self.assertEqual(resumed["continuation_of"], first["id"])

    def test_a_paused_piece_reviewer_resumes_as_the_same_reviewer(self):
        self.plan(piece("p1"))
        self.finish("builder", "p1")
        self.tick()
        review = self.live("piece-review", "p1")
        self.assertEqual(review["agent"], TEAM["piece_reviewer"])
        self.blocked["claude"] = time.time() + 3600
        self.hit_limit("piece-review", "p1")
        self.tick()
        self.assertEqual(self.store.attempt(review["id"])["status"], "usage-wait")
        self.assertIsNone(self.live("piece-review", "p1"))
        self.blocked["claude"] = None
        self.tick()
        resumed = self.live("piece-review", "p1")
        self.assertEqual((resumed["agent"], resumed["provider"]), ("claude", "claude"))
        self.assertEqual(resumed["continuation_of"], review["id"])


if __name__ == "__main__":
    import unittest
    unittest.main()
