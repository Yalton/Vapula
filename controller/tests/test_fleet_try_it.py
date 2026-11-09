"""The try-it requirement (vap-i59i): workers use what they build, reviewers check the record."""

import tempfile
import unittest
from pathlib import Path

from fleet import evidence, project, try_it
from vapula import publication_review, team_prompts


class TryItTests(unittest.TestCase):
    def test_the_instruction_names_each_way_to_try_and_the_record(self):
        text = try_it.instruction()
        for tool in ("Playwright MCP", "eyesol8", "godot --headless", "Command-line program"):
            self.assertIn(tool, text)
        self.assertIn(f"`{try_it.NOTE_PATH}`", text)
        self.assertIn("## Tried it", text)
        self.assertIn("Find how to start the program in README.md or AGENTS.md", text)
        self.assertIn("/work/.fleet-evidence/tried-it.md", try_it.instruction(root="/work"))

    def test_a_repository_may_say_how_its_program_starts(self):
        config = project.config("o/r", lambda path: '{"try_command": "python -m tally summary x.csv"}'
                                if path == project.CONFIG_PATH else None)
        self.assertEqual(try_it.start_command(config), "python -m tally summary x.csv")
        self.assertIn("starts its program with: python -m tally summary x.csv",
                      try_it.instruction(try_it.start_command(config)))
        bad = project.config("o/r", lambda path: '{"try_command": 3}' if path == project.CONFIG_PATH else None)
        self.assertEqual(bad["try_command"], "")

    def test_the_review_prompt_carries_the_record_or_its_absence(self):
        common = dict(intent="add a page", summary="", assumptions="", verification="passed",
                      changed="app.py", patch="", sha="abc")
        none = publication_review.prompt(**common, tried_it="")
        self.assertIn("(none: the builder left no Tried it record)", none)
        self.assertIn("Return `changes` when the diff changes something a user can reach", none)
        self.assertIn("echoes its input", none)
        tried = publication_review.prompt(**common, tried_it="## Tried it\n1. opened /quiz: it loads")
        self.assertIn("1. opened /quiz: it loads", tried)
        self.assertNotIn("Tried-it rule", publication_review.prompt(**common))

    def test_the_team_builder_is_told_to_try_its_piece(self):
        piece = {"repo": "o/r", "title": "T", "description": "D", "acceptance": "A"}
        text = team_prompts.builder_prompt(request="r", piece=piece, merged=[], verify_command="make test",
                                           notes=[], previous_failure="", try_command="npm run dev")
        self.assertIn(try_it.NOTE_PATH, text)
        self.assertIn("starts its program with: npm run dev", text)

    def test_the_record_is_kept_as_a_note_and_shown_on_the_pull_request(self):
        with tempfile.TemporaryDirectory() as root:
            workspace, archive = Path(root) / "w", Path(root) / "a"
            proof = workspace / evidence.ROOT
            proof.mkdir(parents=True)
            (proof / try_it.NOTE).write_text("## Tried it\n1. ran `tally summary x.csv`: table printed\n")
            for n in range(evidence.WORKER_ATTACHMENTS):
                (proof / f"shot{n}.png").write_bytes(b"png")
            self.assertTrue(evidence.capture_worker(workspace, archive))
            self.assertIn("table printed", try_it.read(archive))
            names = [item["path"] for item in evidence.worker_files(archive)]
            self.assertNotIn(try_it.NOTE, names)
            self.assertEqual(len(names), evidence.WORKER_ATTACHMENTS)  # the note takes no attachment slot
            body = evidence.render_worker(archive)
            self.assertIn("Tried it (the worker's own run of the changed program):", body)
            self.assertIn("table printed", body)


if __name__ == "__main__":
    unittest.main()
