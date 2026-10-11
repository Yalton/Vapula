"""Test-only: where a Playwright run keeps its scratch state.

The default is one directory per checkout and port, so worktrees running the suite side
by side never share agents or a database. It stays short on purpose: the backend binds
<root>/broker.sock, and an AF_UNIX path longer than ~108 bytes is refused.
"""
import hashlib, os
from pathlib import Path

DEFAULT_PORT = "8899"


def default_root(port, checkout):
    tag = hashlib.sha256(str(checkout).encode()).hexdigest()[:8]
    return Path(f"/tmp/claude-{os.getuid()}/fm-{port}-{tag}")


def resolve(env, checkout):
    """(root, port) from MESSENGER_UI_TEST_ROOT / MESSENGER_UI_TEST_PORT, else the defaults."""
    port = env.get("MESSENGER_UI_TEST_PORT") or DEFAULT_PORT
    root = env.get("MESSENGER_UI_TEST_ROOT")
    return (Path(root) if root else default_root(port, checkout)), port
