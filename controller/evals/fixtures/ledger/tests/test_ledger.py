import unittest

from ledger import Ledger, parse_amount
from report import entry_lines, summary_line


class LedgerTests(unittest.TestCase):
    def test_amounts_parse(self):
        self.assertEqual(parse_amount("12.50"), 12.5)
        self.assertEqual(parse_amount("$4.00"), 4.0)
        self.assertEqual(parse_amount("-3"), -3.0)

    def test_balance_sums_entries(self):
        ledger = Ledger()
        ledger.add("rent", "-900")
        ledger.add("pay", "1500.25")
        self.assertEqual(ledger.balance(), 600.25)

    def test_report_lines(self):
        ledger = Ledger()
        ledger.add("pay", "1234.5")
        ledger.add("coffee", "-3.75")
        self.assertEqual(summary_line(ledger), "Balance: $1,230.75")
        self.assertEqual(entry_lines(ledger), ["pay: $1,234.50", "coffee: -$3.75"])


if __name__ == "__main__":
    unittest.main()
