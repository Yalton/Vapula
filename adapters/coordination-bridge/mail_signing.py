"""Ed25519 standing orders for Vapula mail, verified on the recipient's host."""

import argparse
import base64
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import bridge


MAX_AGE = 24 * 60 * 60
ROLES = ("orchestrator", "desk")
KEY_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
NONCE = re.compile(r"[0-9a-f]{32}")
METADATA_FIELDS = {"keyId", "signature", "sentAt", "nonce"}
TRUST_FILE = "~/.config/vapula/trusted-signers.json"


def canonical(sender, recipient, sent_at, body, nonce, key_id):
    return json.dumps(
        ["vapula-mail-ed25519-v1", sender, recipient, sent_at, body, nonce, key_id],
        separators=(",", ":"), ensure_ascii=True,
    ).encode("ascii")


def mailbox_recipient(agent_id, repository):
    """Canonical recipient address for mail held in an offline agent's repository mailbox."""
    if isinstance(agent_id, str) and agent_id and isinstance(repository, str) and repository:
        return f"p:{agent_id}:{repository}"
    return None


def recipient_identities(state):
    """All local recipient addresses this session legitimately receives mail under."""
    if not isinstance(state, dict):
        return ()
    identities = []
    session_id = state.get("sessionId")
    if isinstance(session_id, str) and session_id:
        identities.append(session_id)
    mailbox = mailbox_recipient(state.get("agentId"), state.get("repository"))
    if mailbox:
        identities.append(mailbox)
    return tuple(identities)


def configured_signer():
    """Read signing credentials only from the sending process's environment."""
    path = os.environ.get("VAPULA_MAIL_SIGNING_KEY_FILE")
    key_id = os.environ.get("VAPULA_MAIL_SIGNING_KEY_ID")
    if not path and not key_id:
        return None
    if not path or not key_id or not KEY_ID.fullmatch(key_id):
        raise ValueError("set the mail signing key file and a valid signing key id")
    try:
        from cryptography.exceptions import UnsupportedAlgorithm
        from cryptography.hazmat.primitives.serialization import load_pem_private_key
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    except ImportError:
        raise ValueError("Ed25519 signing dependency unavailable") from None

    try:
        key = load_pem_private_key(Path(path).expanduser().read_bytes(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError("wrong key type")
    except (UnsupportedAlgorithm, OSError, ValueError, TypeError, RuntimeError):
        raise ValueError("could not load the Ed25519 mail signing key") from None

    def sign(sender, recipient, body):
        sent_at, nonce = int(time.time()), secrets.token_hex(16)
        signature = key.sign(canonical(sender, recipient, sent_at, body, nonce, key_id))
        return {"keyId": key_id, "sentAt": sent_at, "nonce": nonce,
                "signature": base64.b64encode(signature).decode("ascii")}

    return sign


class DeliveryNonces:
    """Check and collect signed nonces under the recipient's delivery lock."""

    def __init__(self, path):
        self.path = path
        self.pending = {}

    def check(self, nonce, expires_at, now):
        if nonce in self.pending:
            raise ValueError("signature nonce already used")
        try:
            with closing(sqlite3.connect(self.path, timeout=0.25)) as db, db:
                db.execute("CREATE TABLE IF NOT EXISTS nonces "
                           "(nonce TEXT PRIMARY KEY, expires_at INTEGER NOT NULL)")
                db.execute("DELETE FROM nonces WHERE expires_at < ?", (now,))
                used = db.execute("SELECT 1 FROM nonces WHERE nonce = ?", (nonce,)).fetchone()
        except sqlite3.Error:
            raise ValueError("signature replay protection unavailable") from None
        if used:
            raise ValueError("signature nonce already used")
        self.pending[nonce] = expires_at

    def reserve(self, log):
        """Persist the signed nonces after the caller has delivered the batch."""
        if self.pending:
            try:
                with closing(sqlite3.connect(self.path, timeout=0.25)) as db, db:
                    db.executemany("INSERT OR IGNORE INTO nonces VALUES (?, ?)", self.pending.items())
            except sqlite3.Error:
                log("could not record delivered mail nonces: signature replay protection unavailable")


def verify(message, recipient, *, now):
    """Return the locally configured (role, key id), or raise a safe reason for downgrade."""
    metadata = message["metadata"]
    sender = message.get("from")
    sender = sender.get("sessionId") if isinstance(sender, dict) else None
    if isinstance(recipient, str):
        recipients = (recipient,) if recipient else ()
    elif isinstance(recipient, (tuple, list, set, frozenset)):
        recipients = tuple(r for r in recipient if isinstance(r, str) and r)
    else:
        recipients = ()
    if (not isinstance(sender, str) or not sender or not recipients
            or not isinstance(metadata, dict) or set(metadata) != METADATA_FIELDS):
        raise ValueError("invalid signature metadata")
    key_id, signature = metadata["keyId"], metadata["signature"]
    sent_at, nonce = metadata["sentAt"], metadata["nonce"]
    if (not isinstance(key_id, str) or not KEY_ID.fullmatch(key_id)
            or not isinstance(nonce, str) or not NONCE.fullmatch(nonce)
            or type(sent_at) is not int or not isinstance(signature, str) or len(signature) != 88):
        raise ValueError("invalid signature metadata")
    if sent_at < now - MAX_AGE:
        raise ValueError("signature expired")
    if sent_at > now + 60:
        raise ValueError("signature timestamp is in the future")
    try:
        config = Path(bridge.client_setting("VAPULA_MAIL_TRUSTED_SIGNERS", TRUST_FILE)).expanduser()
        check_private(config)
        entries = json.loads(config.read_text(encoding="utf-8"))
    except FileNotFoundError:
        entries = {}
    except (OSError, ValueError, RuntimeError, RecursionError):
        raise ValueError("trusted signers configuration unavailable") from None
    if not isinstance(entries, dict):
        raise ValueError("invalid trusted signers configuration")
    if key_id not in entries:
        raise ValueError("unknown signing key")
    entry = entries[key_id]
    if not isinstance(entry, dict) or entry.get("role") not in ROLES:
        raise ValueError("invalid trusted signer entry")

    try:
        from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError:
        raise ValueError("Ed25519 verification dependency unavailable") from None
    try:
        public_key = Ed25519PublicKey.from_public_bytes(base64.b64decode(entry["publicKey"], validate=True))
        sig_bytes = base64.b64decode(signature, validate=True)
    except (UnsupportedAlgorithm, KeyError, ValueError, TypeError):
        raise ValueError("signature verification failed") from None
    for candidate in recipients:
        try:
            public_key.verify(sig_bytes, canonical(sender, candidate, sent_at, message["body"], nonce, key_id))
            return entry["role"], key_id
        except InvalidSignature:
            continue
    raise ValueError("signature verification failed") from None


def check_private(path):
    """Refuse a trust file another local user could change: it decides who speaks for the owner."""
    for target in (path, path.parent):
        info = target.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError(f"{target.name or target} must be owned by you and not group or world writable")


def main():
    parser = argparse.ArgumentParser(description="Generate an Ed25519 key for signed Vapula mail")
    parser.add_argument("key_id")
    parser.add_argument("role", choices=ROLES)
    parser.add_argument("private_key_file", type=Path)
    args = parser.parse_args()
    if not KEY_ID.fullmatch(args.key_id):
        parser.error("invalid signing key id")
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    path = args.private_key_file.expanduser()
    with open(path, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as stream:
        stream.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    print(json.dumps({args.key_id: {"role": args.role, "publicKey": base64.b64encode(public).decode("ascii")}},
                     indent=2))


if __name__ == "__main__":
    main()
