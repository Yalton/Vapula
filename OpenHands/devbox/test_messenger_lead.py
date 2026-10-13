import json
import os
import tempfile
import unittest
from pathlib import Path

from messenger import lead


def piece(pid, **extra):
    return {"id": pid, "repo": "o/r", "title": "T", "description": "D", "acceptance": "A",
            "builder": "forge", "depends_on": [], **extra}


class ReadTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.ws = Path(self.dir.name)

    def write(self, data):
        (self.ws / lead.LEAD_FILE).write_text(data if isinstance(data, str) else json.dumps(data))

    def test_actions_are_read_cleaned_and_the_file_removed(self):
        self.write({"actions": [{"say": "hi\x07 there"}, {"add_pieces": [piece("p1")]}, {"done": "ok"}]})
        actions, problems = lead.read_actions(self.ws)
        self.assertEqual(problems, [])
        self.assertEqual(actions[0], {"say": "hi there"})
        self.assertEqual(actions[1]["add_pieces"][0]["id"], "p1")
        self.assertFalse((self.ws / lead.LEAD_FILE).exists())

    def test_missing_symlinked_or_malformed_files_are_problems(self):
        self.assertEqual(lead.read_actions(self.ws)[0], None)
        os.symlink("/etc/passwd", self.ws / lead.LEAD_FILE)
        self.assertEqual(lead.read_actions(self.ws)[0], None)
        for bad in ("{", {"actions": "x"}, {"actions": [{"fly": 1}]}, {"actions": [{"say": 1}]},
                    {"actions": [{"say": "a", "done": "b"}]},
                    {"actions": [{"add_pieces": [piece("p1", title="")]}]},
                    {"actions": [{"add_pieces": [piece("P 1")]}]},
                    {"actions": [{"reassign": {"p1": 3}}]},
                    {"actions": [{"read_repos": ["o/.."]}]}, {"actions": [{"ask_repo": "../r"}]},
                    {"actions": [{"add_pieces": [piece("p1", repo="./r")]}]}):
            with self.subTest(bad=bad):
                self.write(bad)
                actions, problems = lead.read_actions(self.ws)
                self.assertIsNone(actions)
                self.assertTrue(problems)

    def test_ids_with_leading_zeros_are_refused_so_p01_never_shadows_p1(self):
        for bad in ({"add_pieces": [piece("p01")]}, {"add_pieces": [piece("p2", depends_on=["p01"])]},
                    {"reassign": {"p01": "forge"}}, {"cancel_pieces": ["p00"], "why": "x"},
                    {"plan_epics": [{"id": "e01", "title": "T", "description": "D", "acceptance": "A"}]}):
            with self.subTest(bad=bad):
                self.write({"actions": [bad]})
                self.assertIsNone(lead.read_actions(self.ws)[0])
        self.write({"actions": [{"add_pieces": [piece("p0"), piece("p10", depends_on=["p0"])]}]})
        self.assertEqual([p["id"] for p in lead.read_actions(self.ws)[0][0]["add_pieces"]], ["p0", "p10"])

    def test_why_is_refused_on_actions_that_would_drop_it(self):
        for bad in ({"say": "hi", "why": "x"}, {"add_pieces": [piece("p1")], "why": "x"},
                    {"reassign": {"p1": "forge"}, "why": "x"}, {"final_review": True, "why": "x"}):
            with self.subTest(bad=bad):
                self.write({"actions": [bad]})
                actions, problems = lead.read_actions(self.ws)
                self.assertIsNone(actions)
                self.assertIn("why", problems[0])
        self.write({"actions": [{"ask_repo": "o/kit", "why": "shared code"}, {"cancel_pieces": ["p1"], "why": "x"}]})
        self.assertEqual([a["why"] for a in lead.read_actions(self.ws)[0]], ["shared code", "x"])

    def test_a_message_action_is_read_with_its_text_cleaned(self):
        self.write({"actions": [{"message": {"to": "p2", "text": "use\x07 the kit"}},
                                {"message": {"to": "builders", "text": "rebase", "urgent": True}}]})
        actions, problems = lead.read_actions(self.ws)
        self.assertEqual(problems, [])
        self.assertEqual(actions, [{"message": {"to": "p2", "text": "use the kit", "urgent": False}},
                                   {"message": {"to": "builders", "text": "rebase", "urgent": True}}])

    def test_a_malformed_message_action_is_a_problem(self):
        for bad in ({"message": "p2: hi"}, {"message": {"text": "hi"}}, {"message": {"to": 2, "text": "hi"}},
                    {"message": {"to": "p2", "text": ""}}, {"message": {"to": "p2", "text": "x" * 4001}},
                    {"message": {"to": "p2", "text": "hi", "urgent": "yes"}},
                    {"message": {"to": "p2", "text": "hi", "from": "p1"}},
                    {"message": {"to": "p2", "text": "hi"}, "why": "x"}):
            with self.subTest(bad=bad):
                self.write({"actions": [bad]})
                actions, problems = lead.read_actions(self.ws)
                self.assertIsNone(actions)
                self.assertTrue(problems)


