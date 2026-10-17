"""Per-language maintenance adapters behind one small interface.

The maintenance core (scheduling, issues, deduplication, verification policy)
stays language-neutral. Each ecosystem supplies how its dependencies are
inventoried, which OSV ecosystem names its advisories, how reachable a finding
is, and which files a dependency fix may touch.
"""

from __future__ import annotations

from dataclasses import dataclass, field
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
    manifest: str

    def inventory(self, read_file: ReadFile) -> Inventory: ...

    def dependency_growth(self, read_before: ReadFile, read_after: ReadFile,
                          changed: list[str]) -> list[DependencyGrowth]:
        """Return requirements the candidate added that are direct or test-only.

        Transitive additions that come with a moved version are not reported.
        `changed` lists the repository-relative paths the candidate touched.
        """
        ...

    def reachability(self, workspace: Path) -> dict[tuple[str, str], int]: ...


ECOSYSTEMS: dict[str, Ecosystem] = {}


def get(name):
    """Return the registered adapter, raising KeyError for unknown names."""
    return ECOSYSTEMS[name]


# Adapters register themselves on import.
from . import maintenance_go  # noqa: E402,F401
