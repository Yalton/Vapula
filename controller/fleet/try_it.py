"""Use what you build before shipping it (vap-i59i).

A worker that changes anything a user can reach (a page, route, screen, command or game
scene) starts the program and exercises the changed path the way a user would, then
records what it did in `.fleet-evidence/tried-it.md`. The controller shows that record
on the pull request under "Tried it", and the fresh-context reviewer reads it: a
user-reachable change with no record, or with a record of the flow failing, gets
`changes`.

How a repository's program starts: the optional `.fleet.json` key `try_command`
(for example "python -m tally summary examples/sample.csv" or "npm run dev"). Without
it the worker works out how to start the program from README.md or AGENTS.md.
"""

from __future__ import annotations

from pathlib import Path

ROOT = ".fleet-evidence"
NOTE = "tried-it.md"
NOTE_PATH = f"{ROOT}/{NOTE}"
NOTE_CHARS = 4_000
# The record's first line when the change has nothing a user can reach.
NOT_REACHABLE = "Not user-reachable:"
CONFIG_KEY = "try_command"

INSTRUCTION = """
Try what you built before you finish. Tests with a fake model or fake service are not enough:
if this change touches anything a user can reach (a web page or route, an API endpoint, a
screen, a command-line command, a game scene), start the program and use the changed path
the way a user would.
- Web app or site: start it and drive it with the Playwright MCP tools; navigate and click
  through the changed flow and check what the page shows.
- Game or desktop GUI: run it with the eyesol8 MCP tools or `godot --headless`, and take
  screenshots of the changed scene.
- Command-line program: run the changed commands on realistic input, including one bad input.
{start}Then write `{note}` with a first line `## Tried it`, followed by the exact steps you
took, what happened at each step, and the paths of any screenshots or transcripts you saved
beside it in `{root}/`. If the program needs something you cannot reach, or will not start,
say exactly why in that file instead of skipping it. If the change has nothing a user can
reach (internal refactor, tests only, build config), write one line instead:
`{not_reachable} <why>`. A reviewer reads this record and sends back a user-reachable change
that has none, or whose record shows the flow failing.
"""


def instruction(start_command: str = "", root: str = "") -> str:
    """The try-it step for a worker prompt; *root* prefixes the record path when the
    worker's checkout is not its working directory."""
    start = (f"This repository starts its program with: {start_command}\n" if start_command.strip()
             else "Find how to start the program in README.md or AGENTS.md, or from the code.\n")
    prefix = f"{root.rstrip('/')}/" if root else ""
    return INSTRUCTION.format(start=start, note=prefix + NOTE_PATH, root=prefix + ROOT,
                              not_reachable=NOT_REACHABLE)


def start_command(settings) -> str:
    value = (settings or {}).get(CONFIG_KEY)
    return value.strip() if isinstance(value, str) else ""


def read(directory) -> str:
    """The record from a worker evidence archive (or a `.fleet-evidence` directory), bounded."""
    note = Path(directory) / NOTE
    try:
        if note.is_symlink() or not note.is_file():
            return ""
        return note.read_text(errors="replace")[:NOTE_CHARS].strip()
    except OSError:
        return ""


REVIEW_RULE = (
    "Tried-it rule: the builder had to start the program and exercise any change a user can reach "
    "(a page, route, endpoint, screen, command or game scene), and record it. Return `changes` when "
    "the diff changes something a user can reach and the record below is missing, says only "
    f"`{NOT_REACHABLE}` for a change that is reachable, or shows the flow failing or erroring. "
    "Also return `changes` for a test whose fake model, fake service or stub simply echoes its input "
    "back (for example a fake model that returns the outcome it was given), so the test cannot fail "
    "when the logic is wrong; name the test and what the fake should return instead.")


def pr_section(record: str) -> str:
    """The record as an inert, bounded PR body section; "" when there is none."""
    text = record.strip()[:NOTE_CHARS]
    if not text:
        return ""
    inert = "".join(char for char in text if char.isprintable() or char in "\n\t").replace(
        "#", "#\u200b").replace("@", "@\u200b").replace("<", "&lt;")
    return "**Tried it** (the builder's own run of the changed program)\n\n" + "\n".join(
        "    " + line for line in inert.splitlines())


def review_section(record: str) -> str:
    """The reviewer's view of the builder's record, with the rule it is judged by."""
    body = record.strip() or "(none: the builder left no Tried it record)"
    return f"{REVIEW_RULE}\n\nBuilder's Tried it record:\n{body[:NOTE_CHARS]}"
