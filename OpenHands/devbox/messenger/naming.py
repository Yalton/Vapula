"""Names for repositories the messenger creates.

A new repository starts with a provisional name derived from the owner's
instruction. The agent may suggest a better one in `.fleet-repo.json`; that
file is worker-authored, so it is read with a size limit, never followed
through a link, and removed whatever it turns out to be.
"""

from __future__ import annotations

import json
import re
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
    return isinstance(name, str) and bool(NAME.match(name))


def _take(path):
    """Read at most REQUEST_LIMIT bytes from a regular file, then remove the path."""
    if path.is_symlink() or not path.exists():
        path.unlink(missing_ok=True)
        return None
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
        return None
    if not path.is_file():
        path.unlink(missing_ok=True)
        return None
    with path.open("rb") as handle:
        raw = handle.read(REQUEST_LIMIT + 1)
    path.unlink()
    return raw


def read_request(workspace):
    raw = _take(Path(workspace) / REQUEST_FILE)
    if raw is None:
        return None, None, ""
    if len(raw) > REQUEST_LIMIT:
        return None, None, f"{REQUEST_FILE} is larger than {REQUEST_LIMIT} bytes"
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, None, f"{REQUEST_FILE} is not valid JSON"
    if not isinstance(data, dict):
        return None, None, f"{REQUEST_FILE} must be a JSON object"
    name = data.get("name")
    if not valid_name(name):
        return None, None, f"suggested name {str(name)[:60]!r} is not a valid repository name"
    description = data.get("description")
    description = description[:DESCRIPTION_LIMIT] if isinstance(description, str) else None
    return name, description, ""
