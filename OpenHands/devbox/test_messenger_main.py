"""The test-only write-check bypass must be off unless explicitly enabled."""

from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(__file__))
from messenger import __main__ as entry


class SkipWriteCheckTests(unittest.TestCase):
    def test_defaults_off(self):
        client = MagicMock()
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FLEET_MESSENGER_SKIP_WRITE_CHECK", None)
            self.assertEqual(entry.can_write_override(client), client.can_write)

    def test_only_exact_one_enables(self):
        client = MagicMock()
        with patch.dict(os.environ, {"FLEET_MESSENGER_SKIP_WRITE_CHECK": "true"}):
            self.assertEqual(entry.can_write_override(client), client.can_write)
        with patch.dict(os.environ, {"FLEET_MESSENGER_SKIP_WRITE_CHECK": "1"}):
            self.assertTrue(entry.can_write_override(client)("any/repo"))


if __name__ == "__main__":
    unittest.main()
