"""Python adapter for repository maintenance.

Versions in use come from a lockfile (uv.lock, poetry.lock, Pipfile.lock) or
from requirements files where every requirement is pinned with `==`. The
adapter only parses files; it never installs, resolves or runs project code.
Anything it cannot pin to one version is an inventory gap, and a repository
with no resolved versions gets one "Add a lockfile" upkeep issue.

Python has no govulncheck equivalent, so reachability is never reported and
workers judge applicability by hand.
"""

from __future__ import annotations

import ast
import fnmatch
import json
import logging
import posixpath
import re
import tomllib
import urllib.error
import urllib.parse

from .maintenance_ecosystems import ECOSYSTEMS, Component, DependencyGrowth, Inventory

log = logging.getLogger(__name__)

LOCKFILES = ("uv.lock", "poetry.lock", "Pipfile.lock")
PYPI = "https://pypi.org/pypi"
INACTIVE = "Development Status :: 7 - Inactive"
# Requirements files are globbed from a directory listing when one is given.
# Without a lister they are looked up by the names projects commonly use;
# `-r` includes are followed either way.
REQUIREMENTS_GLOBS = ("requirements*.txt", "*-requirements.txt", "*_requirements.txt")
REQUIREMENTS_DIR = "requirements"
REQUIREMENTS_FILES = (
    "requirements.txt", "requirements-dev.txt", "requirements_dev.txt",
    "requirements-test.txt", "requirements_test.txt", "requirements-tests.txt",
    "dev-requirements.txt", "test-requirements.txt",
    "requirements/base.txt", "requirements/prod.txt", "requirements/production.txt",
    "requirements/dev.txt", "requirements/test.txt",
)
DECLARATION_FILES = ("pyproject.toml", "Pipfile")
# Optional-dependency or group names that only serve development.
_DEV_GROUP = re.compile(r"dev|test|lint|doc|type|check|qa", re.IGNORECASE)
_NAME = re.compile(r"^\s*([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*(\[[^\]]*\])?\s*(.*)$")
_EXACT = re.compile(r"^===?\s*([A-Za-z0-9][A-Za-z0-9.!+_-]*)$")
_POETRY_EXACT = re.compile(r"^(?:==)?\s*(\d[A-Za-z0-9.!+_-]*)$")
# PEP 440's version grammar (its appendix regex); the pre and dev groups make a pre-release.
_PEP440 = re.compile(r"""
    v?(?:(?:[0-9]+)!)?[0-9]+(?:\.[0-9]+)*
    (?P<pre>[-_.]?(?:a|b|c|rc|alpha|beta|pre|preview)[-_.]?[0-9]*)?
    (?:-[0-9]+|[-_.]?(?:post|rev|r)[-_.]?[0-9]*)?
    (?P<dev>[-_.]?dev[-_.]?[0-9]*)?
    (?:\+[a-z0-9]+(?:[-_.][a-z0-9]+)*)?
""", re.VERBOSE | re.IGNORECASE)
# pip options that change where packages come from, not which ones.
_IGNORED_OPTIONS = ("-i", "--index-url", "--extra-index-url", "-f", "--find-links",
                    "--pre", "--trusted-host", "--no-binary", "--only-binary",
                    "--prefer-binary", "--require-hashes", "--use-feature", "--no-index",
                    "-c", "--constraint")


