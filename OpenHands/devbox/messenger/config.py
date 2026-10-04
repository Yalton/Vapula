"""Messenger configuration: who the contacts are, where new repositories go, and the owner's login hash. Hand-edited; any invalid field refuses startup."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
from dataclasses import dataclass
from pathlib import Path

TIERS = {"local", "frontier"}
PROVIDERS = {"claude", "codex"}
MODES = {"tickets", "direct"}
REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
ORG = re.compile(r"^[A-Za-z0-9_.-]+$")
SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Contact:
    id: str
    name: str
    tier: str
    provider: str | None
    modes: tuple[str, ...]


@dataclass(frozen=True)
class Config:
    contacts: tuple[Contact, ...]
    repos: tuple[str, ...]
    password_scrypt: str
    max_direct_workers: int
    new_repo_org: str = "fleet"

    def contact(self, contact_id):
        return next((c for c in self.contacts if c.id == contact_id), None)


def default_path() -> Path:
    return Path(os.environ.get("FLEET_MESSENGER_CONFIG")
                or Path.home() / ".config/agent-fleet/messenger.json")


def _contact(raw) -> Contact:
    if not isinstance(raw, dict):
        raise ConfigError("contact must be an object")
    cid, name, tier = raw.get("id"), raw.get("name"), raw.get("tier")
    provider, modes = raw.get("provider"), raw.get("modes")
    if not (isinstance(cid, str) and re.fullmatch(r"[a-z0-9-]+", cid)):
        raise ConfigError(f"bad contact id: {cid!r}")
    if not (isinstance(name, str) and name.strip()):
        raise ConfigError(f"contact {cid}: name required")
    if tier not in TIERS:
        raise ConfigError(f"contact {cid}: unknown tier {tier!r}")
    if provider is not None and (provider not in PROVIDERS or tier != "frontier"):
        raise ConfigError(f"contact {cid}: provider {provider!r} needs tier frontier")
    if (not isinstance(modes, list) or not modes or any(m not in MODES for m in modes)
            or len(set(modes)) != len(modes)):
        raise ConfigError(f"contact {cid}: modes must be a non-empty subset of {sorted(MODES)}")
    return Contact(cid, name.strip(), tier, provider, tuple(modes))


def load(path: Path | None = None) -> Config:
    path = path or default_path()
    try:
        raw = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("config must be an object")
    contacts = tuple(_contact(c) for c in raw.get("contacts") or [])
    if not contacts:
        raise ConfigError("at least one contact is required")
    ids = [c.id for c in contacts]
    if len(set(ids)) != len(ids):
        raise ConfigError("duplicate contact id")
    repos = raw.get("repos", [])
    if not isinstance(repos, list) or any(not isinstance(r, str) or not REPO.match(r) for r in repos):
        raise ConfigError("repos must be a list of owner/name")
    org = raw.get("new_repo_org", "fleet")
    if not isinstance(org, str) or not ORG.match(org):
        raise ConfigError("new_repo_org must be a Gitea org name")
    workers = raw.get("max_direct_workers", 2)
    if not isinstance(workers, int) or isinstance(workers, bool) or workers < 1:
        raise ConfigError("max_direct_workers must be a positive integer")
    stored = raw.get("password_scrypt")
    if not (isinstance(stored, str) and ":" in stored):
        raise ConfigError("password_scrypt missing; run: python3 -m messenger.passwd")
    return Config(contacts, tuple(repos), stored, workers, org)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, **SCRYPT)
    return f"{salt.hex()}:{digest.hex()}"


def check_password(stored: str, password: str) -> bool:
    try:
        salt_hex, digest_hex = stored.split(":", 1)
        expected = bytes.fromhex(digest_hex)
        digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex), **SCRYPT)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest, expected)
