import json
import tempfile
import unittest
from pathlib import Path

from messenger import review, team_prompts


class VerdictTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.ws = Path(self.dir.name)

    def put(self, name, data):
        (self.ws / name).write_text(json.dumps(data))

    def test_piece_verdicts(self):
        self.put(review.PIECE_FILE, {"verdict": "changes", "notes": ["add a test\x00"]})
        self.assertEqual(review.read_verdict(self.ws, "piece"), ({"verdict": "changes", "notes": ["add a test"]}, ""))
        self.assertFalse((self.ws / review.PIECE_FILE).exists())

    def test_final_verdicts(self):
        self.put(review.FINAL_FILE, {"verdict": "gaps", "gaps": ["no lobby"]})
        self.assertEqual(review.read_verdict(self.ws, "final")[0], {"verdict": "gaps", "gaps": ["no lobby"]})

    def test_bad_verdicts(self):
        for data in ({"verdict": "maybe"}, {"verdict": "changes", "notes": "x"}, {"verdict": "approve",
                     "notes": [""]}, [], {"verdict": "gaps", "gaps": ["x"] * 21}):
            with self.subTest(data=data):
                self.put(review.PIECE_FILE, data)
                self.put(review.FINAL_FILE, data)
                self.assertIsNone(review.read_verdict(self.ws, "piece")[0])
                self.assertIsNone(review.read_verdict(self.ws, "final")[0])
        self.assertIsNone(review.read_verdict(self.ws, "piece")[0])

    def test_changes_and_gaps_verdicts_must_say_what(self):
        for kind, name, data in (("piece", review.PIECE_FILE, {"verdict": "changes"}),
                                 ("piece", review.PIECE_FILE, {"verdict": "changes", "notes": []}),
                                 ("final", review.FINAL_FILE, {"verdict": "gaps"}),
                                 ("final", review.FINAL_FILE, {"verdict": "gaps", "gaps": []})):
            with self.subTest(data=data):
                self.put(name, data)
                result, problem = review.read_verdict(self.ws, kind)
                self.assertIsNone(result)
                self.assertIn("at least one", problem)
        self.put(review.PIECE_FILE, {"verdict": "approve", "notes": []})
        self.assertEqual(review.read_verdict(self.ws, "piece")[0], {"verdict": "approve", "notes": []})
        self.put(review.FINAL_FILE, {"verdict": "approve"})
        self.assertEqual(review.read_verdict(self.ws, "final")[0], {"verdict": "approve", "gaps": []})

    def test_final_message_fallback_uses_piece_schema(self):
        valid = '{"verdict":"changes","notes":["fix edge case"]}'
        self.assertEqual(review.read_verdict(self.ws, "piece", valid),
                         ({"verdict": "changes", "notes": ["fix edge case"]}, ""))

    def test_final_message_fallback_rejects_invalid_input(self):
        for message in (
            "not json",
            "x" * (review.LIMIT + 1),
            '{"verdict":"approve","gaps":[]}',
            '{"verdict":"changes","notes":"not a list"}',
        ):
            with self.subTest(message=message[:40]):
                self.assertIsNone(review.read_verdict(self.ws, "piece", message)[0])

    def test_invalid_file_does_not_fall_back_to_message(self):
        (self.ws / review.PIECE_FILE).write_text("not json")
        result, problem = review.read_verdict(self.ws, "piece", '{"verdict":"approve"}')
        self.assertIsNone(result)
        self.assertIn("not valid JSON", problem)

class PromptTests(unittest.TestCase):
    PIECE = {"id": "p2", "repo": "o/r", "title": "Lobby", "description": "Lobby screen", "acceptance": "Two join"}

    def test_lead_prompt_names_its_files_and_rules(self):
        text = team_prompts.lead_prompt(main_repo="o/r", other_repos=["o/kit"])
        for needle in (".fleet-lead-state.json", ".fleet-lead.json", ".fleet-repos/o__kit", "cheapest",
                       "FLEET_CATALOG_URL", "add_pieces", "done"):
            self.assertIn(needle, text)

    def test_builder_prompt_carries_the_piece_and_review_notes(self):
        text = team_prompts.builder_prompt(request="Add co-op", piece=self.PIECE,
                                           merged=[{"title": "Sync", "pr_url": "u1"}],
                                           verify_command="make test", notes=["add a test"], previous_failure="")
        for needle in ("Lobby screen", "Two join", "Sync", "u1", "make test", "add a test", ".fleet-assumptions.md"):
            self.assertIn(needle, text)

    def test_review_prompts_name_their_verdict_files(self):
        self.assertIn(".fleet-review.json", team_prompts.piece_review_prompt(
            request="r", piece=self.PIECE, starting_sha="abc", lead_note=""))
        final = team_prompts.final_review_prompt(request="r", messages=[], pieces=[dict(self.PIECE, pr_url="u")],
                                                 bases={"o/r": "abc", "o/kit": "def"})
        for needle in (".fleet-final-review.json", "after commit abc", ".fleet-repos/o__kit", "after commit def",
                       "cannot run commands"):
            self.assertIn(needle, final)
        # Review workers have no shell, so neither prompt tells them to run git or the tests.
        piece_prompt = team_prompts.piece_review_prompt(request="r", piece=self.PIECE, starting_sha="abc",
                                                        lead_note="", changed=["M app.py", "A tests/test_app.py"])
        for prompt in (piece_prompt, final):
            self.assertNotIn("git diff", prompt)
            self.assertNotIn("run the tests", prompt)
            self.assertNotIn("run tests", prompt)
        self.assertIn("since commit abc:\n- M app.py\n- A tests/test_app.py\nYou can read files", piece_prompt)
        self.assertIn("the list is unavailable", team_prompts.piece_review_prompt(
            request="r", piece=self.PIECE, starting_sha="abc", lead_note=""))

    def test_lead_and_piece_review_prompt_guidance(self):
        lead = team_prompts.lead_prompt(main_repo="o/r", other_repos=[])
        self.assertIn("cancelled piece is already resolved", lead)
        prompt = team_prompts.piece_review_prompt(
            request="r", piece=self.PIECE, starting_sha="abc", lead_note="")
        self.assertIn("as your last step", prompt)
