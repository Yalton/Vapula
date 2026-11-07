"""Plain-text reports for a ledger."""

from __future__ import annotations

from ledger import Ledger


def summary_line(ledger: Ledger) -> str:
    total = ledger.balance()
    sign = "-" if total < 0 else ""
    whole, cents = divmod(round(abs(total) * 100), 100)
    return f"Balance: {sign}${whole:,}.{cents:02d}"


def entry_lines(ledger: Ledger) -> list[str]:
    lines = []
    for entry in ledger.entries:
        sign = "-" if entry.amount < 0 else ""
        whole, cents = divmod(round(abs(entry.amount) * 100), 100)
        lines.append(f"{entry.description}: {sign}${whole:,}.{cents:02d}")
    return lines
