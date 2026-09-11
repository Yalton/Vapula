"""Per-project fleet configuration.

Kept in the repository as .fleet.json rather than in a central file on devhost,
so it is versioned alongside the project it describes and a project cannot be
configured for a state of the code it no longer has.
"""

from __future__ import annotations

import json

CONFIG_PATH = ".fleet.json"

DEFAULTS = {
    "integration_branch": "integration",
    "tier": "local",
    "ladder": ["local", "local-coder", "frontier"],
}


def config(repo, fetch):
    """Configuration for *repo*, defaults where it declares nothing.

    A malformed file yields the defaults rather than an exception: a project
    should not be able to take the whole scan down with a stray comma.
    """
    raw = fetch(CONFIG_PATH)
    if not raw:
        return dict(DEFAULTS)
    try:
        declared = json.loads(raw)
    except ValueError:
        print(f"{repo}: {CONFIG_PATH} is not valid JSON; using defaults")
        return dict(DEFAULTS)
    if not isinstance(declared, dict):
        return dict(DEFAULTS)
    merged = dict(DEFAULTS)
    merged.update({k: v for k, v in declared.items() if k in DEFAULTS})
    return merged
