"""Shared helper for the tests that run a real bd."""

from __future__ import annotations

import atexit
import os
import shutil
import subprocess
import tempfile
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


_templates = {}


def init_workspace(path, prefix="t"):
    """Make *path* a git clone holding a fresh, empty bd workspace with *prefix*, as
    `git init` and `bd init --stealth` would, and return it.

    bd init takes 8-10 s while one bd call takes about 1 s, so each process inits one
    template per prefix and copies it. The workspace is embedded Dolt: it holds no server
    port, pid or absolute path, so a copy is its own database and sees no other copy's
    writes (vap-c0yn)."""
    template = _templates.get(prefix)
    if template is None:
        root = tempfile.mkdtemp(prefix="bd-template-")
        atexit.register(shutil.rmtree, root, True)
        template = Path(root, prefix)
        subprocess.run(["git", "init", "-q", str(template)], check=True)
        subprocess.run([native_bd(), "init", "--prefix", prefix, "--non-interactive", "--stealth", "-q"],
                       cwd=template, check=True, capture_output=True, text=True)
        _templates[prefix] = template
    shutil.copytree(template, path, symlinks=True, dirs_exist_ok=True)
    return Path(path)
