"""A small household ledger: entries with an amount and a category."""

from __future__ import annotations

from dataclasses import dataclass


def parse_amount(text: str) -> float:
    """The amount in *text*, such as "12.50", "-3" or "$4.00"."""
    cleaned = text.strip().replace("$", "")
    return float(cleaned)


@dataclass
class Entry:
    description: str
    amount: float
    category: str = "general"


class Ledger:
    def __init__(self) -> None:
        self.entries: list[Entry] = []

    def add(self, description: str, amount: str, category: str = "general") -> Entry:
        entry = Entry(description, parse_amount(amount), category)
        self.entries.append(entry)
        return entry

    def balance(self) -> float:
        return round(sum(entry.amount for entry in self.entries), 2)
