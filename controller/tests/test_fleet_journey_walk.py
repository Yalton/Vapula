"""The journey walk's result format and decision (vap-c6o8)."""

import json
import os
import tempfile
import unittest
from pathlib import Path

from fleet import journey_walk as walk


class JudgeTests(unittest.TestCase):
    def judge(self, data):
        return walk.judge(json.dumps(data))

    def test_passing_journeys_and_no_bugs_are_clean(self):
        outcome, journeys, bugs, problem = self.judge(
            {"journeys": [{"name": "read a lesson", "result": "pass", "observed": "shown"}], "bugs": []})
        self.assertEqual((outcome, len(journeys), bugs, problem), (walk.CLEAN, 1, [], ""))

    def test_an_epic_with_no_user_journeys_is_clean_when_it_says_why(self):
        self.assertEqual(self.judge({"journeys": [], "bugs": [], "no_journeys": "library only"})[0], walk.CLEAN)
        self.assertEqual(self.judge({"journeys": [], "bugs": []})[0], walk.INVALID)

    def test_bugs_make_the_walk_find_bugs(self):
        outcome, _, bugs, _ = self.judge({"journeys": [{"name": "quiz", "result": "fail"}],
                                          "bugs": [{"title": "Quiz errors", "body": "steps"}]})
        self.assertEqual((outcome, bugs[0]["title"]), (walk.BUGS, "Quiz errors"))

    def test_a_failed_journey_without_a_bug_is_not_accepted(self):
        self.assertEqual(self.judge({"journeys": [{"name": "quiz", "result": "fail"}], "bugs": []})[0],
                         walk.INVALID)

    def test_unreadable_results_are_invalid(self):
        for raw in ("", "not json", "[]", json.dumps({"journeys": "x", "bugs": []}),
                    json.dumps({"journeys": [{"name": "q", "result": "maybe"}], "bugs": []}),
                    json.dumps({"journeys": [], "bugs": [{"body": "no title"}]})):
            with self.subTest(raw=raw):
                self.assertEqual(walk.judge(raw)[0], walk.INVALID)

    def test_bugs_are_bounded(self):
        _, _, bugs, _ = self.judge({"journeys": [], "bugs": [{"title": "x" * 500, "body": "b"}] * 50})
        self.assertEqual(len(bugs), walk.MAX_BUGS)
        self.assertEqual(len(bugs[0]["title"]), walk.TITLE_CHARS)


class ResultFileTests(unittest.TestCase):
    def test_the_result_is_read_but_a_link_is_not_followed(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / walk.RESULT_FILE).write_text('{"journeys": []}')
            self.assertEqual(walk.read_result(root), '{"journeys": []}')
            os.remove(Path(root) / walk.RESULT_FILE)
            (Path(root) / "elsewhere").write_text("secret")
            os.symlink(Path(root) / "elsewhere", Path(root) / walk.RESULT_FILE)
            self.assertEqual(walk.read_result(root), "")
            self.assertEqual(walk.read_result(Path(root) / "missing"), "")


class PromptTests(unittest.TestCase):
    def test_the_prompt_names_the_epic_its_pieces_and_earlier_bugs(self):
        text = walk.prompt(repo="o/r", epic={"id": "vap-m3", "title": "M3", "description": "Quizzes."},
                           children=[{"id": "vap-m3.1", "title": "Quiz page"}],
                           try_command="npm run dev", previous=["Quiz errors"])
        for part in ("Epic vap-m3: M3", "Quizzes.", "vap-m3.1: Quiz page",
                     "Quiz errors", "npm run dev", "Playwright MCP", walk.RESULT_FILE):
            self.assertIn(part, text)

    def test_the_prompt_names_the_later_epics_whose_work_is_not_a_bug_here(self):
        """vap-vi32: the walk of M1 ("No CLI in this epic") filed "README promises a command
        line but there is none"; the command line was all of M2, the epic waiting for M1."""
        epic = {"id": "tally-baj", "title": "M1 library", "description": "No CLI in this epic."}
        later = [{"id": "tally-88k", "title": "M2 command line", "description": "The tally command.\n" + "x" * 900}]
        text = walk.prompt(repo="o/tally", epic=epic, children=[], later=later)
        self.assertIn("- tally-88k: M2 command line: The tally command. xxx", text)
        self.assertIn("is not a bug", text)
        self.assertLess(len(text), len(walk.prompt(repo="o/tally", epic=epic, children=[])) + 900)
        self.assertNotIn("is not a bug", walk.prompt(repo="o/tally", epic=epic, children=[]))


if __name__ == "__main__":
    unittest.main()
