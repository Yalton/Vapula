"""Run tickets: what verifies, what is refused, and that nothing secret leaks into a message."""

from __future__ import annotations

import ast
import base64
import hashlib
import hmac
import sys
from pathlib import Path

import pytest

from vapula_runner import ticket

SECRET = "0123456789abcdef0123456789abcdef"
NOW = 1_800_000_000


REQUEST = b'{"command":["pytest","-q"],"image":"run-python"}'


def signed(run_id="run-a", client="alice", expires=NOW + 300, secret=SECRET, request=None) -> str:
    return ticket.sign(secret, run_id, client, expires, request)


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def mac(version: str, *fields: str, secret=SECRET) -> str:
    """The MAC as the README words it, written out here apart from the module."""
    message = b"\0".join([b"vapula-run-ticket", version.encode(), *(field.encode() for field in fields)])
    return b64(hmac.new(secret.encode(), message, hashlib.sha256).digest())


def refused(text, run_id="run-a", now=NOW, secret=SECRET, **options) -> str:
    with pytest.raises(ticket.TicketError) as caught:
        ticket.verify(secret, text, run_id, now=now, **options)
    # Neither the ticket nor the secret is ever part of the message.
    assert secret not in str(caught.value)
    assert not isinstance(text, str) or len(text) < 8 or text not in str(caught.value)
    return caught.value.reason


def test_a_ticket_verifies_for_its_run_and_names_its_client():
    assert ticket.verify(SECRET, signed(), "run-a", now=NOW) == ticket.Ticket("run-a", "alice", NOW + 300)


def test_the_text_is_safe_in_a_header_and_does_not_hold_the_secret():
    text = signed(client="worker/7:x")
    assert set(text) <= set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")
    assert text.startswith(f"v2.{NOW + 300}.") and SECRET not in text
    assert ticket.verify(SECRET, text, "run-a", now=NOW).client == "worker/7:x"


def test_a_ticket_for_one_run_is_refused_for_another():
    assert refused(signed(run_id="run-a"), run_id="run-b") == ticket.BAD_SIGNATURE


def test_a_ticket_signed_with_another_secret_is_refused():
    assert refused(signed(secret="z" * 32)) == ticket.BAD_SIGNATURE


def test_expiry_is_enforced_to_the_second():
    assert ticket.verify(SECRET, signed(), "run-a", now=NOW + 299.9)
    assert refused(signed(), now=NOW + 300) == ticket.EXPIRED
    assert refused(signed(), now=NOW + 10_000) == ticket.EXPIRED


def test_a_ticket_that_lasts_too_long_is_refused():
    assert refused(signed(expires=NOW + 601)) == ticket.TOO_FAR_AHEAD
    assert ticket.verify(SECRET, signed(expires=NOW + 601), "run-a", now=NOW, max_lifetime=3600)


def test_only_a_genuine_ticket_learns_that_it_expired():
    text = signed(expires=NOW - 5)
    forged = text[:-2] + ("AA" if not text.endswith("AA") else "BB")
    assert refused(forged) == ticket.BAD_SIGNATURE


@pytest.mark.parametrize("change", [
    lambda parts: [parts[0], str(int(parts[1]) + 60), *parts[2:]],              # a later expiry
    lambda parts: [*parts[:2], ticket._encode("mallory"), *parts[3:]],          # another client
    lambda parts: [*parts[:3], ticket.request_digest(b"{}"), parts[4]],         # another request
    lambda parts: [*parts[:3], "-", parts[4]],                                  # no request
    lambda parts: [*parts[:4], parts[4][:-1]],                                  # a shorter signature
    lambda parts: [*parts[:4], ""],
    lambda parts: [*parts[:4], parts[4] + "é"],
])
@pytest.mark.parametrize("request_bytes", [None, REQUEST])
def test_any_change_to_a_ticket_breaks_its_signature(change, request_bytes):
    parts = signed(request=request_bytes).split(".")
    changed = change(parts)
    if changed != parts:        # "no request" is no change to a ticket that has none
        assert refused(".".join(changed)) == ticket.BAD_SIGNATURE