class ValidateTests(unittest.TestCase):
    KW = dict(repos=["o/r", "o/kit"], builders=["forge", "clio"], readable=lambda repo: repo.startswith("o/"),
              piece_limit=4, approved=False)

    def check(self, actions, pieces=()):
        return lead.validate(actions, pieces=list(pieces), **self.KW)

    def test_a_good_batch_passes(self):
        self.assertEqual(self.check([{"add_pieces": [piece("p1"), piece("p2", depends_on=["p1"])]},
                                     {"say": "go"}]), [])

    def test_every_rejection_rule(self):
        existing = [dict(piece("p1"), state="merged"), dict(piece("p2"), state="cancelled"),
                    dict(piece("p3"), state="building")]
        cases = {
            "reused id": [{"add_pieces": [piece("p1")]}],
            "unknown dependency": [{"add_pieces": [piece("p4", depends_on=["p9"])]}],
            "cancelled dependency": [{"add_pieces": [piece("p4", depends_on=["p2"])]}],
            "cycle": [{"add_pieces": [piece("p4", depends_on=["p5"]), piece("p5", depends_on=["p4"])]}],
            "repository": [{"add_pieces": [piece("p4", repo="x/y")]}],
            "builder": [{"add_pieces": [piece("p4", builder="nova")]}],
            "limit": [{"add_pieces": [piece("p4"), piece("p5"), piece("p6"), piece("p7")]}],
            "reassign started": [{"reassign": {"p3": "clio"}}],
            "reassign builder": [{"reassign": {"p9": "clio"}}],
            "cancel merged": [{"cancel_pieces": ["p1"], "why": "x"}],
            "done unapproved": [{"done": "all good"}],
            "read unknown": [{"read_repos": ["z/z"]}],
        }
        for name, actions in cases.items():
            with self.subTest(name):
                self.assertTrue(self.check(actions, existing))

    def test_cancel_in_a_batch_blocks_later_dependency_and_reassign(self):
        existing = [dict(piece("p1"), state="pending")]
        for later in ({"add_pieces": [piece("p2", depends_on=["p1"])]}, {"reassign": {"p1": "clio"}}):
            with self.subTest(later=later):
                self.assertTrue(self.check([{"cancel_pieces": ["p1"], "why": "x"}, later], existing))

    def test_cancelling_an_already_cancelled_piece_is_idempotent(self):
        cancelled = [dict(piece("p1"), state="cancelled")]
        self.assertEqual(self.check([{"cancel_pieces": ["p1"], "why": "again"}], cancelled), [])
        self.assertEqual(self.check([{"cancel_pieces": ["p1", "p1"], "why": "twice"}],
                                    [dict(piece("p1"), state="pending")]), [])

    def test_long_chains_do_not_recurse(self):
        edges = {f"p{i}": [f"p{i - 1}"] for i in range(1, 5000)}
        edges["p0"] = []
        self.assertFalse(lead._cycle(edges))
        edges["p0"] = ["p4999"]
        self.assertTrue(lead._cycle(edges))

    def test_over_limit_batches_return_the_limit_problem(self):
        chain = [piece("p0")] + [piece(f"p{i}", depends_on=[f"p{i - 1}"]) for i in range(1, 999)]
        problems = self.check([{"add_pieces": chain}])
        self.assertIn("a job may have at most 4 unfinished pieces at once", problems)

    def test_the_limit_counts_only_unfinished_pieces(self):
        done = [dict(piece(f"p{i}"), state=state) for i, state in
                enumerate(("merged", "merged", "stuck", "cancelled", "merged", "cancelled"), 1)]
        self.assertEqual(self.check([{"add_pieces": [piece(f"p{i}") for i in range(7, 11)]}], done), [])
        open_ = done + [dict(piece("p7"), state="pending"), dict(piece("p8"), state="awaiting-ci")]
        self.assertEqual(self.check([{"add_pieces": [piece("p9"), piece("p10")]}], open_), [])
        self.assertIn("a job may have at most 4 unfinished pieces at once",
                      self.check([{"add_pieces": [piece("p9"), piece("p10"), piece("p11")]}], open_))

    def test_cancelling_in_the_batch_makes_room_and_reassigning_a_stuck_piece_takes_it(self):
        full = [dict(piece(f"p{i}"), state="pending") for i in range(1, 5)] + [dict(piece("p5"), state="stuck")]
        self.assertEqual(self.check([{"cancel_pieces": ["p1"], "why": "x"}, {"add_pieces": [piece("p6")]}], full),
                         [])
        self.assertIn("a job may have at most 4 unfinished pieces at once",
                      self.check([{"reassign": {"p5": "clio"}}], full))

    def test_done_is_refused_while_a_piece_is_unfinished_or_added_in_the_batch(self):
        approved = {**self.KW, "approved": True}
        for state in ("pending", "building", "reviewing", "publishing", "awaiting-ci"):
            with self.subTest(state=state):
                existing = [dict(piece("p1"), state="merged"), dict(piece("p2"), state=state)]
                self.assertTrue(lead.validate([{"done": "ok"}], pieces=existing, **approved))
        self.assertTrue(lead.validate([{"add_pieces": [piece("p5")]}, {"done": "ok"}], pieces=[], **approved))
        finished = [dict(piece("p1"), state="merged"), dict(piece("p2"), state="stuck")]
        self.assertEqual(lead.validate([{"cancel_pieces": ["p2"], "why": "x"}, {"done": "ok"}],
                                       pieces=finished, **approved), [])

    def test_done_is_allowed_after_an_approving_final_review(self):
        self.assertEqual(lead.validate([{"done": "ok"}], pieces=[], **{**self.KW, "approved": True}), [])

    def test_final_review_waits_for_unfinished_pieces_including_new_batch_pieces(self):
        for state in ("pending", "building", "reviewing", "publishing", "awaiting-ci"):
            with self.subTest(state=state):
                pieces = [dict(piece("p1"), state="merged"), dict(piece("p2"), state=state)]
                self.assertIn("final review needs every piece merged, stuck or cancelled: p2",
                              self.check([{"final_review": True}], pieces))
        self.assertIn("final review needs every piece merged, stuck or cancelled: p3",
                      self.check([{"add_pieces": [piece("p3")]}, {"final_review": True}]))
        self.assertIn("pieces cannot change after final review in the same batch",
                      self.check([{"final_review": True}, {"add_pieces": [piece("p3")]}]))
        finished = [dict(piece("p1"), state="merged"), dict(piece("p2"), state="stuck")]
        self.assertIn("pieces cannot change after final review in the same batch",
                      self.check([{"final_review": True}, {"reassign": {"p2": "clio"}}], finished))
        self.assertEqual(self.check([{"cancel_pieces": ["p2"], "why": "x"}, {"final_review": True}],
                                    finished), [])

    @staticmethod
    def message(to, text="hi"):
        return {"message": {"to": to, "text": text, "urgent": False}}

    def test_messages_go_to_unfinished_pieces_reviewers_and_the_final_reviewer(self):
        existing = [dict(piece("p1"), state="building"), dict(piece("p2"), state="stuck")]
        batch = [self.message(to) for to in ("p1", "p2", "reviewer:p1", "final-reviewer", "builders")]
        self.assertEqual(self.check(batch, existing), [])

    def test_a_message_to_a_bad_closed_or_own_address_is_refused(self):
        existing = [dict(piece("p1"), state="merged"), dict(piece("p2"), state="cancelled"),
                    dict(piece("p3"), state="building")]
        cases = {"lead": "the lead does not message itself", "owner": "no such address",
                 "p01": "no such address", "reviewer:": "no such address", "p9": "not an unfinished piece",
                 "p1": "not an unfinished piece", "reviewer:p2": "not an unfinished piece"}
        for to, problem in cases.items():
            with self.subTest(to=to):
                problems = self.check([self.message(to)], existing)
                self.assertEqual(len(problems), 1)
                self.assertIn(problem, problems[0])
        self.assertIn("no piece is unfinished", self.check([self.message("builders")], existing[:2])[0])

    def test_a_piece_added_earlier_in_the_batch_may_be_messaged_and_one_cancelled_may_not(self):
        self.assertEqual(self.check([{"add_pieces": [piece("p1")]}, self.message("p1"),
                                     self.message("reviewer:p1")]), [])
        self.assertTrue(self.check([self.message("p1"), {"add_pieces": [piece("p1")]}]))
        existing = [dict(piece("p1"), state="pending")]
        self.assertTrue(self.check([{"cancel_pieces": ["p1"], "why": "x"}, self.message("p1")], existing))
        self.assertEqual(self.check([self.message("p1"), {"cancel_pieces": ["p1"], "why": "x"}], existing), [])

    def test_a_batch_may_not_pass_the_jobs_remaining_messages(self):
        existing = [dict(piece(f"p{i}"), state="building") for i in (1, 2, 3)] + [dict(piece("p4"), state="merged")]
        batch = [self.message("p1"), self.message("builders", "all")]  # one, then one per unfinished piece
        self.assertEqual(lead.validate(batch, pieces=existing, **self.KW, messages_left=4), [])
        self.assertEqual(lead.validate(batch, pieces=existing, **self.KW), [])  # not counted
        problems = lead.validate(batch, pieces=existing, **self.KW, messages_left=3)
        self.assertEqual(problems, ["the batch sends 4 messages and the job may send 3 more"])
        self.assertTrue(lead.validate([self.message("p1")], pieces=existing, **self.KW, messages_left=0))
        self.assertEqual(lead.validate([{"say": "no messages"}], pieces=existing, **self.KW, messages_left=0), [])

    def test_messages_the_store_refuses_or_skips_as_repeats_are_not_counted(self):
        existing = [dict(piece(f"p{i}"), state="building") for i in (1, 2, 3)]
        recent = {("p1", "rebase"), ("p2", "rebase"), ("reviewer:p1", "look")}
        batch = [self.message("builders", "rebase"), self.message("reviewer:p1", "look"),
                 self.message("p3", "twice"), self.message("p3", "twice")]
        # Only p3's first message stores a row: the broadcast skips p1 and p2, the others are repeats.
        self.assertEqual(lead.validate(batch, pieces=existing, **self.KW, messages_left=2, lead_sent=recent), [])
        self.assertTrue(lead.validate(batch, pieces=existing, **self.KW, messages_left=1))
        self.assertEqual(lead.validate(batch[:1], pieces=existing, **self.KW, messages_left=1, lead_sent=recent), [])


