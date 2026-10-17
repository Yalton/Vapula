"""Turn off git auto-maintenance for every test process.

``git commit``/``fetch``/``merge`` start a detached ``git maintenance run
--auto``; with git's geometric strategy it can repack and recreate
``.git/objects`` while a TemporaryDirectory is being deleted (OSError 39,
Directory not empty). Tests that run real git inherit ``maintenance.auto=false``
from the environment instead of each setting it.

Imported by conftest.py (pytest) and test_git_quiet.py (unittest discovery
imports every test module before running any test). It appends to any
GIT_CONFIG_COUNT/KEY_n/VALUE_n already present rather than replacing them.
"""

import os

KEY = "maintenance.auto"


def install() -> None:
    count = int(os.environ.get("GIT_CONFIG_COUNT") or 0)
    for n in range(count):
        if os.environ.get(f"GIT_CONFIG_KEY_{n}") == KEY:
            return
    os.environ[f"GIT_CONFIG_KEY_{count}"] = KEY
    os.environ[f"GIT_CONFIG_VALUE_{count}"] = "false"
    os.environ["GIT_CONFIG_COUNT"] = str(count + 1)


install()
