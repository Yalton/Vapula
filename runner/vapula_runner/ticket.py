"""Run tickets: what lets a client talk to a runner's data port about one run.

A ticket is an HMAC-SHA256 over the run id, the client's name, an expiry
time and, for the ticket that starts the run, a SHA-256 of the run request,
keyed with a secret only the signer and that runner hold
(docs/compute-offload.md, "Shape" and "Runner"). The controller's router
signs tickets with `sign`; the runner checks them with `verify` and, before
it starts a run, `check_request`.

This module is shared with the controller, so it imports nothing but the
standard library and nothing else from the runner. It works on Python 3.9.
It also holds `slot_key`, the one other thing both sides must compute alike.

The text of a ticket (ASCII letters, digits, `.`, `-` and `_` only):

    v2.<expires>.<client>.<request>.<mac>

    expires   whole seconds since the Unix epoch, decimal, no leading zero
    client    the client's name, UTF-8, base64url without padding
    request   SHA-256 of the run request, base64url without padding (43
              characters), or `-` for a ticket that cannot start a run
    mac       HMAC-SHA256, base64url without padding, keyed with the secret
              (its UTF-8 bytes), over the bytes
                  "vapula-run-ticket" NUL "v2" NUL <run id> NUL <client> NUL <expires> NUL <request>
              with <request> as it is written in the ticket

The run id is not in the text: it is in the address the ticket is presented
at, and a ticket presented for any other run id does not verify.

The run request is hashed as the bytes that travel: what the `Vapula-Run`
header holds once its base64url is decoded. The runner hashes what it
received and never encodes a request again, so the only two parties that
must agree on an encoding are the signer and the sender. They agree by both
using `canonical_request`, which runner/README.md ("The canonical run
request") defines; bin/vapula repeats it.

Format v1 (no request field) is refused: its MAC was made over "v1" and can
never be a v2 MAC.

A ticket is a bearer credential until it expires. Never log one, and never
put the secret or a ticket into an error message; nothing here does.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import time
from typing import NamedTuple, Optional

VERSION = "v2"
DEFAULT_LIFETIME = 300      # seconds a signer should give a ticket: "a few minutes"
MAX_LIFETIME = 600          # a ticket that expires further ahead than this is refused
MAX_LENGTH = 768            # characters in a ticket's text
MAX_CLIENT_LENGTH = 128
MAX_REPO_LENGTH = 200

# The controller's rule for ComputeRunner.ticket_secret (controller/vapula/config.py, SECRET).
_SECRET = re.compile(r"[!-~]{32,256}")
# The runner's rule for a run id (execute.py), repeated because this module stands alone.
_RUN_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
_CLIENT = re.compile(r"[!-~]{1,%d}" % MAX_CLIENT_LENGTH)
_EXPIRES = re.compile(r"[1-9][0-9]{0,11}")
_DIGEST = re.compile(r"[A-Za-z0-9_-]{43}")       # SHA-256, base64url without padding
_NO_REQUEST = "-"
_CONTEXT = b"vapula-run-ticket"
_MAX_REQUEST_DEPTH = 16     # lists and objects inside one another in a run request
_EXACT_FLOAT = 2 ** 53      # below this every whole float is one whole number

# Why a ticket was refused; safe to log and to tell the caller.
MALFORMED, BAD_SIGNATURE, EXPIRED, TOO_FAR_AHEAD = "malformed", "bad signature", "expired", "expires too far ahead"
NOT_FOR_START = "not signed to start a run"
OTHER_REQUEST = "signed for another run request"


class TicketError(ValueError):
    """A ticket was refused, or could not be signed. `reason` is one of the constants above."""

    def __init__(self, reason: str):
        super().__init__(f"ticket refused: {reason}")
        self.reason = reason


class Ticket(NamedTuple):
    run_id: str
    client: str
    expires: int
    request: str = ""       # the request field of a ticket that can start a run, else ""
    repo: str = ""          # optional repository hint signed by the router for cache scoping


def cache_scope(repo: str) -> str:
    """16 hex digits scoping a cache volume to *repo*."""
    return hashlib.sha256(repo.encode("utf-8")).hexdigest()[:16]


def slot_key(client: str, repo: str, tree: str) -> str:
    """What names one working tree's warm slot (docs/compute-offload.md, "Warm build
    directories"): 32 hex digits (128 bits) of a hash over the client's name (from the ticket) and the
    repository and tree of the request's `warm` object. The runner names the slot's volume with
    it and lists it in its heartbeats; the controller's router computes it for the run it signs,
    to prefer a host that holds the slot. Both use this one function."""
    return hashlib.sha256(json.dumps([client, repo, tree], separators=(",", ":")).encode()).hexdigest()[:32]


def check_secret(secret: object) -> bytes:
    """The key bytes for *secret*, or ValueError if it is not 32 to 256 printable ASCII characters.

    The message never contains the secret.
    """
    if not isinstance(secret, str) or not _SECRET.fullmatch(secret):
        raise ValueError("ticket secret must be 32 to 256 printable ASCII characters without spaces")
    return secret.encode("ascii")


def _plain(value: object, depth: int) -> object:
    """*value* as canonical_request writes it: checked, and whole floats as whole numbers."""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("a run request cannot hold a number that is not finite")
        return int(value) if value == int(value) and abs(value) < _EXACT_FLOAT else value
    if depth >= _MAX_REQUEST_DEPTH:
        raise ValueError("a run request cannot be nested that deep")
    if isinstance(value, (list, tuple)):
        return [_plain(item, depth + 1) for item in value]
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise ValueError("the keys of a run request must be strings")
        return {key: _plain(item, depth + 1) for key, item in value.items()}
    raise ValueError("a run request holds only objects, lists, strings, numbers, true, false and null")


def canonical_request(request: dict) -> bytes:
    """The one encoding of a run request: the bytes a client sends and a signer hashes.

    runner/README.md, "The canonical run request", is the definition: JSON in
    UTF-8 with no white space, object keys in order of their code points,
    only the escapes JSON requires, and a float that is a whole number below
    2**53 written as that whole number. Nothing is added or left out: a key
    that is absent and a key that holds the runner's default are two
    requests. Raises ValueError for what cannot be encoded.
    """
    if not isinstance(request, dict):
        raise ValueError("a run request must be an object")
    try:
        text = json.dumps(_plain(request, 0), sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                          allow_nan=False)
        return text.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("a run request must be valid Unicode") from None


def request_digest(request: bytes) -> str:
    """The request field of a ticket for the run request with exactly these bytes."""
    if not isinstance(request, (bytes, bytearray)):
        raise ValueError("a run request is hashed as the bytes that are sent")
    return base64.urlsafe_b64encode(hashlib.sha256(request).digest()).rstrip(b"=").decode()


def _mac(key: bytes, run_id: str, client: str, expires: int, request: str, repo: str = "") -> str:
    parts = [_CONTEXT, VERSION.encode(), run_id.encode(), client.encode(), str(expires).encode(),
             request.encode()]
    if repo:
        parts.append(repo.encode("utf-8"))
    message = b"\0".join(parts)
    digest = hmac.new(key, message, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _encode(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).rstrip(b"=").decode()


def sign(secret: str, run_id: str, client: str, expires: int, request: Optional[bytes] = None,
         *, repo: str = "") -> str:
    """A ticket letting *client* use run *run_id* until *expires* (seconds since the epoch).

    *request* is the run request exactly as it will be sent, the bytes of
    `canonical_request`: the ticket then starts that run with that request
    and no other. Without it the ticket cannot start a run; it reads the
    run's status and outputs and cancels it, which is all a ticket issued
    again for a run already started needs to do.

    Raises ValueError for a secret, run id, client name, expiry or request
    that cannot be signed. Signers should use `time.time() + DEFAULT_LIFETIME`.
    """
    key = check_secret(secret)
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        raise ValueError("run id must be lower-case letters, digits and dashes")
    if not isinstance(client, str) or not _CLIENT.fullmatch(client):
        raise ValueError("client name must be 1 to %d printable ASCII characters without spaces" % MAX_CLIENT_LENGTH)
    if not isinstance(repo, str) or len(repo) > MAX_REPO_LENGTH:
        raise ValueError("repo must be a string of at most %d characters" % MAX_REPO_LENGTH)
    if isinstance(expires, bool) or not isinstance(expires, int) or not _EXPIRES.fullmatch(str(expires)):
        raise ValueError("expiry must be a positive whole number of seconds since the epoch")
    covered = _NO_REQUEST if request is None else request_digest(request)
    fields = [VERSION, str(expires), _encode(client), covered]
    if repo:
        fields.append(_encode(repo))
    fields.append(_mac(key, run_id, client, expires, covered, repo))
    return ".".join(fields)


def verify(secret: str, ticket: str, run_id: str, *, now: Optional[float] = None,
           max_lifetime: float = MAX_LIFETIME) -> Ticket:
    """Check *ticket* for *run_id* and return what it says, or raise TicketError.

    The signature is compared in constant time and checked before the expiry,
    so only the holder of a genuine ticket learns that it has expired. This
    does not look at a run request: a start also needs `check_request`.
    """
    key = check_secret(secret)
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        raise TicketError(MALFORMED)
    if not isinstance(ticket, str) or len(ticket) > MAX_LENGTH:
        raise TicketError(MALFORMED)
    parts = ticket.split(".")
    if len(parts) not in (5, 6) or parts[0] != VERSION or not _EXPIRES.fullmatch(parts[1]):
        raise TicketError(MALFORMED)
    covered = parts[3]
    if covered != _NO_REQUEST and not _DIGEST.fullmatch(covered):
        raise TicketError(MALFORMED)
    expires = int(parts[1])
    try:
        client = base64.urlsafe_b64decode(parts[2] + "=" * (-len(parts[2]) % 4)).decode("ascii")
    except (binascii.Error, ValueError):
        raise TicketError(MALFORMED) from None
    # One client name has one spelling, so one signature has one ticket text.
    if not _CLIENT.fullmatch(client) or _encode(client) != parts[2]:
        raise TicketError(MALFORMED)
    repo = ""
    if len(parts) == 6:
        try:
            repo = base64.urlsafe_b64decode(parts[4] + "=" * (-len(parts[4]) % 4)).decode("utf-8")
        except (binascii.Error, ValueError):
            raise TicketError(MALFORMED) from None
        if not repo or len(repo) > MAX_REPO_LENGTH or _encode(repo) != parts[4]:
            raise TicketError(MALFORMED)
    expected = _mac(key, run_id, client, expires, covered, repo)
    if not hmac.compare_digest(expected.encode(), parts[-1].encode("utf-8", "replace")):
        raise TicketError(BAD_SIGNATURE)
    moment = time.time() if now is None else now
    if moment >= expires:
        raise TicketError(EXPIRED)
    if expires - moment > max_lifetime:
        raise TicketError(TOO_FAR_AHEAD)
    return Ticket(run_id, client, expires, "" if covered == _NO_REQUEST else covered, repo)


def check_request(found: Ticket, request: bytes) -> None:
    """Raise TicketError unless the verified ticket *found* was signed for exactly the bytes *request*.

    *request* is the run request as it was received. The comparison takes
    constant time, and the message names neither digest.
    """
    if not found.request:
        raise TicketError(NOT_FOR_START)
    if not hmac.compare_digest(found.request.encode(), request_digest(request).encode()):
        raise TicketError(OTHER_REQUEST)