class StateTests(unittest.TestCase):
    def test_state_lists_everything_the_lead_needs(self):
        state = lead.lead_state(request="Add co-op", messages=["also lobby"], repos=["o/r"],
                                builders=[{"agent": "forge", "name": "Forge", "tier": "local", "model": "q"}],
                                pieces=[dict(piece("p1"), state="merged", pr_url="u", note="",
                                             review_notes=["fine"])],
                                final_reviews=[], checkpoint="piece-merged:p1",
                                limits={"pieces_left": 11, "lead_runs_left": 24, "final_reviews_left": 2})
        self.assertEqual(state["request"], "Add co-op")
        self.assertEqual(state["pieces"][0]["review_notes"], ["fine"])
        self.assertEqual(set(state), {"request", "messages", "repos", "builders", "pieces", "final_reviews",
                                      "checkpoint", "limits", "older_merged_by_repo", "agent_messages",
                                      "message_refusals"})
        self.assertEqual((state["agent_messages"], state["message_refusals"]), ([], []))

    def test_agent_messages_list_earlier_ones_first_marked_earlier(self):
        def message(text, sender="p2"):
            return {"id": 1, "from": sender, "from_role": "builder", "from_piece": sender, "to": "lead",
                    "text": text, "urgent": False, "at": "2026-10-12T10:00:00+00:00"}

        state = lead.lead_state(request="r", messages=[], repos=["o/r"], builders=[], pieces=[], final_reviews=[],
                                checkpoint="agent-message:p2", limits={"agent_wakes_left": 3},
                                message_refusals=[{"id": "x", "type": "fleet.message-refused", "to": "p3",
                                                   "text": "hi", "refused": "repeat", "error": "already sent"}],
                                agent_messages={"messages": [dict(message("new"), urgent=True)], "more": True,
                                                "earlier": [message("old", "p1")]})
        self.assertEqual(state["agent_messages"], [
            {"id": 1, "from": "p1", "piece": "p1", "text": "old", "urgent": False,
             "at": "2026-10-12T10:00:00+00:00", "earlier": True},
            {"id": 1, "from": "p2", "piece": "p2", "text": "new", "urgent": True,
             "at": "2026-10-12T10:00:00+00:00", "earlier": False}])
        self.assertEqual(state["message_refusals"], [{"to": "p3", "text": "hi", "error": "already sent"}])
        self.assertTrue(state["agent_messages_more"])
        self.assertEqual(state["limits"], {"agent_wakes_left": 3})