# - the run request a ticket was signed for

def test_the_text_and_the_mac_are_the_ones_the_readme_describes():
    digest = b64(hashlib.sha256(REQUEST).digest())
    assert ticket.request_digest(REQUEST) == digest and len(digest) == 43
    expires = str(NOW + 300)
    assert signed(request=REQUEST) == f"v2.{expires}.{b64(b'alice')}.{digest}." + mac("v2", "run-a", "alice", expires,
                                                                                    digest)
    assert signed() == f"v2.{expires}.{b64(b'alice')}.-." + mac("v2", "run-a", "alice", expires, "-")


def test_a_ticket_starts_only_the_request_it_was_signed_for():
    found = ticket.verify(SECRET, signed(request=REQUEST), "run-a", now=NOW)
    assert found == ticket.Ticket("run-a", "alice", NOW + 300, ticket.request_digest(REQUEST))
    ticket.check_request(found, REQUEST)
    ticket.check_request(found, bytearray(REQUEST))
    for other in (REQUEST + b" ", REQUEST[:-1], REQUEST.replace(b"run-python", b"run-dotnet8"), b"", b"{}"):
        with pytest.raises(ticket.TicketError) as caught:
            ticket.check_request(found, other)
        assert caught.value.reason == ticket.OTHER_REQUEST
        # The refusal names neither the digest it wanted nor the one it got.
        assert found.request not in str(caught.value) and ticket.request_digest(other) not in str(caught.value)


def test_a_ticket_signed_without_a_request_cannot_start_a_run():
    found = ticket.verify(SECRET, signed(), "run-a", now=NOW)
    assert found.request == ""
    for sent in (REQUEST, b"", b"-"):
        with pytest.raises(ticket.TicketError) as caught:
            ticket.check_request(found, sent)
        assert caught.value.reason == ticket.NOT_FOR_START


def test_the_request_is_compared_in_constant_time(monkeypatch):
    found = ticket.verify(SECRET, signed(request=REQUEST), "run-a", now=NOW)
    seen = []
    real = hmac.compare_digest
    monkeypatch.setattr(ticket.hmac, "compare_digest", lambda a, b: seen.append((a, b)) or real(a, b))
    ticket.check_request(found, REQUEST)
    with pytest.raises(ticket.TicketError):
        ticket.check_request(found, b"{}")
    assert len(seen) == 2


def test_a_v1_ticket_is_refused_and_its_mac_is_never_a_v2_mac():
    expires = str(NOW + 300)
    old = mac("v1", "run-a", "alice", expires)
    assert refused(f"v1.{expires}.{b64(b'alice')}.{old}") == ticket.MALFORMED
    # Nor does the old MAC pass when the ticket is dressed as the new format.
    assert refused(f"v2.{expires}.{b64(b'alice')}.-.{old}") == ticket.BAD_SIGNATURE
    assert refused(f"v2.{expires}.{b64(b'alice')}.{ticket.request_digest(REQUEST)}.{old}") == ticket.BAD_SIGNATURE
    # A v2 MAC under a v1 label is no ticket either.
    assert refused(".".join(["v1", *signed().split(".")[1:]])) == ticket.MALFORMED


