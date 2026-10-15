"""Refuse candidates whose tests rewrite the standard library they check.

A green verify only means the candidate's tests passed.  When the worker also
wrote those tests it can make anything pass: on ail-9a8 a test's setUp
replaced ``hashlib.sha256`` with a fake fixed digest so that
sha256('') == sha256('a') held.  This module is the deterministic guard the
controller runs between verification and publication.  It reads the staged
candidate diff in the controller's own clone and flags, on lines the candidate
added to test files (``test_*.py``, ``*_test.py``, anything under a
``tests``/``test`` directory, ``conftest.py`` and ``sitecustomize.py``):

* assignment to an attribute of a stdlib or builtins module
  (``hashlib.sha256 = ...``, ``builtins.len = ...``, ``sys.modules[...] = ...``),
  and ``setattr``/``delattr`` on one;
* ``patch``/``mock.patch``/``mocker.patch`` whose string target starts with a
  stdlib module, and ``patch.object``/``patch.multiple``/``monkeypatch.setattr``
  /``monkeypatch.delattr`` whose target is a stdlib module.

Patching the project's own collaborators (``patch('mypkg.client.fetch')``,
``patch.object(self.service, 'run')``) is ordinary test design and is never
flagged.  Nor is any patch of a stdlib I/O boundary: the process, filesystem,
network, clock, randomness, signal, platform and logging modules (and their
submodules) in ``BOUNDARY_MODULES``, plus ``builtins.open``/``input``/``print``
in ``BOUNDARY_NAMES``.  Faking those isolates a test from the outside world.
Everything else in the stdlib stays flagged (hashlib, hmac, math, json, re,
base64, decimal, operator, functools, collections, struct, zlib, unittest...):
there a fake changes the answer under test rather than isolating I/O.
``sys.modules[...] = ...`` is still flagged, because it replaces whichever
module it names, not ``sys`` itself.

Limits, kept deliberately so false positives stay low:

* It is a heuristic over syntax.  Indirection defeats it: ``getattr(m, name)``
  aliases, ``importlib.import_module('hashlib')``, ``vars(hashlib)[...]``,
  ``exec``, patching through a project module (``patch('mypkg.mod.hashlib.sha256')``
  or ``patch('mypkg.mod.sha256')``), and fakes installed by non-test helper
  modules or ``.pth`` files.
* Module names resolve through the file's own imports; a bare name that is
  not imported is taken at face value, so a local variable named like a
  stdlib module (``json = ...; json.x = 1``) would be flagged.
* A project package that shadows a stdlib name would be treated as stdlib.
* Only lines the candidate added are judged; a node spanning several lines
  counts if any of its lines was added.  A file that does not parse is
  skipped: if the tests import it, verification already failed.
* It does not judge whether a project-level patch fakes the very unit under
  test; that needs a reviewer, not a parser.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys

STDLIB_MODULES = frozenset(getattr(sys, "stdlib_module_names", ())) | {"builtins", "__builtin__"}
# Stdlib I/O boundaries. Patching these modules or their submodules, whatever
# the attribute, isolates a test from processes, files, the network, the clock
# or the host; it does not change what the code under test computes.
BOUNDARY_MODULES = frozenset({
    # process and filesystem
    "subprocess", "os", "shutil", "tempfile", "pathlib", "io", "glob",
    # network
    "urllib", "http", "socket", "ssl", "smtplib", "ftplib", "email", "select",
    "selectors", "asyncio",
    # clock, randomness, host and process environment
    "time", "datetime", "random", "secrets", "uuid", "signal", "getpass",
    "platform", "logging", "sys",
})
BOUNDARY_NAMES = frozenset({"builtins.open", "builtins.input", "builtins.print"})
SPECIAL_FILES = {"conftest.py", "sitecustomize.py", "usercustomize.py"}
TEST_DIRECTORIES = {"test", "tests", "testing"}
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    detail: str


def is_test_path(path: str) -> bool:
    """Whether *path* is a Python file whose code runs as or around tests."""
    pure = PurePosixPath(path)
    if pure.suffix != ".py":
        return False
    name = pure.name
    return (name in SPECIAL_FILES or name.startswith("test_") or name.endswith(("_test.py", "_tests.py"))
            or name == "tests.py" or any(part in TEST_DIRECTORIES for part in pure.parts[:-1]))


def added_lines(diff: str) -> dict[str, set[int]]:
    """Post-image line numbers each file gained, from ``git diff -U0`` output."""
    result: dict[str, set[int]] = {}
    path, line = None, 0
    for text in diff.splitlines():
        if text.startswith("+++ "):
            target = text[4:]
            path = target[2:] if target.startswith("b/") else None
            continue
        if text.startswith("diff --git ") or text.startswith("--- "):
            continue
        hunk = _HUNK.match(text)
        if hunk:
            line = int(hunk.group(1))
            continue
        if path and text.startswith("+"):
            result.setdefault(path, set()).add(line)
            line += 1
    return result


def _aliases(tree: ast.AST) -> dict[str, str]:
    """Local name -> dotted module path, from the file's imports."""
    names: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    names[alias.asname] = alias.name
                else:
                    top = alias.name.split(".")[0]
                    names[top] = top
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for alias in node.names:
                names[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return names


def _dotted(node: ast.AST, aliases: dict[str, str]) -> str | None:
    """The dotted name an imported module expression refers to, or None
    (``self.x``, locals, calls...)."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    # Only an imported name can be a module: a local variable that happens to
    # share a stdlib module's name (``queue = FakeQueue()``) is not one.
    if node.id not in aliases:
        return None
    parts.append(aliases[node.id])
    return ".".join(reversed(parts))


def _stdlib(dotted: str | None) -> bool:
    if not dotted:
        return False
    top = dotted.split(".")[0]
    return top in STDLIB_MODULES and top not in BOUNDARY_MODULES and dotted not in BOUNDARY_NAMES


def _string(node: ast.AST | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _is_patch(func: ast.AST, aliases: dict[str, str]) -> bool:
    """``patch``, ``mock.patch``, ``mocker.patch`` and friends."""
    if isinstance(func, ast.Name):
        return aliases.get(func.id, func.id).split(".")[-1] == "patch"
    return isinstance(func, ast.Attribute) and func.attr == "patch"


def _call_finding(node: ast.Call, aliases: dict[str, str]) -> str | None:
    func, args = node.func, node.args
    first = args[0] if args else None
    if isinstance(func, ast.Name) and func.id in {"setattr", "delattr"} and len(args) >= 2:
        owner = _dotted(first, aliases)
        target = f"{owner}.{_string(args[1]) or '?'}" if owner else None
        if _stdlib(owner) and _stdlib(target):
            return f"{func.id}() on stdlib module {owner}"
        return None
    if _is_patch(func, aliases):
        target = _string(first)
        if _stdlib(target):
            return f"patches stdlib {target}"
        return None
    if not isinstance(func, ast.Attribute):
        return None
    if func.attr in {"object", "multiple"} and _is_patch(func.value, aliases):
        owner = _dotted(first, aliases) if first is not None else None
        attribute = _string(args[1]) if len(args) > 1 else None
        target = f"{owner}.{attribute}" if owner and attribute else owner
        if _stdlib(owner) and _stdlib(target):
            return f"patch.{func.attr} on stdlib module {owner}"
        return None
    if func.attr in {"setattr", "delattr"} and first is not None:
        target = _string(first)
        if target is None:
            owner = _dotted(first, aliases)
            attribute = _string(args[1]) if len(args) > 1 else None
            target = f"{owner}.{attribute}" if owner and attribute else owner
        if _stdlib(target):
            return f"{func.attr} replaces stdlib {target}"
    return None


def _assign_targets(node: ast.AST):
    if isinstance(node, ast.Assign):
        return node.targets
    if isinstance(node, (ast.AugAssign, ast.AnnAssign)):
        return [node.target]
    if isinstance(node, ast.Delete):
        return node.targets
    return []


def _target_finding(target: ast.AST, aliases: dict[str, str]) -> str | None:
    if isinstance(target, (ast.Tuple, ast.List)):
        for element in target.elts:
            found = _target_finding(element, aliases)
            if found:
                return found
        return None
    if isinstance(target, ast.Attribute):
        name = _dotted(target, aliases)
        owner = _dotted(target.value, aliases)
        if _stdlib(owner) and _stdlib(name):
            return f"assigns stdlib {name}"
    if isinstance(target, ast.Subscript) and _dotted(target.value, aliases) == "sys.modules":
        return "replaces an entry in sys.modules"
    return None


def scan_source(path: str, source: str, added: set[int]) -> list[Finding]:
    """Findings in *source* (the post-image of *path*) on its *added* lines."""
    try:
        tree = ast.parse(source, filename=path)
    except (SyntaxError, ValueError):
        return []
    aliases = _aliases(tree)
    findings: dict[int, Finding] = {}
    for node in ast.walk(tree):
        detail = None
        if isinstance(node, ast.Call):
            detail = _call_finding(node, aliases)
        else:
            for target in _assign_targets(node):
                detail = _target_finding(target, aliases)
                if detail:
                    break
        if not detail:
            continue
        span = range(node.lineno, (getattr(node, "end_lineno", None) or node.lineno) + 1)
        touched = [line for line in span if line in added]
        if touched and node.lineno not in findings:
            findings[node.lineno] = Finding(path, node.lineno, detail)
    return [findings[line] for line in sorted(findings)]


def describe(findings: list[Finding], limit: int = 5) -> str:
    """One line naming each offending file:line, for notes and stuck reasons."""
    shown = "; ".join(f"{f.path}:{f.line} {f.detail}" for f in findings[:limit])
    more = f" (and {len(findings) - limit} more)" if len(findings) > limit else ""
    return (f"candidate tests tamper with the standard library they check: {shown}{more}")


def candidate_findings(workspace: str | Path) -> list[Finding]:
    """Scan the staged candidate in a controller-owned clone against its HEAD.

    Only call this on the trusted clone: Git honours repository configuration,
    which a worker controls in its own checkout.  Any Git failure raises, so a
    candidate that cannot be inspected is never published.
    """
    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(workspace), *args], text=True,
                              capture_output=True, check=True, errors="replace").stdout

    # Whole-file reads come from the index, the exact tree to be committed.
    diff = git("diff", "--cached", "--no-color", "--no-ext-diff", "--no-renames",
               "--diff-filter=AM", "-U0", "HEAD", "--", "*.py")
    findings: list[Finding] = []
    for path, lines in sorted(added_lines(diff).items()):
        if is_test_path(path):
            findings.extend(scan_source(path, git("show", f":{path}"), lines))
    return findings


def committed_findings(workspace: str | Path, verified_base: str) -> list[Finding]:
    """Scan test lines committed after an already verified candidate."""
    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(workspace), *args], text=True,
                              capture_output=True, check=True, errors="replace").stdout

    diff = git("diff", "--no-color", "--no-ext-diff", "--no-renames",
               "--diff-filter=AM", "-U0", verified_base, "HEAD", "--", "*.py")
    findings: list[Finding] = []
    for path, lines in sorted(added_lines(diff).items()):
        if is_test_path(path):
            findings.extend(scan_source(path, git("show", f"HEAD:{path}"), lines))
    return findings


def conflict_findings(workspace: str | Path, head: str, base: str) -> list[Finding]:
    """Scan only staged test lines absent from both merge parents.

    The trusted conflict checkout's index is the proposed merge tree. Lines
    inherited from either parent are already reviewed by that side and must
    not be attributed to the repair worker.
    """
    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(workspace), *args], text=True,
                              capture_output=True, check=True, errors="replace").stdout

    def added(parent: str) -> dict[str, set[int]]:
        return added_lines(git("diff", "--cached", "--no-color", "--no-ext-diff",
                               "--no-renames", "--diff-filter=AM", "-U0", parent,
                               "--", "*.py"))

    head_lines, base_lines = added(head), added(base)
    findings: list[Finding] = []
    for path, lines in sorted(head_lines.items()):
        new_lines = lines & base_lines.get(path, set())
        if new_lines and is_test_path(path):
            findings.extend(scan_source(path, git("show", f":{path}"), new_lines))
    return findings
