"""Shared helper for the tests that run a real bd."""

from __future__ import annotations

import os
import shutil
from pathlib import Path


def native_bd():
    """The bd binary itself, skipping npm's node launcher when bd on PATH is one.

    The npm package puts bin/bd.js (run by node) on PATH and the native bd beside it. Under memory pressure
    this host's earlyoom (--prefer '^(...|node|...)$') kills node processes first, so a bd call made through
    the launcher can die by SIGTERM after its create has already landed and printed (vap-ydku). Calling the
    native binary also saves a node process per bd call. None when there is no bd on PATH."""
    found = shutil.which("bd")
    if not found:
        return None
    launcher = Path(found).resolve()
    native = launcher.with_name("bd")
    return str(native) if launcher.suffix == ".js" and os.access(native, os.X_OK) else found
