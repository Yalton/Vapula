"""Find tests that tamper with the standard library they check (vap-ygek.5.1).

vapulad runs this with ``python3 -I`` on its own host, never in a worker.
stdin is JSON ``{"files": [{"path": ..., "source": ..., "added": [line, ...]}]}``,
the test files a job's change touches with the post-image line numbers it
added; stdout is JSON ``[{"path", "line", "detail"}]``. go/internal/scheduler
/tamper.go chooses the files and reads them from the job's index.

Ported from the Python controller's fleet/tamper.py (5deb4b28^), whose
docstring gives the rules and their limits: on added lines of test files it
flags assignment to, setattr/delattr on, and patch/monkeypatch of a stdlib or
builtins attribute, except the I/O boundary modules below, and writes to
sys.modules. Patching a project's own code is never flagged.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
import json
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


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    detail: str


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


def main() -> int:
    if not getattr(sys, "stdlib_module_names", None):
        print("tamper_check needs Python 3.10 or newer (sys.stdlib_module_names)", file=sys.stderr)
        return 2
    request = json.load(sys.stdin)
    out = []
    for f in request.get("files", []):
        for finding in scan_source(f["path"], f["source"], set(f.get("added", []))):
            out.append({"path": finding.path, "line": finding.line, "detail": finding.detail})
    json.dump(out, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
