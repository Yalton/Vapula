"""Walk an epic's user journeys before it closes (vap-c6o8).

Per-bead trials (fleet/try_it.py) see one change at a time; the Allstotle bugs showed up
when someone walked a whole journey. So when every child of a fleet epic has closed, the
scanner first runs one fresh session on the repository's integration branch. It reads the
epic for its user journeys, starts the program, walks each journey end to end, and writes
`.fleet-journeys.json`. A clean walk lets the epic close. Each problem found becomes a bug
bead under the epic, worked like any other; the next walk runs when they have all closed.
After WALK_ROUNDS walks that still find bugs, or WALK_RETRIES walks that leave no readable
result, the epic is handed to the owner with the findings.

This module is the pure part: the prompt, the result format and the decision. The scanner
(close_finished_epics in agent-fleet-scan.py) owns launching, the epic's metadata and beads.
"""

from __future__ import annotations

import json
import os
from pathlib import Path


RESULT_FILE = ".fleet-journeys.json"
RESULT_BYTES = 64_000
WALK_ROUNDS = 3  # walks that found bugs before the epic goes to the owner
WALK_RETRIES = 2  # walks without a readable result before the epic goes to the owner
MAX_BUGS = 10  # bug beads filed per walk
TITLE_CHARS = 120
BODY_CHARS = 4_000
NOTE_CHARS = 3_000
LATER_EPICS = 5  # epics waiting for the walked one that the prompt names
LATER_CHARS = 300  # of each one's description

# Epic metadata written by the scanner. STATE is "" (walk due), "running", or "owner".
STATE = "fleet_walk_state"
ROUND = "fleet_walk_round"  # walks that found bugs so far
RETRIES = "fleet_walk_retries"
WORKSPACE = "fleet_walk_workspace"
SUMMARY = "fleet_walk_summary"  # the last walk's one-line outcome, for the Projects page
WORKER_FIELDS = ("container", "endpoint", "key", "conversation", "runtime")
RUNNING, OWNER = "running", "owner"

CLEAN, BUGS, INVALID = "clean", "bugs", "invalid"

PROMPT = """You are walking the user journeys of a finished epic in the repository {repo}, checked out
at /workspace on its integration branch, where every piece of the epic has merged. Do not change
any project file, commit, push or open a pull request; you are testing, not fixing.

Epic {epic_id}: {title}
{description}
Its pieces (all merged):
{children}
{previous}{later}
1. From the epic and its pieces, list the user journeys it promises: the end-to-end things a user
   now does (for example "draft a course, read a lesson, take its quiz, review the cards"). Use
   the epic's own words where it states them. A journey crosses pieces; it is not one feature.
2. Start the program the way a user would and walk each journey end to end on realistic input,
   including one wrong input per journey. Use the real services the program is configured for
   where they are reachable, not test fakes.
   - Web app or site: drive it with the Playwright MCP tools; navigate and click through.
   - Game or desktop GUI: use the eyesol8 MCP tools or `godot --headless`, with screenshots.
   - Command-line program: run the commands.
{start}3. Write `{result}` at the repository root as JSON, then finish:
   {{"journeys": [{{"name": "short name", "steps": ["what you did", "..."],
                   "result": "pass" or "fail", "observed": "what happened"}}],
    "bugs": [{{"title": "short bug title", "body": "steps to reproduce, expected, observed"}}]}}
   Every failed journey needs at least one bug. A bug is a real defect a user would hit, not a
   style wish. If the epic promises nothing a user can do (a library or internal change), write
   {{"journeys": [], "bugs": [], "no_journeys": "why"}}. If the program will not start, that is a
   bug: say what you ran and what it printed.
"""


def later_epics(later, limit=LATER_EPICS):
    """One line per open epic that waits for this one: its id, title and start of its text."""
    return "".join(f"- {epic.get('id')}: {epic.get('title', '')}"
                   + (f": {text}\n" if (text := _text(epic.get("description") or "", LATER_CHARS)) else "\n")
                   for epic in list(later)[:limit])


def prompt(*, repo, epic, children, try_command="", previous=(), later=()):
    """The walker's prompt; *previous* are the bug titles an earlier walk filed, now closed.
    *later* are the open epics that wait for this one (vap-vi32): what they will build is
    missing here by design, so the walker must not file it."""
    after = ("\nThese later epics wait for this one and are not built yet. Something missing here that "
             "one of them covers is not a bug of this epic: do not file it.\n" + later_epics(later)
             if later else "")
    lines = "".join(f"- {child.get('id')}: {child.get('title', '')}\n" for child in children[:40])
    before = ("\nAn earlier walk found these bugs; they have since been fixed and merged. Check them "
              "again on the way:\n" + "".join(f"- {title}\n" for title in previous[:MAX_BUGS])
              if previous else "")
    start = (f"   This repository starts its program with: {try_command}\n" if try_command.strip()
             else "   Find how to start the program in README.md or AGENTS.md, or from the code.\n")
    return PROMPT.format(repo=repo, epic_id=epic.get("id", ""), title=epic.get("title", ""),
                         description=(epic.get("description") or "").strip()[:6_000],
                         children=lines or "- (none listed)\n", previous=before, later=after, start=start,
                         result=RESULT_FILE)


