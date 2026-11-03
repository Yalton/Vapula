"""The worker's no-change outcome for a bug report (vap-ec0r.11): untrusted input."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fleet import bug_outcome  # noqa: E402

PROOF = "Ran `python -m app --sum 2 2` on main: printed 4, as the report expects.\n"


def outcome(**fields):
    return {"outcome": "already_fixed", "reason": "Fixed by the parser rewrite; 2+2 now prints 4.",
            "evidence": [".fleet-evidence/evidence.md"], **fields}


class IsBugTests(unittest.TestCase):
    def test_bug_labels_and_issue_type(self):
        self.assertTrue(bug_outcome.is_bug(["bug"]))
        self.assertTrue(bug_outcome.is_bug([{"name": "Bug"}]))
        self.assertTrue(bug_outcome.is_bug(["kind/bug"]))
        self.assertTrue(bug_outcome.is_bug(["type:bug"]))
        self.assertTrue(bug_outcome.is_bug([], "bug"))
        self.assertFalse(bug_outcome.is_bug(["debug", "bugfix-later", {"name": "feature"}], "task"))
        self.assertFalse(bug_outcome.is_bug(None))


class ReadTests(unittest.TestCase):
    def test_absent_is_none_and_a_regular_file_is_read(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertIsNone(bug_outcome.read(root))
            Path(root, bug_outcome.OUTCOME_FILE).write_text("{}")
            self.assertEqual(bug_outcome.read(root), b"{}")

    def test_a_link_is_refused_and_its_target_never_read(self):
        with tempfile.TemporaryDirectory() as root:
            secret = Path(root, "secret.json")
            secret.write_text(json.dumps(outcome()))
            os.symlink(secret, Path(root, bug_outcome.OUTCOME_FILE))
            with self.assertRaisesRegex(ValueError, "regular file"):
                bug_outcome.read(root)

    def test_a_fifo_or_directory_is_refused_without_blocking(self):
        with tempfile.TemporaryDirectory() as root:
            os.mkfifo(Path(root, bug_outcome.OUTCOME_FILE))
            with self.assertRaises(ValueError):
                bug_outcome.read(root)
        with tempfile.TemporaryDirectory() as root:
            Path(root, bug_outcome.OUTCOME_FILE).mkdir()
            with self.assertRaises(ValueError):
                bug_outcome.read(root)

    def test_an_oversized_file_is_refused(self):
        with tempfile.TemporaryDirectory() as root:
            Path(root, bug_outcome.OUTCOME_FILE).write_bytes(b" " * (bug_outcome.MAX_BYTES + 1))
            with self.assertRaisesRegex(ValueError, "too large"):
                bug_outcome.read(root)


class ParseTests(unittest.TestCase):
    def parse(self, value):
        return bug_outcome.parse(json.dumps(value).encode())

    def test_a_valid_outcome(self):
        parsed = self.parse(outcome(outcome="not_reproducible", reason="  Could   not\nreproduce it on main.  "))
        self.assertEqual(parsed, {"outcome": "not_reproducible", "reason": "Could not reproduce it on main.",
                                  "evidence": ["evidence.md"]})

    def test_strict_schema(self):
        bad = [
            [], "text", outcome(outcome="fixed"), outcome(outcome=None), outcome(reason=""),
            outcome(reason="short"), outcome(reason="x" * (bug_outcome.REASON_CHARS + 1)),
            outcome(reason=5), outcome(evidence=[]), outcome(evidence=".fleet-evidence/evidence.md"),
            outcome(evidence=["evidence.md"]), outcome(evidence=[".fleet-evidence/../app.py"]),
            outcome(evidence=[".fleet-evidence/"]), outcome(evidence=["/etc/passwd"]),
            outcome(evidence=[".fleet-evidence/a/./b.md"]), outcome(evidence=[".fleet-evidence/$(id).md"]),
            outcome(evidence=[7]), outcome(evidence=[f".fleet-evidence/{n}.md" for n in range(6)]),
            outcome(extra="key"), {"outcome": "already_fixed", "reason": "Fixed by the parser rewrite."},
        ]
        for value in bad:
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.parse(value)

    def test_not_json_or_not_utf8(self):
        for raw in (b"{", b"\xff\xfe", b""):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                bug_outcome.parse(raw)


class ProvenTests(unittest.TestCase):
    def worker(self, root, files):
        proof = Path(root, ".fleet-evidence")
        proof.mkdir()
        for name, text in files.items():
            Path(proof, name).parent.mkdir(parents=True, exist_ok=True)
            Path(proof, name).write_text(text)
        return Path(root)

    def test_evidence_must_exist_and_show_the_reproduction(self):
        with tempfile.TemporaryDirectory() as root:
            work = self.worker(root, {"evidence.md": PROOF, "run.log": "4\n"})
            parsed = bug_outcome.parse(json.dumps(outcome(
                evidence=[".fleet-evidence/evidence.md", ".fleet-evidence/run.log"])).encode())
            record = bug_outcome.proven(parsed, work)
        self.assertEqual(record["outcome"], "already_fixed")
        self.assertEqual(record["evidence"], PROOF.strip())
        self.assertEqual(record["files"], ["evidence.md", "run.log"])

    def test_missing_listed_file_is_refused(self):
        with tempfile.TemporaryDirectory() as root:
            work = self.worker(root, {"evidence.md": PROOF})
            parsed = bug_outcome.parse(json.dumps(outcome(
                evidence=[".fleet-evidence/evidence.md", ".fleet-evidence/run.log"])).encode())
            with self.assertRaisesRegex(ValueError, "run.log"):
                bug_outcome.proven(parsed, work)

    def test_no_or_thin_reproduction_text_is_refused(self):
        with tempfile.TemporaryDirectory() as root:
            work = self.worker(root, {"run.log": "4\n"})
            parsed = bug_outcome.parse(json.dumps(outcome(evidence=[".fleet-evidence/run.log"])).encode())
            with self.assertRaisesRegex(ValueError, "evidence.md"):
                bug_outcome.proven(parsed, work)
        with tempfile.TemporaryDirectory() as root:
            work = self.worker(root, {"evidence.md": "ok\n"})
            with self.assertRaisesRegex(ValueError, "evidence.md"):
                bug_outcome.proven(bug_outcome.parse(json.dumps(outcome()).encode()), work)

    def test_a_linked_evidence_directory_is_not_followed(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as elsewhere:
            Path(elsewhere, "evidence.md").write_text(PROOF)
            os.symlink(elsewhere, Path(root, ".fleet-evidence"))
            with self.assertRaises(ValueError):
                bug_outcome.proven(bug_outcome.parse(json.dumps(outcome()).encode()), Path(root))

    def test_a_linked_evidence_file_is_not_followed(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as elsewhere:
            Path(elsewhere, "evidence.md").write_text(PROOF)
            Path(root, ".fleet-evidence").mkdir()
            os.symlink(Path(elsewhere, "evidence.md"), Path(root, ".fleet-evidence", "evidence.md"))
            with self.assertRaises(ValueError):
                bug_outcome.proven(bug_outcome.parse(json.dumps(outcome()).encode()), Path(root))


class TextTests(unittest.TestCase):
    RECORD = {"outcome": "not_reproducible", "reason": "No crash on main; see #3 @owner <b>.",
              "evidence": "$ app --sum 2 2\n4", "files": ["evidence.md", "run.log"]}

    def test_comment_is_inert_and_complete(self):
        text = bug_outcome.comment(self.RECORD)
        self.assertIn("not reproducible", text)
        self.assertIn(bug_outcome.LABEL, text)
        self.assertNotIn("#3", text)
        self.assertNotIn("@owner", text)
        self.assertNotIn("<b>", text)
        self.assertIn("    $ app --sum 2 2", text)
        self.assertIn("run.log", text)
        self.assertIn("reopen", text.lower())

    def test_links_and_images_in_the_reason_are_not_rendered(self):
        record = {**self.RECORD, "reason": "Fixed, see [here](http://evil.example/x) ![p](http://evil.example/p.png)",
                  "evidence": "saw [a](http://evil.example) and x < y"}
        text = bug_outcome.comment(record)
        reason = next(line for line in text.splitlines() if line.startswith("Agent's reason:"))
        self.assertNotRegex(reason, r"(?<!\\)\]\(")  # every ](...) has its bracket escaped
        self.assertNotIn("![", reason)
        self.assertIn("\\[here\\]", reason)
        self.assertIn("    saw", text)
        self.assertIn("x < y", text)  # an indented code block shows text verbatim
        self.assertNotIn("&lt;", text.split("Worker's reproduction attempt:")[1])

    def test_a_long_comment_keeps_its_reopen_line(self):
        text = bug_outcome.comment({**self.RECORD, "evidence": "line of output\n" * 5000})
        self.assertLessEqual(len(text), bug_outcome.evidence.MAX_RENDER_CHARS)
        self.assertIn("reopen this issue", text)

    def test_note_and_close_reason(self):
        self.assertIn("$ app --sum 2 2", bug_outcome.note(self.RECORD))
        self.assertIn("reopen", bug_outcome.note(self.RECORD).lower())
        self.assertTrue(bug_outcome.close_reason(self.RECORD).startswith("Not reproducible: No crash"))
        self.assertLessEqual(len(bug_outcome.close_reason(self.RECORD)), 600)

    def test_metadata_round_trip(self):
        fields = bug_outcome.to_metadata(self.RECORD, "conv-7")
        self.assertEqual(bug_outcome.from_metadata(fields, "conv-7"), self.RECORD)
        self.assertIsNone(bug_outcome.from_metadata(fields, "conv-8"))
        self.assertIsNone(bug_outcome.from_metadata({}, "conv-7"))
        self.assertTrue(set(fields) <= set(bug_outcome.CLEARED))

    def test_prompt_step(self):
        step = bug_outcome.prompt_step("/workspace", "make e2e {x}")
        self.assertIn("/workspace/" + bug_outcome.OUTCOME_FILE, step)
        self.assertIn("make e2e {x}", step)
        self.assertIn("already_fixed", step)
        self.assertIn("not_reproducible", step)
        self.assertIn(".fleet-evidence/evidence.md", step)
        self.assertIn(bug_outcome.OVERRIDE, step)
        self.assertIn("step 3", bug_outcome.OVERRIDE)
        self.assertNotIn("end to end", bug_outcome.prompt_step("/workspace", None))


if __name__ == "__main__":
    unittest.main()
