"""A stopped worker's log is kept on the host: bounded, redacted and pruned (vap-c7nk)."""

from __future__ import annotations

import io
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fleet import worker_transcript

NAME = "fleet-worker-0123456789abcdef"


class FakeDocker:
    """Stands in for `docker logs`: a pipe of *output* and an exit code."""

    def __init__(self, output=b"", returncode=0):
        self.stdout, self.returncode, self.killed, self.argv = io.BytesIO(output), returncode, False, None

    def __call__(self, argv, **_kwargs):
        self.argv = argv
        return self

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.killed = True


def save(root, output=b"", returncode=0, **kwargs):
    docker = FakeDocker(output, returncode)
    with patch.object(worker_transcript.subprocess, "Popen", docker):
        return worker_transcript.save(Path(root), NAME, **kwargs), docker


class SaveTests(unittest.TestCase):
    def test_the_log_is_saved_under_the_container_and_its_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, docker = save(tmp, b"2026-11-13T10:00:00Z {\"type\":\"result\"}\nlast words\n",
                                work="agents/tally vap-jocs", details={"repo": "agents/tally", "status": "ERROR"})
            self.assertEqual(path, Path(tmp) / f"{NAME}--agents-tally-vap-jocs.log")
            self.assertEqual(docker.argv[1:], ["logs", "--timestamps", NAME])
            text = path.read_text()
            self.assertIn(f"# container: {NAME}\n", text)
            self.assertIn("# repo: agents/tally\n", text)
            self.assertIn("# status: ERROR\n", text)
            self.assertTrue(text.endswith("last words\n"))
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(Path(tmp).stat().st_mode) & 0o077, 0)
            self.assertEqual([p.name for p in Path(tmp).iterdir()], [path.name])  # no temporary file left

    def test_a_worker_with_no_known_work_is_named_by_its_container(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _ = save(Path(tmp) / "new" / "dir", b"hello\n")
            self.assertEqual(path.name, f"{NAME}.log")
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)

    def test_a_hostile_work_name_cannot_leave_the_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _ = save(tmp, b"x\n", work="../../etc/passwd " + "y" * 400)
            self.assertEqual(path.parent, Path(tmp))
            self.assertLess(len(path.name), 200)
            self.assertNotIn("..", path.name)

    def test_only_the_end_of_a_long_log_is_kept(self):
        lines = b"".join(b"line %06d\n" % n for n in range(5000))
        with tempfile.TemporaryDirectory() as tmp, patch.object(worker_transcript, "MAX_BYTES", 1000):
            path, _ = save(tmp, lines)
            text = path.read_text()
        body = text[text.index("\n\n") + 2:]
        self.assertLessEqual(len(body), 1000)
        self.assertTrue(body.endswith("line 004999\n"))
        self.assertTrue(body.startswith("line "))  # the cut line is dropped, not kept in half
        self.assertIn(f"# log_bytes_dropped: {len(lines) - len(body)}\n", text)

    def test_credentials_are_removed(self):
        log = (b"token the-broker-grant and gitea-token-0123456789\n"
               b"git clone https://oauth2:abcdef123456@gitea.local/o/r.git\n"
               b"Authorization: Bearer eyJhbGciOiJIUzI1NiJ9\n"
               b"sk-ant-api03-ABCDEFGHIJKLMNOPQRSTUV ya29.ABCDEFGHIJKLMNOPQRSTUVWXYZ\nkept text\n")
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(worker_transcript, "SECRETS", {"gitea-token-0123456789"}):
            path, _ = save(tmp, log, secrets=("the-broker-grant", "", None), events="said the-broker-grant\n")
            text = path.read_text()
        for secret in ("the-broker-grant", "gitea-token-0123456789", "abcdef123456", "eyJhbGci",
                       "sk-ant-api03", "ya29.ABC"):
            self.assertNotIn(secret, text)
        self.assertIn("kept text", text)

    def test_conversation_events_are_kept_beside_the_log(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(worker_transcript, "MAX_BYTES", 40):
            path, _ = save(tmp, b"server up\n", events="old event\n" * 20 + '{"type":"token","content":"done"}\n')
            text = path.read_text()
        self.assertIn("server up\n", text)
        self.assertTrue(text.endswith('{"type":"token","content":"done"}\n'))
        self.assertLess(text.count("old event"), 5)

    def test_a_container_that_is_already_gone_saves_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _ = save(Path(tmp) / "t", b"Error response from daemon: No such container: x\n", returncode=1)
            self.assertIsNone(path)
            self.assertFalse((Path(tmp) / "t").exists())

    def test_a_docker_failure_is_an_error_and_leaves_no_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(RuntimeError, "Cannot connect"):
                save(tmp, b"Cannot connect to the Docker daemon at unix:///var/run/docker.sock\n", returncode=1)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_a_hung_docker_is_killed(self):
        docker = FakeDocker(b"partial\n", returncode=-9)

        class Now:  # a timer that fires at once
            def __init__(self, _seconds, function):
                self.function = function

            def start(self):
                self.function()

            def cancel(self):
                pass

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(worker_transcript.subprocess, "Popen", docker), \
                patch.object(worker_transcript.threading, "Timer", Now):
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                worker_transcript.save(Path(tmp), NAME)
        self.assertTrue(docker.killed)


class PruneTests(unittest.TestCase):
    def test_old_transcripts_and_those_over_the_count_are_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, now = Path(tmp), time.time()
            ages = {"old.log": worker_transcript.KEEP_DAYS * 86400 + 60, "a.log": 300, "b.log": 200, "c.log": 100}
            for name, age in ages.items():
                (root / name).write_text("x")
                os.utime(root / name, (now - age, now - age))
            (root / "notes.txt").write_text("not ours")
            with patch.object(worker_transcript, "KEEP_FILES", 2):
                worker_transcript.prune(root, now=now)
            self.assertEqual(sorted(p.name for p in root.iterdir()), ["b.log", "c.log", "notes.txt"])

    def test_saving_prunes(self):
        with tempfile.TemporaryDirectory() as tmp:
            stale = Path(tmp) / "fleet-worker-old.log"
            stale.write_text("x")
            os.utime(stale, (1, 1))
            path, _ = save(tmp, b"new\n")
            self.assertEqual(list(Path(tmp).iterdir()), [path])

    def test_a_missing_directory_is_not_an_error(self):
        worker_transcript.prune(Path("/nonexistent/fleet-transcripts"))


if __name__ == "__main__":
    unittest.main()
