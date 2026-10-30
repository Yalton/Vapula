"""Evidence exported from the verifier is bounded and inert in PR text."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from fleet import evidence


class EvidenceTests(unittest.TestCase):
    def test_empty_worker_note_does_not_require_a_pr_attachment(self):
        with tempfile.TemporaryDirectory() as tmp:
            worker = Path(tmp) / "worker"
            proof = worker / evidence.ROOT
            proof.mkdir(parents=True)
            (proof / "evidence.md").write_text("  \n")
            archive = Path(tmp) / "controller-proof"
            self.assertFalse(evidence.capture_worker(worker, archive))
            self.assertEqual(evidence.render_worker(archive), "")

    def test_worker_proof_is_bounded_and_archived_outside_git(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worker = root / "worker"
            proof = worker / evidence.ROOT
            proof.mkdir(parents=True)
            (proof / "evidence.md").write_text("Ran pytest; 12 passed. <script> #7 @owner\n")
            (proof / "screen.png").write_bytes(b"\x89PNGproof")
            for index in range(8):
                (proof / f"log-{index}.txt").write_text("ok")
            outside = root / "private.txt"
            outside.write_text("secret")
            (proof / "private.txt").symlink_to(outside)
            archive = root / "controller-proof"
            self.assertTrue(evidence.capture_worker(worker, archive))
            self.assertFalse((archive / "private.txt").exists())
            shown = evidence.render_worker(archive, {"screen.png": "https://g/assets/one"})
            self.assertIn("12 passed", shown)
            self.assertIn("[screen.png](https://g/assets/one)", shown)
            self.assertNotIn("<script>", shown)
            self.assertNotIn("#7 @owner", shown)
            self.assertTrue(all((archive / item["path"]).is_file()
                                for item in evidence.worker_files(archive)))
            self.assertLessEqual(len(evidence.worker_files(archive)), evidence.WORKER_ATTACHMENTS)

    def test_collect_keeps_regular_files_and_skips_links_special_and_oversized(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "snapshot" / evidence.ROOT
            source.mkdir(parents=True)
            (source / "screen.png").write_bytes(b"\x89PNGproof")
            (source / "nested").mkdir()
            (source / "nested" / "details.txt").write_text("proof")
            (source / "escape").symlink_to(root, target_is_directory=True)
            (source / "link.txt").symlink_to(root / "private.txt")
            (root / "private.txt").write_text("secret")
            os.mkfifo(source / "pipe")
            (source / "large.bin").write_bytes(b"x" * (evidence.MAX_FILE_BYTES + 1))
            (source / "manifest.json").mkdir()
            (source / "manifest.json" / "spoof.txt").write_text("spoof")
            trusted = root / "trusted"
            trusted.mkdir()
            destination = evidence.new_run(trusted)
            files, omitted = evidence.collect(root / "snapshot", destination)
            self.assertEqual({entry["path"] for entry in files}, {"screen.png", "nested/details.txt"})
            self.assertGreaterEqual(omitted, 5)
            self.assertEqual((destination / "screen.png").read_bytes(), b"\x89PNGproof")
            self.assertFalse((destination / "private.txt").exists())
            self.assertFalse((destination / "manifest.json").exists())
            evidence.finish(destination, passed=True, output="old\n" * 2000 + "<tag> #7 @owner",
                            files=files, omitted=omitted)
            summary = evidence.render(trusted)
            self.assertIn("**Evidence**", summary)
            self.assertIn("screen.png", summary)
            self.assertIn("&lt;tag>", summary)
            self.assertNotIn("#7 @owner", summary)
            self.assertLessEqual(len(summary), evidence.MAX_RENDER_CHARS)
            manifest = json.loads((destination / "manifest.json").read_text())
            self.assertEqual(manifest["files"], files)
            self.assertLessEqual(len(manifest["output"]), evidence.MAX_OUTPUT_CHARS)
            self.assertTrue(manifest["output"].endswith("<tag> #7 @owner"))

    def test_no_seeded_or_symlinked_manifest_can_be_rendered(self):
        with tempfile.TemporaryDirectory() as tmp:
            trusted = Path(tmp) / "trusted"
            root = trusted / evidence.ROOT
            root.mkdir(parents=True)
            outside = Path(tmp) / "outside"
            outside.mkdir()
            (outside / "manifest.json").write_text('{"passed":true,"files":[],"output":"secret"}')
            (root / "run").symlink_to(outside, target_is_directory=True)
            self.assertEqual(evidence.render(trusted), "")
            other = Path(tmp) / "other"
            other.mkdir()
            (other / evidence.ROOT).symlink_to(outside, target_is_directory=True)
            with self.assertRaises(ValueError):
                evidence.new_run(other)

    def test_pr_summary_uses_latest_run_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            trusted = Path(tmp)
            old = evidence.new_run(trusted)
            evidence.finish(old, passed=True, output="stale run", files=[], omitted=0)
            os.utime(old / "manifest.json", (1, 1))
            current = evidence.new_run(trusted)
            evidence.finish(current, passed=True, output="current run", files=[], omitted=0)
            summary = evidence.render(trusted)
            self.assertIn("current run", summary)
            self.assertNotIn("stale run", summary)

    def test_unicode_output_keeps_manifest_renderable(self):
        with tempfile.TemporaryDirectory() as tmp:
            trusted = Path(tmp)
            run = evidence.new_run(trusted)
            evidence.finish(run, passed=True, output="😀" * 4000, files=[], omitted=0)
            self.assertIn("😀", evidence.render(trusted))
            self.assertLess((run / "manifest.json").stat().st_size, 32_000)
