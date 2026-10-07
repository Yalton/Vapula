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
        for needle in (".fleet-final-review.json", "git diff abc", ".fleet-repos/o__kit", "git diff def"):
            self.assertIn(needle, final)
