import unittest

from ledger import Ledger, parse_amount


class HiddenCommaChecks(unittest.TestCase):
    def test_comma_amounts(self):
        self.assertEqual(parse_amount("1,234.50"), 1234.5)
        self.assertEqual(parse_amount("$2,000"), 2000.0)
        self.assertEqual(parse_amount("-1,000.25"), -1000.25)
        self.assertEqual(parse_amount(" 12,345,678.90 "), 12345678.9)

    def test_old_amounts(self):
        self.assertEqual(parse_amount("12.50"), 12.5)
        self.assertEqual(parse_amount("$4.00"), 4.0)
        self.assertEqual(parse_amount("-3"), -3.0)

    def test_ledger_takes_them(self):
        ledger = Ledger()
        ledger.add("pay", "2,500.00")
        ledger.add("rent", "-1,200")
        self.assertEqual(ledger.balance(), 1300.0)
