"""Rerun the tests a failed verification named, once, before counting it (vap-p82y).

A loaded host can make a correct candidate's timing-sensitive test fail: Allstotle-042.3.1
lost its bead to one 10-second client timeout while four agents ran, and the same test
passed 3/3 alone. A verification that fails is therefore read for the tests that failed.
When they can be named and rerun on their own, that rerun is the second opinion; a pass
means the failure was flaky, not the candidate's.

Only two shapes are understood, and only when the test run is the command's last step,
so a rerun can never skip a later step the command would have run:

- Go: `... && go test <args>`. Top-level `--- FAIL: TestX` lines and `FAIL\t<package>`
  lines give `go test -count=1 -run '^(TestX|...)$' <packages>`. A build or setup
  failure, or failures with no test named, are never rerun.
- pytest: `... && pytest ...` or `python -m pytest ...`. `FAILED <id>` lines give
  `pytest -q <ids>`, with the same invocation. Errors (collection, fixtures) are
  never rerun.

The rerun drops the test step's other arguments (Go build tags, pytest options).
A rerun that fails because of that counts as a failure, as it did before.

Anything else is not rerun, so a real failure costs no second run.
"""

from __future__ import annotations

import re
import shlex

MAX_TESTS = 20
_GO_TEST = re.compile(r"^--- FAIL: (Test\w*|Example\w*|Fuzz\w*) \(")
_GO_PACKAGE = re.compile(r"^FAIL\t([\w.\-/]+)\t")
_GO_BROKEN = re.compile(r"^FAIL\t\S+ \[(build|setup) failed\]|^# \S+", re.MULTILINE)
_PYTEST_FAILED = re.compile(r"^FAILED ([\w./\-]+\.py::[^\s]+)")
_PYTEST_ERROR = re.compile(r"^ERROR ", re.MULTILINE)
_PYTEST_CALL = re.compile(r"^((?:python3? -m )?pytest)(\s|$)")
_SHELL_JOIN = re.compile(r"\|\||[;|&`$()<>\n]")


def rerun_command(command, output):
    """(rerun command, test names) for a failed verification, or None.

    The rerun keeps the command's `cd` steps, so it runs where the tests ran, and
    drops the others (vet, lint), which passed: the failing step was the last.
    """
    steps = [step.strip() for step in command.split("&&")]
    if any(not step or _SHELL_JOIN.search(step) for step in steps):
        return None
    *before, step = steps
    if any("go test" in s or _PYTEST_CALL.match(s) for s in before):
        return None
    if step.startswith("go test"):
        found = _go(output)
    elif _PYTEST_CALL.match(step):
        found = _pytest(step, output)
    else:
        return None
    if found is None:
        return None
    rerun, tests = found
    return " && ".join([*(s for s in before if s.startswith("cd ")), rerun]), tests


def _go(output):
    if _GO_BROKEN.search(output):
        return None
    tests, packages = [], []
    for line in output.splitlines():
        if (match := _GO_TEST.match(line)) and match.group(1) not in tests:
            tests.append(match.group(1))
        elif (match := _GO_PACKAGE.match(line)) and match.group(1) not in packages:
            packages.append(match.group(1))
    if not tests or not packages or len(tests) > MAX_TESTS:
        return None
    pattern = "^(" + "|".join(tests) + ")$"
    return (" ".join(["go", "test", "-count=1", "-run", shlex.quote(pattern), *map(shlex.quote, packages)]),
            tests)


def _pytest(step, output):
    if _PYTEST_ERROR.search(output):
        return None
    tests = []
    for line in output.splitlines():
        if (match := _PYTEST_FAILED.match(line)) and match.group(1) not in tests:
            tests.append(match.group(1))
    if not tests or len(tests) > MAX_TESTS:
        return None
    # Only the invocation: the step's own paths would rerun the whole suite again.
    return " ".join([_PYTEST_CALL.match(step).group(1), "-q", *map(shlex.quote, tests)]), tests
