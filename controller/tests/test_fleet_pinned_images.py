"""A deploy pulls back and tags every digest-pinned image its prune would delete."""

import importlib
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from fleet import isolation, maintenance, pinned_images

FLEET = Path(__file__).resolve().parents[1] / "fleet"


class PinnedImagesTests(unittest.TestCase):
    def docker(self, present=(), pull_rc=0):
        calls = []

        def run(args, **kwargs):
            calls.append(list(args))
            if args[1:3] == ["image", "inspect"]:
                return subprocess.CompletedProcess(args, 0 if args[3] in present else 1, "", "")
            if args[1] == "pull" and pull_rc:
                raise subprocess.CalledProcessError(pull_rc, args, "", "toomanyrequests")
            return subprocess.CompletedProcess(args, 0, "", "")
        return calls, run

    def test_every_digest_pinned_constant_is_kept(self):
        found = set()
        for path in FLEET.glob("*.py"):
            module = importlib.import_module("fleet" if path.stem == "__init__" else f"fleet.{path.stem}")
            found.update(value for value in vars(module).values()
                         if isinstance(value, str) and "@sha256:" in value)
        self.assertIn(maintenance.GO_IMAGE, found)
        self.assertEqual(found, set(pinned_images.PINNED))

    def test_tag_names_the_exact_image(self):
        image = "golang:1.26.8-bookworm@sha256:" + "ab" * 32
        self.assertEqual(pinned_images.tag_for(image), "fleet-pinned/golang:" + "ab" * 6)
        self.assertEqual(pinned_images.tag_for("ghcr.io/org/app@sha256:" + "c" * 64),
                         "fleet-pinned/app:" + "c" * 12)

    def test_a_pruned_image_is_pulled_then_tagged(self):
        calls, run = self.docker()
        with patch.object(pinned_images.subprocess, "run", side_effect=run):
            self.assertEqual(pinned_images.main(), 0)
        image = maintenance.GO_IMAGE
        self.assertEqual(calls, [["docker", "image", "inspect", image],
                                 ["docker", "pull", "--quiet", image],
                                 ["docker", "tag", image, pinned_images.tag_for(image)]])

    def test_a_present_image_is_only_tagged(self):
        calls, run = self.docker(present=pinned_images.PINNED)
        with patch.object(pinned_images.subprocess, "run", side_effect=run):
            self.assertEqual(pinned_images.main(), 0)
        self.assertNotIn("pull", [call[1] for call in calls])
        self.assertEqual(calls[-1][1], "tag")

    def test_a_failed_pull_fails_loudly_without_tagging(self):
        calls, run = self.docker(pull_rc=1)
        with patch.object(pinned_images.subprocess, "run", side_effect=run), \
                patch("sys.stderr") as stderr:
            self.assertEqual(pinned_images.main(), 1)
        written = "".join(call.args[0] for call in stderr.write.call_args_list)
        self.assertIn("cannot keep a pinned image: could not pull golang:", written)
        self.assertNotIn("tag", [call[1] for call in calls])
        with patch.object(pinned_images.subprocess, "run", side_effect=run), \
                self.assertRaises(isolation.InfrastructureError):
            pinned_images.keep()


if __name__ == "__main__":
    unittest.main()
