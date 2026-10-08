"""The deploy pins the live Messenger image, including after a prior deferred deploy."""

import subprocess
import tempfile
import unittest
from pathlib import Path

from fleet.pin_worker_image import PIN, pin_active_image


class PinWorkerImageTests(unittest.TestCase):
    def test_pins_live_process_digest_even_when_env_file_has_moved_on(self):
        old = "sha256:" + "a" * 64
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp) / "proc"
            (proc / "42").mkdir(parents=True)
            (proc / "42" / "environ").write_bytes(b"OTHER=x\0FLEET_AGENT_IMAGE=" + old.encode() + b"\0")
            (Path(tmp) / "worker-image.env").write_text("FLEET_AGENT_IMAGE=sha256:" + "b" * 64)
            calls = []

            def run(args, **kwargs):
                calls.append(args)
                return subprocess.CompletedProcess(args, 0, "42\n" if "show" in args else "")

            self.assertEqual(pin_active_image(proc_root=proc, run=run), old)
            self.assertEqual(calls[-1], ["docker", "tag", old, PIN])

    def test_inactive_messenger_needs_no_pin(self):
        calls = []

        def run(args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 3)

        self.assertIsNone(pin_active_image(run=run))
        self.assertEqual(len(calls), 1)

    def test_unknown_messenger_state_does_not_allow_the_build(self):
        def run(args, **kwargs):
            return subprocess.CompletedProcess(args, 1)

        with self.assertRaisesRegex(RuntimeError, "cannot determine"):
            pin_active_image(run=run)

    def test_missing_image_fails_before_replacing_latest(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp) / "proc"
            (proc / "42").mkdir(parents=True)
            (proc / "42" / "environ").write_bytes(b"FLEET_AGENT_IMAGE=sha256:missing\0")

            def run(args, **kwargs):
                if args[:2] == ["docker", "tag"]:
                    raise subprocess.CalledProcessError(1, args)
                return subprocess.CompletedProcess(args, 0, "42\n" if "show" in args else "")

            with self.assertRaises(subprocess.CalledProcessError):
                pin_active_image(proc_root=proc, run=run)


if __name__ == "__main__":
    unittest.main()
