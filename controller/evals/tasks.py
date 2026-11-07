"""The prompt bench's fixed tasks (vap-ec0r.10).

Each task runs on a fresh copy of fixtures/ledger. The worker sees the title,
description and acceptance, as a bead would show them. It never sees the
hidden check (checks/<id>.py), which is copied in after the run and decides
whether the work really does what was asked, or the rubric, which the local
model scores the diff against.
"""

from __future__ import annotations

from dataclasses import dataclass, field

VERIFY_COMMAND = "python3 -m unittest discover -s tests"


@dataclass(frozen=True)
class Task:
    id: str
    kind: str
    title: str
    description: str
    acceptance: str
    rubric: tuple[str, ...] = field(default_factory=tuple)


TASKS = (
    Task(
        id="bug-commas",
        kind="bug fix",
        title="Amounts with thousands separators fail to parse",
        description=("Adding an entry with the amount \"1,234.50\" raises ValueError from "
                     "parse_amount in ledger.py. Amounts copied from bank statements carry "
                     "commas, so they must parse."),
        acceptance=("parse_amount accepts thousands separators (\"1,234.50\", \"$2,000\", "
                    "\"-1,000.25\"). Amounts that parsed before still parse to the same value. "
                    "A test covers the new case."),
        rubric=(
            "The fix is in parse_amount, not worked around in its callers.",
            "Amounts without commas behave exactly as before.",
            "A regression test for a comma amount was added to the tests.",
            "The change is small: no unrelated files or functions were rewritten.",
        ),
    ),
    Task(
        id="feature-categories",
        kind="small feature",
        title="Total spending by category",
        description=("Add Ledger.totals_by_category(), returning a dict that maps each "
                     "category to the sum of its entries' amounts, rounded to cents."),
        acceptance=("totals_by_category() returns {} for an empty ledger, includes every "
                    "category that has an entry, and rounds each total to 2 decimal places. "
                    "Tests cover it."),
        rubric=(
            "totals_by_category is a method of Ledger in ledger.py.",
            "Totals are rounded to cents, as balance() is.",
            "Tests for the new method were added, including the empty ledger.",
            "Existing behaviour (balance, add, parse_amount, reports) is unchanged.",
        ),
    ),
    Task(
        id="refactor-money",
        kind="refactor",
        title="One place formats money in reports",
        description=("summary_line and entry_lines in report.py each format an amount as "
                     "dollars by hand. Move that into one function, format_money(amount) in "
                     "report.py, and use it in both. The report text must not change."),
        acceptance=("report.format_money(amount) returns the same text the two functions "
                    "produced before (\"$1,234.50\", \"-$3.75\"), both functions use it, and "
                    "the existing tests pass unchanged."),
        rubric=(
            "format_money is defined once in report.py and both report functions call it.",
            "No dollar-formatting code is left duplicated in summary_line or entry_lines.",
            "The report output is unchanged; the existing tests were not edited to fit.",
            "Nothing outside report.py changed except, optionally, new tests.",
        ),
    ),
)


def by_id(ids=None):
    """The tasks named in *ids* (all of them for none), in bench order."""
    if not ids:
        return list(TASKS)
    known = {task.id: task for task in TASKS}
    unknown = [name for name in ids if name not in known]
    if unknown:
        raise ValueError(f"unknown task(s): {', '.join(unknown)}; known: {', '.join(known)}")
    return [known[name] for name in ids]
