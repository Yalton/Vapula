import inspect
import unittest

import report
from ledger import Ledger


class HiddenMoneyChecks(unittest.TestCase):
    def test_format_money(self):
        self.assertEqual(report.format_money(1234.5), "$1,234.50")
        self.assertEqual(report.format_money(-3.75), "-$3.75")
        self.assertEqual(report.format_money(0), "$0.00")
        self.assertEqual(report.format_money(-1000000), "-$1,000,000.00")

    def test_reports_unchanged(self):
        ledger = Ledger()
        ledger.add("pay", "1234.5")
        ledger.add("coffee", "-3.75")
        self.assertEqual(report.summary_line(ledger), "Balance: $1,230.75")
        self.assertEqual(report.entry_lines(ledger), ["pay: $1,234.50", "coffee: -$3.75"])

    def test_no_duplicate_formatting(self):
        for function in (report.summary_line, report.entry_lines):
            source = inspect.getsource(function)
            self.assertIn("format_money", source)
            self.assertNotIn("divmod", source)
