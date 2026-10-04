"""Names for repositories the messenger creates.

A new repository starts with a provisional name derived from the owner's
instruction. The agent may suggest a better one in `.fleet-repo.json`; that
file is worker-authored, so it is read with a size limit, never followed
through a link, and removed whatever it turns out to be.
"""

from __future__ import annotations

import json
import os
import re
import stat
import shutil
from pathlib import Path

REQUEST_FILE = ".fleet-repo.json"
REQUEST_LIMIT = 4096
SLUG_LIMIT = 40
DESCRIPTION_LIMIT = 200
NAME = re.compile(r"^[a-z0-9][a-z0-9-]{1,48}[a-z0-9]$")


def provisional_name(instruction, suffix):
    slug = re.sub(r"[^a-z0-9]+", "-", (instruction or "").lower()).strip("-")[:SLUG_LIMIT].strip("-")
    return f"{slug or 'project'}-{suffix}"


def valid_name(name):
    return isinstance(name, str) and bool(NAME.fullmatch(name))


def _take(path):
    """Read at most REQUEST_LIMIT bytes from a regular file, then remove the path."""
    if path.is_symlink() or not path.exists():
        path.unlink(missing_ok=True)
        return None
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
        return None
    # Open with O_NOFOLLOW to prevent symlink races after the above checks
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except (OSError, IOError):
        path.unlink(missing_ok=True)
        return None
    try:
        # Verify it's a regular file
        file_stat = os.fstat(fd)
        if not stat.S_ISREG(file_stat.st_mode):
            return None
        # Read up to REQUEST_LIMIT + 1 bytes
        raw = b""
        while len(raw) < REQUEST_LIMIT + 1:
            chunk = os.read(fd, REQUEST_LIMIT + 1 - len(raw))
            if not chunk:
                break
            raw += chunk
        return raw
    finally:
        os.close(fd)
        path.unlink(missing_ok=True)


def read_request(workspace):
    raw = _take(Path(workspace) / REQUEST_FILE)
    if raw is None:
        return None, None, ""
    if len(raw) > REQUEST_LIMIT:
        return None, None, f"{REQUEST_FILE} is larger than {REQUEST_LIMIT} bytes"
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None, None, f"{REQUEST_FILE} is not valid JSON"
    if not isinstance(data, dict):
        return None, None, f"{REQUEST_FILE} must be a JSON object"
    name = data.get("name")
    description = data.get("description")
    if isinstance(description, str):
        # Strip control characters, keep only printable text
        description = "".join(ch for ch in description if ch.isprintable())
        description = description[:DESCRIPTION_LIMIT]
    else:
        description = None
    if not valid_name(name):
        return None, description, f"suggested name {str(name)[:60]!r} is not a valid repository name"
    return name, description, ""
