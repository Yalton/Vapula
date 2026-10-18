"""Per-language maintenance adapters behind one small interface.

The maintenance core (scheduling, issues, deduplication, verification policy)
stays language-neutral. Each ecosystem supplies how its dependencies are
inventoried, which OSV ecosystem names its advisories, how reachable a finding
is, and which files a dependency fix may touch.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import fnmatch
from pathlib import Path
from typing import Callable, Optional, Protocol

# read_file(path) returns a repository file's text at the pinned source, or
# None when the file does not exist there.
ReadFile = Callable[[str], Optional[str]]


@dataclass
class Component:
    name: str
    version: str
    direct: bool
    test_only: bool


@dataclass
class Inventory:
    components: list[Component]
    gaps: list[str]
    # The adapter's full inventory record, persisted and shown as scan state.
    # Its "modules" rows carry at least name and version, plus original_name
    # when a replacement hides the advisory-bearing name.
    raw: dict = field(default_factory=dict)


@dataclass
class DependencyGrowth:
    """A requirement a candidate added that the product may not need."""
    module: str
    # True when only test files the candidate added import the module. Such a
    # requirement is never allowed, even for a swap the owner chose.
    test_only: bool
    # True when the manifest requires it directly (not merely transitively).
    direct: bool


class Ecosystem(Protocol):
    name: str
    osv_ecosystem: str
    # Globs, matched against repository-relative paths, that a dependency fix
    # may change besides the controller's own regression manifest.
    dependency_paths: tuple[str, ...]
    # The manifest whose absence makes a starting commit unassessable. It is
    # also part of each finding's issue identity, so it must stay stable.
    # An adapter that accepts several manifests lists them in an optional
    # `manifests` tuple, and root-file globs in an optional `manifest_patterns`;
    # any one of them present makes a commit assessable.
    manifest: str
    # The reachability scanner named in advisory issues (Go: govulncheck), or
    # None when the language has none and reachability is always unknown.
    reachability_tool: Optional[str]

    def inventory(self, read_file: ReadFile,
                  list_files: Optional[Callable[[str], Optional[list]]] = None) -> Inventory:
        """Inventory at one commit. `list_files(directory)` lists repository-relative
        files directly in a directory ("" is the root), or None when it is absent;
        adapters must work without it."""
        ...

    def dependency_growth(self, read_before: ReadFile, read_after: ReadFile,
                          changed: list[str]) -> list[DependencyGrowth]:
        """Return requirements the candidate added that are direct or test-only.

        Transitive additions that come with a moved version are not reported.
        `changed` lists the repository-relative paths the candidate touched.
        """
        ...

    def reachability(self, workspace: Path) -> dict[tuple[str, str], int]: ...


class Reach(int):
    """A reachability level (0 module, 1 package, 2 symbol) that carries its evidence.

    It compares and sorts as the plain integer, so ranking and issue context
    keep working on levels alone. `trace` is a short call path from the
    vulnerable symbol outward; `unlisted_symbols` is True when the advisory
    names no symbols, so every use of the package matches.
    """

    trace: str
    unlisted_symbols: bool

    def __new__(cls, level, trace="", unlisted_symbols=False):
        reach = super().__new__(cls, level)
        reach.trace, reach.unlisted_symbols = trace, unlisted_symbols
        return reach


ECOSYSTEMS: dict[str, Ecosystem] = {}


def get(name):
    """Return the registered adapter, raising KeyError for unknown names."""
    return ECOSYSTEMS[name]


def detect(names):
    """Registered ecosystems, sorted, with a manifest among `names` (root file names)."""
    found = []
    for name, adapter in sorted(ECOSYSTEMS.items()):
        manifests = getattr(adapter, "manifests", (adapter.manifest,))
        patterns = getattr(adapter, "manifest_patterns", ())
        if any(manifest in names for manifest in manifests) or any(
                fnmatch.fnmatchcase(file, pattern) for file in names for pattern in patterns):
            found.append(name)
    return found


# Adapters register themselves on import.
from . import maintenance_go  # noqa: E402,F401
from . import maintenance_python  # noqa: E402,F401