@pytest.mark.parametrize("request_fields, encoded", [
    ({"command": ["true"]}, b'{"command":["true"]}'),
    # Keys in order of their code points, at every depth; no white space.
    ({"timeout": 60, "image": "i", "command": ["a b", ""], "caches": {"nuget": "/home/worker/n", "a.b": "/home/worker/a"}},
     b'{"caches":{"a.b":"/home/worker/a","nuget":"/home/worker/n"},"command":["a b",""],"image":"i","timeout":60}'),
    ({"b": 1, "B": 2, "a": 3, "\u00e9": 4, "Z": 5, "\U0001f600": 6, "\uffff": 7},
     '{"B":2,"Z":5,"a":3,"b":1,"\u00e9":4,"\uffff":7,"\U0001f600":6}'.encode()),
    # A whole float is the whole number; other floats are the shortest text that reads back the same.
    ({"cpus": 4.0, "timeout": 2.5}, b'{"cpus":4,"timeout":2.5}'),
    ({"cpus": 4, "timeout": 0.1}, b'{"cpus":4,"timeout":0.1}'),
    ({"n": [0.0, -0.0, -3.0, 1e15, 2.0 ** 53 - 1, 2.0 ** 53, 1e22, 1e-7, 1.5e300, 10 ** 30]},
     b'{"n":[0,0,-3,1000000000000000,9007199254740991,9007199254740992.0,1e+22,1e-07,1.5e+300,'
     b'1000000000000000000000000000000]}'),
    # true and false are not 1 and 0; null is written.
    ({"detach": True, "x": False, "y": None, "z": 1}, b'{"detach":true,"x":false,"y":null,"z":1}'),
    # Only the escapes JSON requires; everything else is itself, in UTF-8.
    ({"command": ["\u00e9\u4e2d\U0001f600", "a\"b\\c/d", "\n\r\t\b\f\x00\x1f\x7f", "<>&'\u2028"]},
     '{"command":["\u00e9\u4e2d\U0001f600","a\\"b\\\\c/d","\\n\\r\\t\\b\\f\\u0000\\u001f\x7f","<>&\'\u2028"]}'.encode()),
    # Nothing is filled in and nothing is dropped: a default written out is another request.
    ({"command": ["true"], "detach": False, "network": "default", "outputs": [], "caches": {}, "workdir": ""},
     b'{"caches":{},"command":["true"],"detach":false,"network":"default","outputs":[],"workdir":""}'),
    ({"command": ("a", "b")}, b'{"command":["a","b"]}'),
])
def test_the_canonical_request_is_one_sequence_of_bytes(request_fields, encoded):
    assert ticket.canonical_request(request_fields) == encoded
    # The order the object was built in does not matter.
    assert ticket.canonical_request(dict(reversed(list(request_fields.items())))) == encoded


@pytest.mark.parametrize("request_fields", [
    None, [], "text", b"{}", {"command": [float("nan")]}, {"timeout": float("inf")}, {"timeout": float("-inf")},
    {1: "a"}, {None: "a"}, {"a": {True: 1}}, {"command": [b"bytes"]}, {"command": {"a", "b"}}, {"x": object()},
    {"command": ["\ud800"]}, {"\udfff": 1},
])
def test_what_has_no_canonical_encoding_is_refused(request_fields):
    with pytest.raises(ValueError):
        ticket.canonical_request(request_fields)


def test_a_request_nested_too_deep_has_no_canonical_encoding():
    nested = deep = {}
    for _ in range(15):
        deep["a"] = deep = {}
    assert ticket.canonical_request(nested).count(b"{") == 16
    deep["a"] = []
    with pytest.raises(ValueError):
        ticket.canonical_request(nested)


@pytest.mark.parametrize("bad", ["text", 7, {"command": ["true"]}])
def test_only_bytes_are_signed_or_checked_as_a_request(bad):
    with pytest.raises(ValueError):
        signed(request=bad)


