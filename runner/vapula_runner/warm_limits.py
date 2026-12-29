"""How large one kept build directory may get (docs/compute-offload.md, "Warm build directories").

Every slot is held to the host's `warm_max_slot_bytes`. A repository may ask for more with
`max_size` under `[warm]` in its run file, and gets it only on a host whose own configuration
names that repository in `warm_repository_max_bytes`, up to the size given there. What a
repository says can therefore never raise its limit; the host's configuration does.

A run that asks for more than this host gives runs cold. It is not given a smaller slot: the
runner stops a run whose slot passes its limit, so a build known to need more would be cut off
part way instead of finishing without a slot.

A larger slot is also refused while the disk could not take it: after the slot, and the slots
runs are writing now, grew to their limits, `warm_large_min_free_bytes` must still be free.
Standard library only.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Mapping, Optional, Tuple

MAX_REPOSITORIES = 64
MAX_NAME = 200


def problem(limits: object, budget: int) -> str:
    """What is wrong with a configured `warm_repository_max_bytes`, or ""."""
    if not isinstance(limits, dict) or len(limits) > MAX_REPOSITORIES:
        return f"warm_repository_max_bytes must map at most {MAX_REPOSITORIES} repository names to bytes"
    for name, most in limits.items():
        if not isinstance(name, str) or not 0 < len(name) <= MAX_NAME or not name.isprintable():
            return f"warm_repository_max_bytes needs printable repository names of at most {MAX_NAME} characters"
        if isinstance(most, bool) or not isinstance(most, int) or most < 1:
            return f"warm_repository_max_bytes: {name} must be a whole number of bytes, at least 1"
        if most > budget:
            return (f"warm_repository_max_bytes: {name} may keep {most} bytes, more than warm_budget_bytes "
                    f"({budget}) lets all slots and caches hold together")
    if len({name.lower() for name in limits}) != len(limits):
        return "warm_repository_max_bytes names a repository twice"
    return ""


def checked(limits: object, budget: int) -> Tuple[bool, str]:
    """(whether a configured `warm_repository_max_bytes` can be used, what is wrong with it)."""
    wrong = problem(limits, budget)
    return not wrong, wrong


@dataclass(frozen=True)
class SlotLimits:
    """One host's limits. *free* gives the bytes free where slots are kept, None when unknown."""
    slot_bytes: int
    repositories: Mapping[str, int] = field(default_factory=dict)
    min_free: int = 0
    free: Callable[[], Optional[int]] = lambda: None

    def allow(self, repo: str, asked: int) -> Tuple[int, str]:
        """(the limit of a slot of *repo*, why a run asking for *asked* bytes gets none or "").
        *repo* is the full name, so two repositories that share a slug share no limit."""
        if asked <= self.slot_bytes:
            return self.slot_bytes, ""
        most = max(self.slot_bytes, next((size for name, size in self.repositories.items()
                                          if name.lower() == repo.lower()), 0))
        if asked > most:
            return 0, (f"the repository asks to keep {asked} bytes and this host lets it keep {most} "
                       "at most")
        return asked, ""

    def short(self, limit: int, holds: int, promised: int) -> str:
        """Why the disk has no room for a slot of up to *limit* bytes that holds *holds* now,
        beside the *promised* bytes the slots in use may still grow by; "" when it has, and for
        a slot within the host's usual limit, which `prune_min_free_bytes` alone guards."""
        if limit <= self.slot_bytes:
            return ""
        free = self.free()
        if free is None:
            return "the free disk space for a larger kept build directory could not be read"
        needed = self.min_free + max(0, limit - holds) + promised
        if free < needed:
            return (f"this host has {free} bytes free, and a kept build directory of up to {limit} "
                    f"bytes needs {needed} to leave its reserve")
        return ""


def of(config, free: Callable[[], Optional[int]]) -> SlotLimits:
    """The limits a runner's configuration (server.Config) sets."""
    return SlotLimits(config.warm_max_slot_bytes, config.warm_repository_max_bytes,
                      config.warm_large_min_free_bytes, free)
