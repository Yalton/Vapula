#!/usr/bin/env python3
"""Decide which CI test steps a change needs, from the files it touches.

    python3 .gitea/ci_scope.py BASE HEAD

Compares HEAD with its merge base against BASE and appends to $GITHUB_OUTPUT
(or prints, without it):

    controller=full|some|none   the whole controller suite, some modules, none
    controller_tests=...        with "some": the modules to run, from controller/
    adapters=true|false         the adapter tests

The job always runs and always reports a status; only its test steps are
skipped, so a required check never waits on a job that did not start (a
`paths:` filter on the trigger would leave it pending).

Anything this does not recognise runs the whole suite, as does any doubt: a
missing or all-zero BASE, a commit git cannot find, an empty diff.

- A file under adapters/NAME/ runs the adapter tests, plus the controller test
  modules that mention NAME (they load the OpenCode plugin and the bridge).
- Other Markdown outside controller/ whose file name no controller test
  mentions needs no tests (test_deploy.py reads docs/runbook.md, so that one,
  like any README.md, runs everything).
- Anything else runs everything.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONTROLLER_TESTS = "controller/tests"


def scope(paths: list[str], tests: dict[str, str]) -> dict[str, str]:
    """The steps `paths` need, given each controller test module's text by path."""
    full = {"controller": "full", "controller_tests": "", "adapters": "true", "go": "true", "runner": "true", "ui": "true"}
    if not paths:
        return full
    modules: set[str] = set()
    adapters = False
    go_changed = False
    runner_changed = False
    ui_changed = False
    for path in paths:
        parts = path.split("/")
        if parts[0] == "go" and len(parts) >= 2:
            go_changed = True
            continue
        if parts[0] == "runner" and len(parts) >= 2:
            runner_changed = True
            continue
        if len(parts) >= 2 and parts[0] == "controller" and parts[1] == "vapula-ui":
            ui_changed = True
            continue
        if parts[0] == "adapters" and len(parts) > 2:
            adapters = True
            modules.update(test for test, text in tests.items() if parts[1] in text)
            continue
        if parts[0] in (".arch", "architecture", "scripts") or path in (
            "ARCHITECTURE.md",
            "controller/deploy.sh",
            "controller/worker-image/Dockerfile",
            "controller/systemd/vapula.service",
        ):
            continue
        if parts[0] != "controller" and path.endswith(".md"):
            if any(parts[-1] in text for text in tests.values()):
                return full
            continue
        return full
    need_controller = bool(modules or runner_changed or ui_changed)
    return {
        "controller": "some" if need_controller else "none",
        "controller_tests": " ".join(sorted(m.removeprefix("controller/") for m in modules)),
        "adapters": "true" if adapters else "false",
        "go": "true" if go_changed else "false",
        "runner": "true" if runner_changed else "false",
        "ui": "true" if ui_changed else "false",
    }


def changed_paths(base: str, head: str) -> list[str] | None:
    """Files changed since HEAD's merge base with BASE, or None when git cannot say."""
    if not base or not base.strip("0") or not head:
        return None
    try:
        merge_base = subprocess.run(["git", "-C", str(ROOT), "merge-base", base, head],
                                    check=True, capture_output=True, text=True).stdout.strip()
        diff = subprocess.run(["git", "-C", str(ROOT), "diff", "--name-only", "--no-renames", "-z",
                               merge_base, head], check=True, capture_output=True, text=True).stdout
    except (OSError, subprocess.CalledProcessError) as error:
        print(f"ci-scope: cannot diff {base}..{head}: {getattr(error, 'stderr', error)}", file=sys.stderr)
        return None
    return [path for path in diff.split("\0") if path]


def controller_tests() -> dict[str, str]:
    return {path.relative_to(ROOT).as_posix(): path.read_text(errors="replace")
            for path in sorted((ROOT / CONTROLLER_TESTS).glob("*.py"))}


def main(argv: list[str]) -> int:
    base, head = (argv + ["", ""])[:2]
    paths = changed_paths(base, head)
    decision = scope(paths or [], controller_tests())
    print(f"ci-scope: {len(paths) if paths is not None else 'unknown'} changed file(s)")
    for path in (paths or [])[:50]:
        print(f"  {path}")
    lines = [f"{key}={value}" for key, value in decision.items()]
    print("\n".join(lines))
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a") as handle:
            handle.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