@pytest.mark.parametrize("text", [
    "", "v2", "v2.1.2", "v3.1800000300.YWxpY2U.-.x", "v1.1800000300.YWxpY2U.x", "v2.1800000300.YWxpY2U.x",
    "v2.01800000300.YWxpY2U.-.x", "v2.-5.YWxpY2U.-.x",
    "v2.1800000300.YWxpY2U=.-.x", "v2.1800000300.!!!.-.x", "v2.1800000300..-.x", "v2.1800000300.YWxpY2U.-.x.y",
    "v2.1800000300.YSBi.-.x",       # a client name with a space
    "v2.1800000300.YWxpY2U..x", "v2.1800000300.YWxpY2U.--.x",                  # a request field that is neither
    "v2.1800000300.YWxpY2U." + "A" * 42 + ".x", "v2.1800000300.YWxpY2U." + "A" * 44 + ".x",
    "v2.1800000300.YWxpY2U." + "A" * 42 + "=.x", "v2.1800000300.YWxpY2U." + "A" * 42 + "é.x",
    "v2." + "9" * 600 + ".YWxpY2U.-.x", None, 7, b"v2.1.a.-.b",
])
def test_a_malformed_ticket_is_refused(text):
    assert refused(text) == ticket.MALFORMED


def test_a_malformed_run_id_is_refused_before_anything_is_compared():
    assert refused(signed(), run_id="Run A") == ticket.MALFORMED


def test_the_signature_is_compared_in_constant_time(monkeypatch):
    seen = []
    real = hmac.compare_digest
    monkeypatch.setattr(ticket.hmac, "compare_digest", lambda a, b: seen.append((a, b)) or real(a, b))
    ticket.verify(SECRET, signed(), "run-a", now=NOW)
    assert refused(signed(run_id="run-b")) == ticket.BAD_SIGNATURE
    assert len(seen) == 2


@pytest.mark.parametrize("secret", ["short", "x" * 31, "x" * 257, "has space " + "x" * 30, "tab\t" + "x" * 30,
                                    "é" * 40, None, b"x" * 40])
def test_a_secret_must_be_32_to_256_printable_characters(secret):
    for call in (lambda: ticket.check_secret(secret), lambda: ticket.sign(secret, "run-a", "alice", NOW),
                 lambda: ticket.verify(secret, "v2.1.a.-.b", "run-a")):
        with pytest.raises(ValueError) as caught:
            call()
        assert not isinstance(caught.value, ticket.TicketError)
        assert not isinstance(secret, str) or len(secret) < 8 or secret not in str(caught.value)
    assert ticket.check_secret("x" * 32) and ticket.check_secret("~" * 256)


@pytest.mark.parametrize("fields", [
    dict(run_id="Run"), dict(run_id=""), dict(run_id="a\nb"), dict(client=""), dict(client="a b"),
    dict(client="x" * 129), dict(client="a\nb"), dict(expires=0), dict(expires=-1), dict(expires=1.5),
    dict(expires=True), dict(expires="1800000300"),
])
def test_sign_refuses_what_could_not_be_verified(fields):
    with pytest.raises(ValueError):
        signed(**fields)


def test_the_module_stands_alone_for_the_controller():
    """The controller imports this file by itself: standard library only, nothing from the runner."""
    tree = ast.parse(Path(ticket.__file__).read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {name.name.split(".")[0] for name in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "a relative import ties the module to the runner"
            imported.add(node.module.split(".")[0])
    assert imported <= {"__future__", "base64", "binascii", "hashlib", "hmac", "json", "re", "time", "typing"}


def test_the_file_loads_by_path_without_the_package(tmp_path):
    import subprocess
    code = ("import importlib.util, sys; spec = importlib.util.spec_from_file_location('t', sys.argv[1]); "
            "t = importlib.util.module_from_spec(spec); spec.loader.exec_module(t); "
            "sent = t.canonical_request({'command': ['true'], 'cpus': 2.0}); "
            "x = t.sign('k' * 32, 'r1', 'c', 2000000000, sent); "
            "found = t.verify('k' * 32, x, 'r1', now=1999999900); t.check_request(found, sent); "
            "print(found.client, 'vapula_runner' in sys.modules)")
    done = subprocess.run([sys.executable, "-I", "-c", code, ticket.__file__], capture_output=True, text=True,
                          cwd=tmp_path, timeout=30)
    assert done.stdout.split() == ["c", "False"], done.stderr
