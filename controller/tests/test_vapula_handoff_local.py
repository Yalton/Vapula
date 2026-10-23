"""Handoff brokers say why they did not start (vap-9uhd, vap-f11b)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))

from vapula import handoff_local, handoff_service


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


class RecipientBrokerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.handoff = object.__new__(handoff_service.LocalHandoff)
        self.handoff.runner = SimpleNamespace(path=self.root / "ledger.sqlite")
        self.handoff._brokers = []
        self.addCleanup(self.handoff.close)

    def ensure(self, directory):
        directory.mkdir(parents=True)
        token_file = directory / "token"
        token_file.write_text("t" * 64)
        self.handoff._ensure_broker("gate-x", directory / "handoff.sock", token_file)

    def test_a_socket_path_too_long_for_af_unix_is_refused_before_anything_starts(self):
        directory = self.root / ("d" * 120) / "broker"
        with patch.object(handoff_service.subprocess, "Popen") as popen, \
                self.assertRaisesRegex(handoff_service.HandoffFailure, r"AF_UNIX allows at most 107"):
            self.ensure(directory)
        popen.assert_not_called()

    def test_a_broker_that_exits_is_reported_with_its_status_and_output(self):
        fake = self.root / "python"
        fake.write_text("#!/bin/sh\necho 'OSError: something broke' >&2\nexit 3\n")
        fake.chmod(0o755)
        directory = self.root / "dlg-0123" / "broker"
        with patch.object(handoff_service.sys, "executable", str(fake)), \
                self.assertRaises(handoff_service.HandoffFailure) as raised:
            self.ensure(directory)
        message = str(raised.exception)
        self.assertIn("recipient broker exited with status 3", message)
        self.assertIn("OSError: something broke", message)
        log = directory.with_name(directory.name + ".log")
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        # The broker directory is mounted into the sandbox; the log stays outside it.
        self.assertEqual(sorted(path.name for path in directory.iterdir()), ["token"])


if __name__ == "__main__":
    unittest.main()
