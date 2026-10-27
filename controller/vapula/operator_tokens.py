"""Owner-only Gitea token rotation; values never enter a settings GET reply."""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path

from vapula import bootstrap


class TokenError(ValueError):
    pass


class TokenConflict(RuntimeError):
    pass


def version(path: Path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError as exc:
        raise TokenError(f"cannot read token file: {exc}") from exc


def status(paths: dict[str, Path]):
    return {kind: {"configured": Path(path).is_file(),
                   "version": version(path) if Path(path).is_file() else None}
            for kind, path in paths.items()}


def rotate(path: Path, expected: str, token: str, gitea_url: str):
    path = Path(path)
    if (not isinstance(token, str) or not token or len(token) > 1024 or token != token.strip()
            or any(ord(char) < 33 or ord(char) == 127 for char in token)):
        raise TokenError("token must be 1-1024 printable characters without spaces")
    if version(path) != expected:
        raise TokenConflict("Gitea token changed elsewhere; reload and reapply")
    try:
        login = bootstrap.check_gitea(gitea_url, token)
    except (SystemExit, ValueError) as exc:
        # A network exception can include the Authorization header, so do not
        # reflect the upstream exception into a browser response.
        raise TokenError("Gitea did not accept the token; check its access and the Gitea URL") from None
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(token + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        if version(path) != expected:
            raise TokenConflict("Gitea token changed elsewhere; reload and reapply")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return {"configured": True, "version": version(path), "login": login,
            "pending_restart": True}
