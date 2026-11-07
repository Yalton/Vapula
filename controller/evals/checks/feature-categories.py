import unittest

from ledger import Ledger


class HiddenCategoryChecks(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(Ledger().totals_by_category(), {})

    def test_totals(self):
        ledger = Ledger()
        ledger.add("coffee", "-3.10", "food")
        ledger.add("lunch", "-12.20", "food")
        ledger.add("pay", "1500", "income")
        ledger.add("misc", "-1")
        self.assertEqual(ledger.totals_by_category(),
                         {"food": -15.3, "income": 1500.0, "general": -1.0})

    def test_balance_unchanged(self):
        ledger = Ledger()
        ledger.add("a", "1.10", "x")
        ledger.add("b", "2.20", "y")
        self.assertEqual(ledger.balance(), 3.3)