def canonical(name):
    """PEP 503 normalized project name (the form OSV and lockfiles use)."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _is_dev_file(path):
    return bool(re.search(r"dev|test", posixpath.basename(path), re.IGNORECASE))


def parse_requirement(text):
    """(canonical name, pinned version or None) for one PEP 508 requirement.

    Returns None when the text names no package. Direct references
    (`name @ url`), ranges and bare names have no pinned version.
    """
    spec = text.split(";", 1)[0].strip()
    match = _NAME.match(spec)
    if not match:
        return None
    rest = match.group(3).strip()
    if rest.startswith("(") and rest.endswith(")"):
        rest = rest[1:-1].strip()
    exact = _EXACT.match(rest)
    version = exact.group(1) if exact and "*" not in exact.group(1) else None
    return canonical(match.group(1)), version


def _logical_lines(text):
    joined = re.sub(r"\\\r?\n", " ", text or "")
    for line in joined.splitlines():
        line = re.sub(r"(^|\s)#.*$", "", line).strip()
        if line:
            yield line


_EGG = re.compile(r"[#&]egg=([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)")


def _reference_name(line):
    """The project name of an editable, URL or path requirement, or None."""
    egg = _EGG.search(line)
    if egg:
        return canonical(egg.group(1))
    named = re.match(r"^\s*(?:-e\s+|--editable[=\s]+)?"
                     r"([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*(?:\[[^\]]*\])?\s*@", line)
    return canonical(named.group(1)) if named else None


def requirements_files(list_files):
    """Requirements files a lister shows at the root and in requirements/, or None.

    None (no lister, or the root listing is missing) means the caller falls
    back to the fixed REQUIREMENTS_FILES names.
    """
    if list_files is None:
        return None
    root = list_files("")
    if root is None:
        return None
    found = [path for path in root if "/" not in path and
             any(fnmatch.fnmatchcase(path, pattern) for pattern in REQUIREMENTS_GLOBS)]
    nested = list_files(REQUIREMENTS_DIR) or []
    found += [path for path in nested if path.startswith(REQUIREMENTS_DIR + "/")
              and path.count("/") == 1 and path.endswith(".txt")]
    return sorted(set(found))


def _requirements(read_file, path, seen):
    """Requirement rows of one requirements file, following `-r` includes."""
    if path in seen:
        return []
    seen.add(path)
    text = read_file(path)
    if text is None:
        return []
    rows = []
    for line in _logical_lines(text):
        # Hash options belong to the requirement before them.
        line = re.sub(r"\s--hash[=\s]\S+", "", line).strip()
        token = line.split(None, 1)[0].split("=", 1)[0]
        # Short options may carry their value directly: -rbase.txt, -egit+...
        option = token[:2] if re.match(r"-[A-Za-z].", token) else token
        if option in ("-r", "--requirement"):
            target = line[len(option):].strip().lstrip("=").strip()
            if target and not re.match(r"[a-z]+://", target):
                included = posixpath.normpath(posixpath.join(posixpath.dirname(path), target))
                if not included.startswith(("../", "/")):
                    rows.extend(_requirements(read_file, included, seen))
            continue
        if option in _IGNORED_OPTIONS:
            continue
        # -e/--editable, URLs and paths have no version; their name comes from
        # #egg= or `name @ url`, and is None when they name no project.
        parsed = None if line.startswith("-") else parse_requirement(line)
        if parsed is None or re.match(r"[a-z+]+://|\.{0,2}/", line):
            rows.append({"name": _reference_name(line), "version": None,
                         "requirement": line, "file": path})
            continue
        rows.append({"name": parsed[0], "version": parsed[1], "requirement": line,
                     "file": path})
    return rows


def _toml(read_file, path):
    text = read_file(path)
    if text is None:
        return None
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"invalid {path}: {exc}") from exc


def _poetry_version(value):
    version = value.get("version") if isinstance(value, dict) else value
    match = _POETRY_EXACT.match(version.strip()) if isinstance(version, str) else None
    return match.group(1) if match else None


def _declarations(read_file, extra_requirements=(), requirement_paths=None):
    """Every declared requirement: rows with name, version, test_only, requirement, file.

    `version` is the exact pin when the declaration has one. Requirements
    files are included, so this is also the input for the no-lockfile case.
    """
    rows = []

    def add(name, version, test_only, requirement, path):
        rows.append({"name": canonical(name), "version": version, "test_only": test_only,
                     "requirement": requirement, "file": path})

    pyproject = _toml(read_file, "pyproject.toml") or {}
    project = pyproject.get("project") if isinstance(pyproject.get("project"), dict) else {}
    for item in project.get("dependencies") or []:
        parsed = parse_requirement(item) if isinstance(item, str) else None
        if parsed:
            add(parsed[0], parsed[1], False, item, "pyproject.toml")
    for group, items in (project.get("optional-dependencies") or {}).items():
        for item in items if isinstance(items, list) else []:
            parsed = parse_requirement(item) if isinstance(item, str) else None
            if parsed:
                add(parsed[0], parsed[1], bool(_DEV_GROUP.search(group)), item, "pyproject.toml")
    groups = pyproject.get("dependency-groups") or {}
    dev_lists = [items for items in groups.values() if isinstance(items, list)]
    uv = (pyproject.get("tool") or {}).get("uv") or {}
    dev_lists.append(uv.get("dev-dependencies") or [])
    for items in dev_lists:
        for item in items:
            parsed = parse_requirement(item) if isinstance(item, str) else None
            if parsed:
                add(parsed[0], parsed[1], True, item, "pyproject.toml")
    poetry = (pyproject.get("tool") or {}).get("poetry") or {}
    poetry_sections = [(poetry.get("dependencies") or {}, False),
                       (poetry.get("dev-dependencies") or {}, True)]
    for group, section in (poetry.get("group") or {}).items():
        if isinstance(section, dict):
            poetry_sections.append((section.get("dependencies") or {}, group != "main"))
    for section, test_only in poetry_sections:
        for name, value in section.items() if isinstance(section, dict) else []:
            if name.lower() != "python":
                add(name, _poetry_version(value), test_only, f"{name} = {json.dumps(value)}",
                    "pyproject.toml")
    pipfile = _toml(read_file, "Pipfile") or {}
    for key, test_only in (("packages", False), ("dev-packages", True)):
        for name, value in (pipfile.get(key) or {}).items():
            version = value.get("version") if isinstance(value, dict) else value
            exact = _EXACT.match(version.strip()) if isinstance(version, str) else None
            add(name, exact.group(1) if exact else None, test_only,
                f"{name} = {json.dumps(value)}", "Pipfile")
    seen = set()
    listed = REQUIREMENTS_FILES if requirement_paths is None else requirement_paths
    for path in (*listed, *extra_requirements):
        for row in _requirements(read_file, path, seen):
            rows.append({**row, "test_only": _is_dev_file(row["file"])})
    return rows


def _uv_lock(data):
    packages, gaps = [], []
    for row in data.get("package") or []:
        source = row.get("source") or {}
        if source.get("editable") or source.get("virtual"):
            continue  # the project itself
        if source.get("directory") or source.get("path"):
            gaps.append(f"local package {row.get('name', '?')} in uv.lock")
            continue
        packages.append((row.get("name"), row.get("version"), None))
    return packages, gaps


def _poetry_lock(data):
    packages, gaps = [], []
    for row in data.get("package") or []:
        if (row.get("source") or {}).get("type") in ("directory", "file"):
            gaps.append(f"local package {row.get('name', '?')} in poetry.lock")
            continue
        category = row.get("category")
        packages.append((row.get("name"), row.get("version"),
                         None if category is None else category == "dev"))
    return packages, gaps


def _pipfile_lock(data):
    packages, gaps, sections = [], [], {}
    for key in ("default", "develop"):
        for name, value in (data.get(key) or {}).items():
            exact = _EXACT.match(str((value or {}).get("version", "")).strip())
            if not exact:
                gaps.append(f"no pinned version for {name} in Pipfile.lock")
                continue
            sections.setdefault((name, exact.group(1)), set()).add(key)
    for (name, version), keys in sections.items():
        packages.append((name, version, keys == {"develop"}))
    return packages, gaps


def _parse_lockfile(path, text):
    try:
        data = json.loads(text) if path == "Pipfile.lock" else tomllib.loads(text)
    except (ValueError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"invalid {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"invalid {path}")
    return {"uv.lock": _uv_lock, "poetry.lock": _poetry_lock,
            "Pipfile.lock": _pipfile_lock}[path](data)


def python_inventory(read_file, list_files=None):
    """The raw Python inventory: resolved modules, unpinned requirements and gaps.

    `list_files(directory)` lists repository files at the same commit; with it
    every root requirements*.txt is read, without it a fixed list of names.
    """
    declared = _declarations(read_file, requirement_paths=requirements_files(list_files))
    # Declared name -> test_only; a product declaration wins over a dev one.
    declared_test_only = {}
    for row in declared:
        declared_test_only[row["name"]] = declared_test_only.get(row["name"], True) and row["test_only"]
    declared_in = sorted({row["file"] for row in declared})
    modules, gaps, unpinned = [], [], []
    source = next((path for path in LOCKFILES if read_file(path) is not None), None)
    if source:
        packages, gaps = _parse_lockfile(source, read_file(source))
        for name, version, dev in packages:
            if not isinstance(name, str) or not isinstance(version, str) or not version:
                gaps.append(f"unresolved package {name or '?'} in {source}")
                continue
            name = canonical(name)
            modules.append({"name": name, "version": version, "indirect": name not in declared_test_only,
                            "test_only": declared_test_only.get(name, bool(dev))})
        if not declared:
            gaps.append(f"no declared requirements beside {source}; direct dependencies unknown")
        resolved = True
    else:
        requirements = [row for row in declared if row["file"] not in DECLARATION_FILES]
        files = sorted({row["file"] for row in requirements})
        # A fully pinned requirements file is a resolved version source; other
        # declarations (pyproject ranges) then only say what is direct.
        candidates = requirements if requirements else declared
        resolved = all(row["version"] for row in candidates)
        if resolved and requirements:
            source = files[0] if len(files) == 1 else ", ".join(files)
        found = {}
        for row in candidates:
            if row["version"]:
                found.setdefault((row["name"], row["version"]), row)
            else:
                unpinned.append({"name": row["name"], "requirement": row["requirement"],
                                 "file": row["file"]})
                gaps.append(f"unpinned requirement {row['requirement']} in {row['file']}")
        for (name, version), row in found.items():
            modules.append({"name": name, "version": version, "indirect": False,
                            "test_only": declared_test_only.get(name, row["test_only"])})
        if not declared:
            if read_file("setup.py") is None:
                raise ValueError("no Python dependency manifest (pyproject.toml, Pipfile, "
                                 "requirements.txt or a lockfile)")
            gaps.append("setup.py dependencies are not read; add a lockfile or requirements file")
            declared_in, resolved = ["setup.py"], False
        if not resolved:
            gaps.append("no lockfile and not every requirement is pinned with ==")
    modules.sort(key=lambda row: (row["name"], row["version"]))
    return {"source": source or "", "resolved": resolved, "modules": modules,
            "unpinned": unpinned, "declared_in": declared_in, "gaps": gaps}


_PYTHON_BOUND = re.compile(r"^(>=|>|~=|\^|~|===?|)\s*(\d+)\.(\d+)(\.\d+|\.\*)?")


def lowest_python(read_file):
    """The lowest Python minor ("3.10") the repository supports, or None when it does not say.

    Read from pyproject's requires-python, then Poetry's python dependency,
    then the Pipfile's [requires]. Within one alternative the highest lower
    bound applies (`>=3.8,>=3.10` is 3.10); across `||` alternatives the
    lowest does (`^3.8 || ^3.10` is 3.8). `>3.9` means 3.10. Malformed files
    raise ValueError.
    """
    try:
        return _lowest_python(read_file)
    except (AttributeError, TypeError) as exc:
        raise ValueError(f"malformed Python version declaration: {exc}") from exc


def _lowest_python(read_file):
    pyproject = _toml(read_file, "pyproject.toml") or {}
    project = pyproject.get("project") if isinstance(pyproject.get("project"), dict) else {}
    poetry = ((pyproject.get("tool") or {}).get("poetry") or {}).get("dependencies") or {}
    requires = (_toml(read_file, "Pipfile") or {}).get("requires") or {}
    for spec in (project.get("requires-python"), poetry.get("python") if isinstance(poetry, dict) else None,
                 requires.get("python_version") if isinstance(requires, dict) else None,
                 requires.get("python_full_version") if isinstance(requires, dict) else None):
        if not isinstance(spec, str):
            continue
        alternatives = []
        for alternative in re.split(r"\|\|?", spec):
            bounds = []
            for clause in alternative.split(","):
                match = _PYTHON_BOUND.match(clause.strip())
                if not match:
                    continue
                operator, major, minor, rest = match.groups()
                major, minor = int(major), int(minor)
                if operator == ">" and rest in (None, ".*"):
                    minor += 1
                bounds.append((major, minor))
            if bounds:
                alternatives.append(max(bounds))
        if alternatives:
            return "%d.%d" % min(alternatives)
    return None


# Every line handed to pip is checked against these, so a lockfile string
# cannot smuggle in an option (-e, --index-url, -r) or a URL through an
# escaped newline. A line that fails rejects the candidate.
_LOCKED_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")
_LOCKED_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+!_-]*")
_MARKER = re.compile(r"[A-Za-z0-9_.'\" <>=!~(),*+-]+")
_HASH = re.compile(r"(sha256|sha384|sha512):[0-9a-f]{64,128}")
_DECLARED = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?(?:\[[A-Za-z0-9._, -]*\])?"
                       r"[A-Za-z0-9.*+!_<>=~, -]*")


def _marker(value, where):
    if value in (None, ""):
        return ""
    # pip reads any token starting with "-" as an option, even inside a marker.
    if not isinstance(value, str) or not _MARKER.fullmatch(value) or re.search(r"(^|\s)-", value):
        raise ValueError(f"unsafe environment marker in {where}: {value!r}")
    return value


def _pin(name, version, marker, hashes, where):
    """One `name==version ; marker --hash=…` line, refused unless every part is plain."""
    name = canonical(name) if isinstance(name, str) else ""
    if not _LOCKED_NAME.fullmatch(name) or not isinstance(version, str) \
            or not _LOCKED_VERSION.fullmatch(version):
        raise ValueError(f"unsafe pin in {where}: {name!r} {version!r}")
    for value in hashes:
        if not isinstance(value, str) or not _HASH.fullmatch(value):
            raise ValueError(f"unsafe hash for {name} in {where}: {value!r}")
    marker = _marker(marker, where)
    return (f"{name}=={version}" + (f" ; {marker}" if marker else ""),
            tuple(sorted(set(hashes))))


def _declared_line(text, where):
    requirement, _, marker = text.partition(";")
    requirement = requirement.strip()
    if not _DECLARED.fullmatch(requirement) or re.search(r"(^|\s)-", requirement):
        raise ValueError(f"unsafe requirement in {where}: {text!r}")
    marker = _marker(marker.strip(), where)
    return requirement + (f" ; {marker}" if marker else "")


def _uv_requirements(data):
    """Pinned rows from uv.lock, each with the markers its dependents give it."""
    packages = [row for row in data.get("package") or [] if isinstance(row, dict)]
    edges = {}
    for row in packages:
        lists = [row.get("dependencies") or []]
        for key in ("optional-dependencies", "dev-dependencies"):
            lists.extend(value for value in (row.get(key) or {}).values() if isinstance(value, list))
        for items in lists:
            for edge in items:
                if isinstance(edge, dict) and isinstance(edge.get("name"), str):
                    key = (canonical(edge["name"]), edge.get("version"))
                    edges.setdefault(key, []).append(edge.get("marker"))
    versions = {}
    for row in packages:
        if isinstance(row.get("name"), str):
            versions.setdefault(canonical(row["name"]), []).append(row)
    rows = []
    for row in packages:
        source = row.get("source") or {}
        if (source.get("editable") or source.get("virtual") or source.get("directory")
                or source.get("path") or not isinstance(row.get("name"), str)):
            continue
        name = canonical(row["name"])
        markers = edges.get((name, row.get("version")), []) + edges.get((name, None), [])
        conditions = []
        if markers and all(markers):
            conditions.append(" or ".join(f"({_marker(marker, 'uv.lock')})"
                                          for marker in sorted(set(markers))))
        forks = row.get("resolution-markers") or []
        if len(versions[name]) > 1 and forks:
            conditions.append(" or ".join(f"({_marker(marker, 'uv.lock')})" for marker in forks))
        conditions = list(dict.fromkeys(conditions))
        marker = conditions[0] if len(conditions) == 1 else " and ".join(
            f"({condition})" for condition in conditions)
        files = [row.get("sdist") or {}, *(row.get("wheels") or [])]
        hashes = [item["hash"] for item in files if isinstance(item, dict) and item.get("hash")]
        rows.append(_pin(name, row.get("version"), marker, hashes, "uv.lock"))
    return rows


def _poetry_requirements(data):
    legacy = (data.get("metadata") or {}).get("files") or {}
    rows = []
    for row in data.get("package") or []:
        if (row.get("source") or {}).get("type") in ("directory", "file", "git", "url"):
            continue
        files = row.get("files") or legacy.get(row.get("name")) or []
        hashes = [item["hash"] for item in files if isinstance(item, dict) and item.get("hash")]
        rows.append(_pin(row.get("name"), row.get("version"), row.get("markers"), hashes,
                         "poetry.lock"))
    return rows


def _pipfile_requirements(data):
    rows = []
    for key in ("default", "develop"):
        for name, value in (data.get(key) or {}).items():
            value = value if isinstance(value, dict) else {}
            if value.get("path") or value.get("file") or value.get("git") or value.get("editable"):
                continue
            exact = _EXACT.match(str(value.get("version", "")).strip())
            if not exact:
                continue
            rows.append(_pin(name, exact.group(1), value.get("markers"), value.get("hashes") or [],
                             "Pipfile.lock"))
    return rows


def wheelhouse_requirements(read_file, list_files=None):
    """(requirement lines to prefetch, whether they are a complete pinned set).

    A lockfile gives every package pinned, with its environment markers, so
    the prefetch needs no resolver (`--no-deps`). Hashes are kept only when
    every pin has them, since pip checks all or none. Without a lockfile the
    declared requirements are fetched with their dependencies. Local,
    editable and URL requirements are left out: they are in the checkout or
    not fetchable. Raises ValueError for any line that is not plain.
    """
    try:
        return _wheelhouse_requirements(read_file, list_files)
    except (AttributeError, TypeError, KeyError) as exc:
        # A lockfile or pyproject of the wrong shape (a list where a table belongs).
        raise ValueError(f"malformed Python dependency files: {exc}") from exc


def _wheelhouse_requirements(read_file, list_files):
    source = next((path for path in LOCKFILES if read_file(path) is not None), None)
    if source:
        text = read_file(source)
        try:
            data = json.loads(text) if source == "Pipfile.lock" else tomllib.loads(text)
        except (ValueError, tomllib.TOMLDecodeError) as exc:
            raise ValueError(f"invalid {source}: {exc}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("package", []), list):
            raise ValueError(f"invalid {source}")
        rows = {"uv.lock": _uv_requirements, "poetry.lock": _poetry_requirements,
                "Pipfile.lock": _pipfile_requirements}[source](data)
        hashed = bool(rows) and all(hashes for _, hashes in rows)
        lines = {line + ("".join(f" --hash={value}" for value in hashes) if hashed else "")
                 for line, hashes in rows}
        return sorted(lines), True
    declared = _declarations(read_file, requirement_paths=requirements_files(list_files))
    requirements = [row for row in declared if row["file"] not in DECLARATION_FILES]
    lines = []
    for row in requirements or declared:
        text = row["requirement"]
        if not row["name"] or text.startswith("-") or re.search(r"[a-z+]+://|@|^\.{0,2}/", text):
            continue
        if row["file"] in DECLARATION_FILES and " = " in text:
            # Poetry or Pipfile tables: only an exact pin carries over.
            text = row["name"] + (f"=={row['version']}" if row["version"] else "")
        lines.append(_declared_line(text, row["file"]))
    return sorted(set(lines)), False


_IMPORT = re.compile(r"^\s*(?:from\s+([A-Za-z_][\w.]*)\s+import|import\s+([\w., ]+))", re.M)


def _imports(source):
    """Top-level module names a Python file imports."""
    names = set()
    try:
        tree = ast.parse(source or "")
    except SyntaxError:
        for match in _IMPORT.finditer(source or ""):
            text = match.group(1) or match.group(2)
            names.update(part.strip().split(".")[0] for part in text.split(","))
        return {name for name in names if name}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module.split(".")[0])
    return names


def _is_test_file(path):
    name = posixpath.basename(path)
    return (name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py"
            or "tests" in path.split("/")[:-1])


def _module_key(name):
    return re.sub(r"[-_.]+", "_", name).lower()


class PythonEcosystem:
    name = "python"
    osv_ecosystem = "PyPI"
    # Part of every advisory's issue identity; it need not exist (see manifests).
    manifest = "pyproject.toml"
    # Files whose inventory includes transitive packages.
    lockfiles = LOCKFILES
    # Any of these makes a commit assessable.
    manifests = (*LOCKFILES, *DECLARATION_FILES, *REQUIREMENTS_FILES, "setup.py")
    # Root file names that also make a commit assessable when a listing is available.
    manifest_patterns = REQUIREMENTS_GLOBS
    dependency_paths = (*LOCKFILES, *DECLARATION_FILES, *REQUIREMENTS_GLOBS,
                        "test_*.py", "*/test_*.py", "*_test.py", "conftest.py",
                        "*/conftest.py", "tests/*", "*/tests/*")
    # No scanner: advisory issues say reachability is unknown.
    reachability_tool = None

    def inventory(self, read_file, list_files=None):
        raw = python_inventory(read_file, list_files)
        components = [Component(name=row["name"], version=row["version"],
                                direct=not row["indirect"], test_only=row["test_only"])
                      for row in raw["modules"]]
        return Inventory(components=components, gaps=list(raw["gaps"]), raw=raw)

    def lockfile_gap(self, inventory):
        """One missing_lockfile UpkeepFinding when the raw inventory has no resolved versions."""
        from .maintenance_upkeep import MISSING_LOCKFILE, UpkeepFinding
        if not isinstance(inventory, dict) or inventory.get("resolved") is not False:
            return []
        declared = [name for name in inventory.get("declared_in") or [] if isinstance(name, str)]
        unpinned = [row.get("requirement") for row in inventory.get("unpinned") or []
                    if isinstance(row, dict) and isinstance(row.get("requirement"), str)]
        evidence = {"declared_in": declared, "unpinned": unpinned[:50],
                    "pinned": [f"{row['name']}=={row['version']}"
                               for row in inventory.get("modules") or []
                               if isinstance(row, dict) and row.get("name")][:50]}
        # A constant component keeps one issue identity when declaring files change.
        return [UpkeepFinding(MISSING_LOCKFILE, self.name, "python dependencies",
                              "unpinned", evidence, "Python dependency inventory")]

    def retirement(self, read_file, inventory=None, fetch=None):
        """UpkeepFindings for yanked versions and inactive projects in use, from PyPI.

        A yanked version in use is end of support, for any resolved module (as a
        retracted Go version is). A project whose latest metadata says
        `Development Status :: 7 - Inactive` retires the whole project, so it is
        an owner decision, but only for direct dependencies (indirect ones are
        logged when their release says so). PyPI not answering for a module is a
        gap that blocks the period; a module PyPI does not know (a private index)
        is a note.
        """
        from .maintenance_upkeep import END_OF_SUPPORT, OWNER_DECISION, UpkeepFinding, UpkeepGap
        if fetch is None:
            from .maintenance import public_json
            fetch = public_json
        rows, answers, missing = [], {}, set()

        def info(url, name):
            try:
                # A lockfile can pin one project at several versions: fetch each URL once.
                if url not in answers:
                    try:
                        answers[url] = fetch(url)
                    except Exception as exc:  # noqa: BLE001 - re-raised below, per module
                        answers[url] = exc
                data = answers[url]
                if isinstance(data, Exception):
                    raise data
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    rows.append(UpkeepGap(f"{name} is not on PyPI: {url}", blocks_period=False))
                    missing.add(url)
                else:
                    rows.append(UpkeepGap(f"PyPI did not answer for {name}: HTTP {exc.code}"))
                return None
            except Exception as exc:  # noqa: BLE001 - one module must not hide the others
                rows.append(UpkeepGap(f"PyPI did not answer for {name}: {exc}"))
                return None
            if not isinstance(data, dict) or not isinstance(data.get("info"), dict):
                rows.append(UpkeepGap(f"PyPI gave no project info for {name}"))
                return None
            return data["info"]

        modules = [row for row in (inventory or {}).get("modules") or []
                   if isinstance(row, dict) and isinstance(row.get("name"), str) and row["name"]
                   and isinstance(row.get("version"), str) and row["version"]]
        for row in modules:
            name, version = row["name"], row["version"]
            quoted = urllib.parse.quote(name, safe="")
            release_url = f"{PYPI}/{quoted}/{urllib.parse.quote(version, safe='')}/json"
            release = info(release_url, f"{name} {version}")
            if release is not None and release.get("yanked") is True:
                reason = release.get("yanked_reason")
                rows.append(UpkeepFinding(
                    END_OF_SUPPORT, self.name, name, version,
                    {"yanked": True, "yanked_reason": reason if isinstance(reason, str) else ""},
                    "PyPI JSON API"))
            if release_url in missing:
                continue  # one note per module; the project page would 404 too
            if row.get("indirect"):
                # The owner cannot swap a dependency's dependency: logged, never filed.
                # Only the release already fetched is read; no extra request per module.
                if INACTIVE in ((release or {}).get("classifiers") or []):
                    log.info("inactive indirect Python module %s %s not filed", name, version)
                continue
            project = info(f"{PYPI}/{quoted}/json", name)
            classifiers = (project or {}).get("classifiers")
            if isinstance(classifiers, list) and INACTIVE in classifiers:
                rows.append(UpkeepFinding(
                    OWNER_DECISION, self.name, name, version,
                    {"classifier": INACTIVE, "latest_version": str(project.get("version") or ""),
                     "project": f"https://pypi.org/project/{quoted}/"},
                    "PyPI JSON API"))
        return rows

    def is_prerelease(self, version):
        """PEP 440 is_prerelease (a pre or dev release), None when not a PEP 440 version."""
        match = _PEP440.fullmatch((version or "").strip())
        return None if match is None else bool(match.group("pre") or match.group("dev"))

    def direct_requirements(self, read_file):
        """Every declared requirement's canonical name (test-only ones included)."""
        return {row["name"] for row in _declarations(read_file) if row["name"]}

    def dependency_growth(self, read_before, read_after, changed):
        """Compare declared requirements before and after the candidate.

        Every new declared name is a direct requirement, so it is always
        reported. It is test-only when changed test files import it and no
        changed non-test .py file does; an import matches a distribution when
        their names agree after folding case and `-`/`.` to `_` (so a
        distribution whose import name differs, like PyYAML, is not matched).
        Lockfile-only additions are transitive and not reported. A pinned
        requirements file lists transitive pins too, so a fix that must add a
        new pin there is refused as growth and needs a human.
        """
        extra = tuple(name for name in changed if re.fullmatch(r"(?:.*/)?requirements[^/]*\.txt", name)
                      and name not in REQUIREMENTS_FILES)
        # A reference that names no project is still growth, under its own text.
        before = {row["name"] or row["requirement"] for row in _declarations(read_before, extra)}
        after = {row["name"] or row["requirement"] for row in _declarations(read_after, extra)}
        new = sorted(after - before)
        if not new:
            return []
        tests, sources = set(), set()
        for name in changed:
            if name.endswith(".py"):
                imports = {_module_key(item) for item in _imports(read_after(name))}
                (tests if _is_test_file(name) else sources).update(imports)
        return [DependencyGrowth(module, _module_key(module) in tests
                                 and _module_key(module) not in sources, True)
                for module in new]

    def reachability(self, workspace):
        return {}


ECOSYSTEMS[PythonEcosystem.name] = PythonEcosystem()
