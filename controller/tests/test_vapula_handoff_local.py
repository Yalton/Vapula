"""The local sender broker says why it did not start (vap-9uhd)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))

from vapula import handoff_local


class SenderBrokerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.runner = SimpleNamespace(path=self.root / "ledger.sqlite")

    def test_a_socket_path_too_long_for_af_unix_is_refused_before_anything_starts(self):
        directory = self.root / ("d" * 120) / "cs-0123.broker"
        with patch.object(handoff_local.subprocess, "Popen") as popen, \
                self.assertRaisesRegex(RuntimeError, r"AF_UNIX allows at most 107"):
            handoff_local._broker(self.runner, "sender-x", directory)
        popen.assert_not_called()
        self.assertFalse(directory.exists())

    def test_a_broker_that_exits_is_reported_with_its_status_and_output(self):
        fake = self.root / "python"
        fake.write_text("#!/bin/sh\necho 'OSError: something broke' >&2\nexit 3\n")
        fake.chmod(0o755)
        directory = self.root / "cs-0123.broker"
        with patch.object(handoff_local.sys, "executable", str(fake)), \
                self.assertRaises(RuntimeError) as raised:
            handoff_local._broker(self.runner, "sender-x", directory)
        message = str(raised.exception)
        self.assertIn("sender broker exited with status 3", message)
        self.assertIn("OSError: something broke", message)
        log = directory.with_name(directory.name + ".log")
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        # The broker directory is mounted into the sandbox; the log stays outside it.
        self.assertEqual(sorted(path.name for path in directory.iterdir()), ["token"])


if __name__ == "__main__":
    unittest.main()
