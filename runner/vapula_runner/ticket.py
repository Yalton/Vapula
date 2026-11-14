"""Run tickets: what lets a client talk to a runner's data port about one run.

A ticket is an HMAC-SHA256 over the run id, the client's name and an expiry
time, keyed with a secret only the signer and that runner hold
(docs/compute-offload.md, "Shape" and "Runner"). The controller's router
signs tickets with `sign`; the runner checks them with `verify`.

This module is shared with the controller, so it imports nothing but the
standard library and nothing else from the runner. It works on Python 3.9.

The text of a ticket (ASCII letters, digits, `.`, `-` and `_` only):

    v1.<expires>.<client>.<mac>

    expires   whole seconds since the Unix epoch, decimal, no leading zero
    client    the client's name, UTF-8, base64url without padding
    mac       HMAC-SHA256, base64url without padding, keyed with the secret
              (its UTF-8 bytes), over the bytes
                  "vapula-run-ticket" NUL "v1" NUL <run id> NUL <client> NUL <expires>

The run id is not in the text: it is in the address the ticket is presented
at, and a ticket presented for any other run id does not verify.

A ticket is a bearer credential until it expires. Never log one, and never
put the secret or a ticket into an error message; nothing here does.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import re
import time
from typing import NamedTuple, Optional

VERSION = "v1"
DEFAULT_LIFETIME = 300      # seconds a signer should give a ticket: "a few minutes"
MAX_LIFETIME = 600          # a ticket that expires further ahead than this is refused
MAX_LENGTH = 512            # characters in a ticket's text
MAX_CLIENT_LENGTH = 128

# The controller's rule for ComputeRunner.ticket_secret (controller/vapula/config.py, SECRET).
_SECRET = re.compile(r"[!-~]{32,256}")
# The runner's rule for a run id (execute.py), repeated because this module stands alone.
_RUN_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
_CLIENT = re.compile(r"[!-~]{1,%d}" % MAX_CLIENT_LENGTH)
_EXPIRES = re.compile(r"[1-9][0-9]{0,11}")
_CONTEXT = b"vapula-run-ticket"

# Why a ticket was refused; safe to log and to tell the caller.
MALFORMED, BAD_SIGNATURE, EXPIRED, TOO_FAR_AHEAD = "malformed", "bad signature", "expired", "expires too far ahead"


class TicketError(ValueError):
    """A ticket was refused, or could not be signed. `reason` is one of the constants above."""

    def __init__(self, reason: str):
        super().__init__(f"ticket refused: {reason}")
        self.reason = reason


class Ticket(NamedTuple):
    run_id: str
    client: str
    expires: int


def check_secret(secret: object) -> bytes:
    """The key bytes for *secret*, or ValueError if it is not 32 to 256 printable ASCII characters.

    The message never contains the secret.
    """
    if not isinstance(secret, str) or not _SECRET.fullmatch(secret):
        raise ValueError("ticket secret must be 32 to 256 printable ASCII characters without spaces")
    return secret.encode("ascii")


def _mac(key: bytes, run_id: str, client: str, expires: int) -> str:
    message = b"\0".join([_CONTEXT, VERSION.encode(), run_id.encode(), client.encode(), str(expires).encode()])
    digest = hmac.new(key, message, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _encode(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).rstrip(b"=").decode()


def sign(secret: str, run_id: str, client: str, expires: int) -> str:
    """A ticket letting *client* use run *run_id* until *expires* (seconds since the epoch).

    Raises ValueError for a secret, run id, client name or expiry that cannot
    be signed. Signers should use `time.time() + DEFAULT_LIFETIME`.
    """
    key = check_secret(secret)
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        raise ValueError("run id must be lower-case letters, digits and dashes")
    if not isinstance(client, str) or not _CLIENT.fullmatch(client):
        raise ValueError("client name must be 1 to %d printable ASCII characters without spaces" % MAX_CLIENT_LENGTH)
    if isinstance(expires, bool) or not isinstance(expires, int) or not _EXPIRES.fullmatch(str(expires)):
        raise ValueError("expiry must be a positive whole number of seconds since the epoch")
    return ".".join([VERSION, str(expires), _encode(client), _mac(key, run_id, client, expires)])


def verify(secret: str, ticket: str, run_id: str, *, now: Optional[float] = None,
           max_lifetime: float = MAX_LIFETIME) -> Ticket:
    """Check *ticket* for *run_id* and return what it says, or raise TicketError.

    The signature is compared in constant time and checked before the expiry,
    so only the holder of a genuine ticket learns that it has expired.
    """
    key = check_secret(secret)
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        raise TicketError(MALFORMED)
    if not isinstance(ticket, str) or len(ticket) > MAX_LENGTH:
        raise TicketError(MALFORMED)
    parts = ticket.split(".")
    if len(parts) != 4 or parts[0] != VERSION or not _EXPIRES.fullmatch(parts[1]):
        raise TicketError(MALFORMED)
    expires = int(parts[1])
    try:
        client = base64.urlsafe_b64decode(parts[2] + "=" * (-len(parts[2]) % 4)).decode("ascii")
    except (binascii.Error, ValueError):
        raise TicketError(MALFORMED) from None
    # One client name has one spelling, so one signature has one ticket text.
    if not _CLIENT.fullmatch(client) or _encode(client) != parts[2]:
        raise TicketError(MALFORMED)
    expected = _mac(key, run_id, client, expires)
    if not hmac.compare_digest(expected.encode(), parts[3].encode("utf-8", "replace")):
        raise TicketError(BAD_SIGNATURE)
    moment = time.time() if now is None else now
    if moment >= expires:
        raise TicketError(EXPIRED)
    if expires - moment > max_lifetime:
        raise TicketError(TOO_FAR_AHEAD)
    return Ticket(run_id, client, expires)
