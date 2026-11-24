"""Goal jobs (vap-ec0r.9): a loop of worker iterations on one branch until a stop condition holds.

This module holds what does not touch Docker, Git or the store: the goal spec a
submitter sends, how a check's output is read, the caps, the iteration prompt
and the pull request body. vapula.engine runs the loop; docs/design.md
("Goal jobs") explains the choices.
"""

from __future__ import annotations

import json
import math
import posixpath
import re
import shlex

from vapula.prompts import WORK_ORDER_MECHANISM

COMMAND_LIMIT = 2000
LIMITS = {  # field: (lowest, highest, default)
    "max_iterations": (1, 50, 5),
    "max_minutes": (5, 1440, 480),
    # No token limit unless the submitter sets one: the iteration and wall-clock caps bound the loop.
    "token_budget": (50_000, 50_000_000, None),
    "check_timeout_seconds": (10, 3600, 600),
}
DIRECTIONS = ("min", "max")
STUCK_AFTER = 3  # uncommitted iterations in a row that end the loop
# Budget left below this is spent: a frontier grant this small cannot finish an iteration.
MIN_GRANT = 20_000
# Tokens the loop leaves for the publication reviewer (and its repair), which the goal budget pays
# for too: about what one read-only frontier review spends (a planner, which also only reads, gets
# 200,000), held to a quarter of a small budget so the iterations keep most of it.
REVIEW_RESERVE = 150_000
CHECK_TAIL = 2000  # characters of the last check's output a next iteration reads
NUMBER = re.compile(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?")
KEEPS = ("all", "best")  # keep every verified iteration, or (metric goals) only those no worse than the best
DISCARDED = "discarded"  # a keep-best iteration whose metric was worse than the best: verified, not committed
FIELDS = {"stop_command", "metric_command", "target", "direction", "keep", *LIMITS}
# Iteration 0's outcome: the check run once on the base before iteration 1. Not an iteration:
# it counts against no cap but the wall clock, and nothing is committed for it.
BASELINE = "baseline"
CHECKED = ("committed", BASELINE)  # rows whose check ran on code that is on the branch


class GoalError(ValueError):
    def __init__(self, field, message):
        super().__init__(message)
        self.field, self.message = field, message


def _command(raw, field):
    if not isinstance(raw, str) or not raw.strip() or len(raw) > COMMAND_LIMIT or "\x00" in raw:
        raise GoalError(field, f"{field} must be a command of 1-{COMMAND_LIMIT} characters")
    return raw.strip()


def parse(raw):
    """A validated goal spec from a submitter's *raw* object, or GoalError naming the bad field.

    Exactly one of stop_command (done when it exits 0) or metric_command with
    target and direction (done when the last number it prints reaches target).
    """
    if not isinstance(raw, dict):
        raise GoalError("goal", "goal must be an object")
    unknown = sorted(set(raw) - FIELDS)
    if unknown:
        raise GoalError("goal", f"unknown goal fields: {', '.join(unknown)}")
    stop, metric = raw.get("stop_command"), raw.get("metric_command")
    if (stop is None) == (metric is None):
        raise GoalError("goal", "give exactly one of stop_command or metric_command")
    goal = {}
    if stop is not None:
        if "target" in raw or "direction" in raw:
            raise GoalError("goal", "target and direction go with metric_command")
        goal.update(mode="check", command=_command(stop, "stop_command"), target=None, direction=None)
    else:
        target, direction = raw.get("target"), raw.get("direction")
        if (isinstance(target, bool) or not isinstance(target, (int, float))
                or not math.isfinite(float(target))):
            raise GoalError("target", "target must be a finite number")
        if direction not in DIRECTIONS:
            raise GoalError("direction", "direction must be min or max")
        goal.update(mode="metric", command=_command(metric, "metric_command"), target=float(target),
                    direction=direction)
    for field, (low, high, default) in LIMITS.items():
        value = raw.get(field, default)
        if value is None and default is None:
            goal[field] = None
            continue
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise GoalError(field, f"{field} must be a whole number from {low} to {high}")
        goal[field] = value
    keep = raw.get("keep", "all")
    if keep not in KEEPS:
        raise GoalError("keep", "keep must be all or best")
    goal["keep"] = keep  # a stop goal has no metric to compare, so it keeps every iteration either way
    return goal


def load(thread):
    """The goal spec of a thread row, or None for every chat that is not a goal job."""
    raw = (thread or {}).get("goal_json") or ""
    return json.loads(raw) if raw else None


def read_metric(output):
    """The metric a metric command printed: its last output line that is one number; None without one."""
    for line in reversed((output or "").splitlines()):
        text = line.strip()
        if NUMBER.fullmatch(text):
            value = float(text)
            return value if math.isfinite(value) else None
    return None


def evaluate(goal, passed, output):
    """(check_result, metric, met) for one check run: check_result is passed or failed."""
    if goal["mode"] == "check":
        return ("passed" if passed else "failed"), None, bool(passed)
    metric = read_metric(output) if passed else None
    if metric is None:
        return "failed", None, False
    met = metric <= goal["target"] if goal["direction"] == "min" else metric >= goal["target"]
    return ("passed" if met else "failed"), metric, met


def better(goal, a, b):
    """True when metric *a* is better than *b* for this goal."""
    return a < b if goal["direction"] == "min" else a > b


def keeps_best(goal):
    return goal["mode"] == "metric" and goal.get("keep", "all") == "best"


def discard(goal, iterations, metric, met):
    """True when a keep-best goal must drop an iteration that measured *metric*: it is worse than the
    best kept so far (the baseline counts), or printed no metric although one was measured before."""
    if not keeps_best(goal) or met:
        return False
    best = best_metric(goal, iterations)
    return best is not None and (metric is None or better(goal, best, metric))


def best_metric(goal, iterations):
    values = [row["metric"] for row in iterations if row["outcome"] in CHECKED and row["metric"] is not None]
    if not values:
        return None
    return min(values) if goal["direction"] == "min" else max(values)


def last_check(iterations):
    """The output of the newest check that ran on the branch (the baseline's before iteration 1), or ''."""
    checked = [row for row in iterations if row["outcome"] in CHECKED]
    return checked[-1]["detail"] if checked else ""


def condition(goal):
    if goal["mode"] == "check":
        return f"`{goal['command']}` exits 0"
    sign = "<=" if goal["direction"] == "min" else ">="
    return f"the number `{goal['command']}` prints last is {sign} {goal['target']:g}"


def describe(row):
    """One line about a settled iteration, for prompts and the pull request."""
    parts = []
    if row["outcome"] == BASELINE:
        text = f"baseline before iteration 1 (at {row['commit_sha'][:10]}): check {row['check_result'] or 'not run'}"
        return text + (f", metric {row['metric']:g}" if row["metric"] is not None else "")
    if row["outcome"] == DISCARDED:
        parts.append("discarded, not committed: the metric was worse than the best so far")
        parts.append(f"check {row['check_result'] or 'not run'}")
        if row["metric"] is not None:
            parts.append(f"metric {row['metric']:g}")
    elif row["outcome"] == "committed":
        parts.append(f"committed {row['commit_sha'][:10]}")
        parts.append(f"check {row['check_result'] or 'not run'}")
        if row["metric"] is not None:
            parts.append(f"metric {row['metric']:g}")
    else:
        parts.append(f"not committed ({(row['detail'] or 'failed')[:200]})")
    return f"iteration {row['seq']}: " + ", ".join(parts)


def stuck(iterations):
    """True when the last STUCK_AFTER settled iterations were all left uncommitted (failed or discarded)."""
    settled = [row for row in iterations if row["outcome"] not in ("running", BASELINE)]
    tail = settled[-STUCK_AFTER:]
    return len(tail) == STUCK_AFTER and all(row["outcome"] in ("failed", DISCARDED) for row in tail)


def review_reserve(goal):
    """The tokens this goal's iterations leave for its publication review (0 with no token limit)."""
    if goal.get("token_budget") is None:
        return 0
    return min(REVIEW_RESERVE, goal["token_budget"] // 4)


def cap_reason(goal, *, next_seq, elapsed_seconds, tokens_charged, iterations):
    """Why the loop must not start iteration *next_seq*, or ''."""
    if stuck(iterations):
        return f"stuck: {STUCK_AFTER} iterations in a row were not committed"
    if next_seq > goal["max_iterations"]:
        return f"iteration cap reached ({goal['max_iterations']})"
    if elapsed_seconds is not None and elapsed_seconds >= goal["max_minutes"] * 60:
        return f"wall-clock cap reached ({goal['max_minutes']} minutes)"
    if (goal.get("token_budget") is not None
            and goal["token_budget"] - tokens_charged < MIN_GRANT + review_reserve(goal)):
        return f"token budget spent ({tokens_charged:,} of {goal['token_budget']:,} tokens)"
    return ""


GOAL_PROMPT = """You are working unattended on the repository {repo}, checked out at /workspace.

This is iteration {n} of at most {cap} in a goal loop. Each iteration is a fresh session that makes
one improvement toward the goal; the controller commits verified work and then checks the goal.

Goal from the owner:
{instruction}

The loop stops when {condition}.
The controller runs that check itself in an isolated container after you finish; you may run it too.
{history}{follow_ups}
Rules:
1. Make one focused change that moves toward the goal. Never ask the owner a question and never wait
   for an answer. When something is ambiguous, choose the most reasonable option and add one line
   about it to `.fleet-assumptions.md`.
2. cd /workspace. Write only inside it. Do not commit, push, open or merge a pull request, or use
   credentials. The controller verifies, commits and publishes your change after you finish.
3. Keep earlier work working. As your last step run exactly: {verify_command}
   Only work that passes it is committed. Do not leave trailing whitespace or whitespace-only lines.
4. When done, report what you changed and the results, then finish.
5. Leave proof in `.fleet-evidence/evidence.md`: the exact commands you ran and what you observed.
   Keep at most five artifacts, each under 1 MiB.
"""


def prompt(*, repo, instruction, goal, n, iterations, last_check, follow_ups, verify_command):
    """The iteration prompt: the goal, the controller's log of earlier iterations, and the last check's output."""
    history = ""
    settled = [row for row in iterations if row["outcome"] != "running" and row["seq"] < n]
    if settled:
        history = "\nEarlier iterations (oldest first):\n" + "\n".join(f"- {describe(r)}" for r in settled) + "\n"
        if goal["mode"] == "metric":
            best = best_metric(goal, settled)
            if best is not None:
                history += f"Best metric so far: {best:g} (target {goal['target']:g}, {goal['direction']}).\n"
            last = settled[-1]
            if (best is not None and last["outcome"] == "committed" and last["metric"] is not None
                    and better(goal, best, last["metric"])):
                history += "The last iteration made the metric worse; recover from that first.\n"
    if last_check:
        history += ("\nThe last check printed (its end):\n```\n" + last_check[-CHECK_TAIL:].replace("```", "'''")
                    + "\n```\n")
    extra = ("\nMessages from the owner (newest last):\n" + "\n".join(f"- {t}" for t in follow_ups) + "\n"
             if follow_ups else "")
    return GOAL_PROMPT.format(repo=repo, n=n, cap=goal["max_iterations"], instruction=instruction,
                              condition=condition(goal), history=history, follow_ups=extra,
                              verify_command=verify_command) + "\n" + WORK_ORDER_MECHANISM + "\n"


def check_input_warning(command, paths):
    """A pull request warning when the loop changed files the check command names, or ''.

    "Goal met" comes from a check that runs the candidate's own files: an iteration that edits
    the benchmark or test the command runs can meet the goal without doing the work."""
    try:
        words = shlex.split(command)
    except ValueError:
        words = command.split()
    names = {posixpath.normpath(w.removeprefix("./")) for w in words if w}
    names |= {posixpath.basename(n) for n in names}
    hit = sorted(p for p in paths if p in command or p in names or posixpath.basename(p) in names)
    if not hit:
        return ""
    shown = ", ".join(f"`{p}`" for p in hit[:10]) + (" and more" if len(hit) > 10 else "")
    return (f"**Warning:** the iterations edited files the check uses ({shown}). The check runs the "
            "candidate's own files, so review those changes before trusting the result.")


def pr_section(goal, outcome, iterations, tokens_charged):
    """The goal section of the pull request body: the outcome and every iteration."""
    met = outcome == "met"
    lines = [f"**Goal {'met' if met else 'not met'}**" + ("" if met else f": {outcome.removeprefix('not met: ')}"),
             "", f"Stop condition: {condition(goal)}.",
             f"Caps: {goal['max_iterations']} iterations, {goal['max_minutes']} minutes, "
             + (f"{goal['token_budget']:,} frontier tokens" if goal.get("token_budget") is not None
                else "no token limit") + f" ({tokens_charged:,} charged).", "",
             "| Iteration | Commit | Check | Metric |", "| --- | --- | --- | --- |"]
    for row in iterations:
        if row["outcome"] == "running":
            continue
        commit = (DISCARDED if row["outcome"] == DISCARDED
                  else f"`{row['commit_sha'][:10]}`" if row["commit_sha"] else "not committed")
        check = row["check_result"] or (row["detail"] or "failed")[:120].replace("|", "/").replace("\n", " ")
        metric = f"{row['metric']:g}" if row["metric"] is not None else ""
        seq = f"{row['seq']} (baseline)" if row["outcome"] == BASELINE else row["seq"]
        lines.append(f"| {seq} | {commit} | {check} | {metric} |")
    lines += ["", "Every committed iteration is its own commit: keep or drop commits before merging. "
                  "Vapula does not merge a goal pull request itself."]
    if keeps_best(goal):
        lines += ["", "keep: best. An iteration whose metric was worse than the best so far was discarded: "
                      "verified and measured, but never committed, so the next iteration started from the best."]
    return "\n".join(lines)