def read_result(workspace) -> str:
    """The walker's result file as text, never following a link; "" when absent or unsafe."""
    path = Path(workspace) / RESULT_FILE
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return ""
    with os.fdopen(fd, "rb") as handle:
        if not os.path.isfile(f"/proc/self/fd/{handle.fileno()}") and not path.is_file():
            return ""
        return handle.read(RESULT_BYTES + 1)[:RESULT_BYTES].decode(errors="replace")


def _text(value, limit):
    return " ".join(str(value).split())[:limit] if isinstance(value, (str, int, float)) else ""


def judge(raw: str):
    """(outcome, journeys, bugs, problem). *outcome* is CLEAN, BUGS or INVALID."""
    try:
        data = json.loads(raw) if raw.strip() else None
    except ValueError:
        return INVALID, [], [], "the result is not valid JSON"
    if not isinstance(data, dict):
        return INVALID, [], [], f"no {RESULT_FILE} was written" if not raw.strip() else "the result is not a JSON object"
    journeys, bugs = data.get("journeys"), data.get("bugs")
    if not isinstance(journeys, list) or not isinstance(bugs, list):
        return INVALID, [], [], "the result needs a journeys list and a bugs list"
    kept_journeys = []
    for item in journeys[:20]:
        if not isinstance(item, dict) or not _text(item.get("name"), 200):
            return INVALID, [], [], "each journey needs a name"
        result = item.get("result")
        if result not in ("pass", "fail"):
            return INVALID, [], [], "each journey's result is pass or fail"
        kept_journeys.append({"name": _text(item["name"], 200), "result": result,
                              "observed": _text(item.get("observed", ""), 400)})
    kept_bugs = []
    for item in bugs[:MAX_BUGS]:
        title = _text(item.get("title"), TITLE_CHARS) if isinstance(item, dict) else ""
        if not title:
            return INVALID, [], [], "each bug needs a title"
        body = item.get("body") if isinstance(item.get("body"), str) else ""
        kept_bugs.append({"title": title, "body": body.strip()[:BODY_CHARS]})
    if not kept_journeys and not kept_bugs and not _text(data.get("no_journeys"), 300):
        return INVALID, [], [], "no journeys were walked and no_journeys does not say why"
    if any(item["result"] == "fail" for item in kept_journeys) and not kept_bugs:
        return INVALID, [], [], "a journey failed but no bug was filed for it"
    return (BUGS if kept_bugs else CLEAN), kept_journeys, kept_bugs, ""


def summary(outcome, journeys, bugs, round_):
    """One line for the epic's metadata and the Projects page."""
    passed = sum(item["result"] == "pass" for item in journeys)
    walked = f"{passed} of {len(journeys)} journeys passed" if journeys else "no user journeys to walk"
    if outcome == CLEAN:
        return f"Journey walk {round_}: clean, {walked}."
    return f"Journey walk {round_}: {walked}; {len(bugs)} bug{'s' if len(bugs) != 1 else ''} filed."


def note(outcome, journeys, bugs, round_, problem="", filed=()):
    """The walk's record, written as a note on the epic."""
    lines = [summary(outcome, journeys, bugs, round_) if outcome != INVALID
             else f"Journey walk {round_}: no usable result ({problem})."]
    for item in journeys:
        lines.append(f"- {item['name']}: {item['result']}" + (f" ({item['observed']})" if item["observed"] else ""))
    for (bug, bead_id) in zip(bugs, list(filed) + [""] * len(bugs)):
        lines.append(f"- bug{' ' + bead_id if bead_id else ''}: {bug['title']}")
    return "\n".join(lines)[:NOTE_CHARS]


def bug_ref(epic_id, round_, index):
    """The external ref that files each walk's bug once, across a retried scan."""
    return f"fleet-walk:{epic_id}:{round_}:{index}"


def worker_fields(metadata):
    """The walk worker's handle fields from the epic's metadata, or None when incomplete."""
    values = [(metadata or {}).get(f"fleet_walk_{name}") for name in WORKER_FIELDS]
    return values if all(values) else None
