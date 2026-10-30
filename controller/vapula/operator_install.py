"""Host install values edited in the UI and kept across later deploys.

After the first UI save, a marker tells deploy.sh to use the host copy of
install.env as its source. FLEET_HOST remains a deploy-machine choice.
"""

from __future__ import annotations

import hashlib
import fcntl
import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from fleet import install_config

KEYS = tuple(key for key in install_config.KEYS if key not in install_config.DEPLOY_ONLY)


class OperatorInstallError(ValueError):
    pass


class OperatorInstallConflict(RuntimeError):
    pass


def marker(path: Path) -> Path:
    return Path(path).with_name("install-ui-managed")


def pending(path: Path) -> Path:
    return Path(path).with_name("install.env.pending")


def applied(path: Path) -> Path:
    return Path(path).with_name("install.env.applied")


@contextmanager
def _locked(path: Path):
    lock = path.with_name("install-ui.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a+b") as handle:
        os.fchmod(handle.fileno(), 0o600)
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _write(path: Path, content: bytes):
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _read(path: Path):
    try:
        data = Path(path).read_bytes()
    except OSError as exc:
        raise OperatorInstallError(f"cannot read host install values: {exc}") from exc
    values = {}
    try:
        lines = data.decode().splitlines()
    except UnicodeDecodeError as exc:
        raise OperatorInstallError("host install values are not UTF-8") from exc
    for line in lines:
        key, sep, value = line.partition("=")
        if sep and key in KEYS:
            values[key] = value
    if set(values) != set(KEYS):
        raise OperatorInstallError("host install values are incomplete; run a guarded deploy first")
    return values, hashlib.sha256(data).hexdigest()


def view(path: Path, *, active=None):
    path = Path(path)
    staged = pending(path)
    values, version = _read(staged if staged.exists() else path)
    active = os.environ if active is None else active
    return {"values": values, "version": version,
            "pending_deploy": staged.exists() or any(active.get(key) != value for key, value in values.items()),
            "fields": {key: install_config.KEYS[key][1] for key in KEYS}}


def save(path: Path, values: dict, version: str, *, addresses=None, home=None):
    path = Path(path)
    if not isinstance(values, dict) or set(values) != set(KEYS) or not all(
            isinstance(value, str) for value in values.values()):
        raise OperatorInstallError("install values must contain every host setting")
    path.parent.mkdir(parents=True, exist_ok=True)
    with _locked(path):
        staged = pending(path)
        previous, current = _read(staged if staged.exists() else path)
        if current != version:
            raise OperatorInstallConflict("host install values changed elsewhere; reload and reapply")
        try:
            # Deploy-only keys are the deploying machine's, never the host's.
            merged = install_config.resolve({**values, **{key: "" for key in install_config.DEPLOY_ONLY},
                                             "FLEET_HOST": install_config.PLACEHOLDER_HOST},
                                            complete=True)
            rendered = install_config.render(install_config.host_env(merged))
            problems = (install_config.check_host(install_config.host_env(merged), addresses=addresses, home=home)
                        if any(values[key] != previous[key] for key in ("FLEET_DOCKER_HOST_IP", "BEADS_SERVER_HOST"))
                        else [])
        except (install_config.InstallConfigError, OSError) as exc:
            raise OperatorInstallError(str(exc)) from exc
        if problems:
            raise OperatorInstallError("; ".join(problems))
        if not marker(path).exists():
            _write(marker(path), b"UI-managed host install values\n")
        _write(staged, rendered.encode())
    return view(path)


def promote(path: Path, mode: str, source: str, expected: str, staged_file: Path) -> str:
    """Promote a validated deploy candidate only if the UI source is unchanged."""
    path, staged_file = Path(path), Path(staged_file)
    with _locked(path):
        managed = marker(path).exists()
        if (mode == "yes") != managed:
            raise OperatorInstallConflict("host settings changed during deploy; retry with current values")
        if managed:
            selected = pending(path) if source == "pending" else path
            if source not in {"pending", "active"} or _read(selected)[1] != expected:
                raise OperatorInstallConflict("host settings changed during deploy; retry with current values")
            if not applied(path).exists():
                _write(applied(path), path.read_bytes())
            changed = applied(path).read_bytes() != staged_file.read_bytes()
        else:
            changed = not path.exists() or path.read_bytes() != staged_file.read_bytes()
        os.replace(staged_file, path)
    return "yes" if changed else "no"


def finalize(path: Path, mode: str, source: str, expected: str):
    path = Path(path)
    if mode != "yes":
        return
    with _locked(path):
        # A newer browser save remains pending for the next deploy.
        staged = pending(path)
        if source == "pending" and staged.exists() and _read(staged)[1] == expected:
            staged.unlink()
        _write(applied(path), path.read_bytes())


if __name__ == "__main__":
    try:
        action, path, mode, source, expected, *rest = sys.argv[1:]
        if action == "promote" and len(rest) == 1:
            print(promote(Path(path), mode, source, expected, Path(rest[0])))
        elif action == "finalize" and not rest:
            finalize(Path(path), mode, source, expected)
        else:
            raise OperatorInstallError("invalid install action")
    except (OperatorInstallError, OperatorInstallConflict, OSError) as exc:
        raise SystemExit(str(exc)) from None
