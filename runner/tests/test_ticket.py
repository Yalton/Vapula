"""Run tickets: what verifies, what is refused, and that nothing secret leaks into a message."""

from __future__ import annotations

import ast
import hmac
import sys
from pathlib import Path

import pytest

from vapula_runner import ticket

SECRET = "0123456789abcdef0123456789abcdef"
NOW = 1_800_000_000


def signed(run_id="run-a", client="alice", expires=NOW + 300, secret=SECRET) -> str:
    return ticket.sign(secret, run_id, client, expires)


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
    assert text.startswith(f"v1.{NOW + 300}.") and SECRET not in text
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
    lambda parts: [parts[0], str(int(parts[1]) + 60), parts[2], parts[3]],     # a later expiry
    lambda parts: [parts[0], parts[1], ticket._encode("mallory"), parts[3]],    # another client
    lambda parts: [parts[0], parts[1], parts[2], parts[3][:-1]],                # a shorter signature
    lambda parts: [parts[0], parts[1], parts[2], ""],
    lambda parts: [parts[0], parts[1], parts[2], parts[3] + "é"],
])
def test_any_change_to_a_ticket_breaks_its_signature(change):
    assert refused(".".join(change(signed().split(".")))) == ticket.BAD_SIGNATURE


@pytest.mark.parametrize("text", [
    "", "v1", "v1.1.2", "v2.1800000300.YWxpY2U.x", "v1.01800000300.YWxpY2U.x", "v1.-5.YWxpY2U.x",
    "v1.1800000300.YWxpY2U=.x", "v1.1800000300.!!!.x", "v1.1800000300..x", "v1.1800000300.YWxpY2U.x.y",
    "v1.1800000300.YSBi.x",         # a client name with a space
    "v1." + "9" * 600 + ".YWxpY2U.x", None, 7, b"v1.1.a.b",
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
                 lambda: ticket.verify(secret, "v1.1.a.b", "run-a")):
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
    assert imported <= {"__future__", "base64", "binascii", "hashlib", "hmac", "re", "time", "typing"}


def test_the_file_loads_by_path_without_the_package(tmp_path):
    import subprocess
    code = ("import importlib.util, sys; spec = importlib.util.spec_from_file_location('t', sys.argv[1]); "
            "t = importlib.util.module_from_spec(spec); spec.loader.exec_module(t); "
            "x = t.sign('k' * 32, 'r1', 'c', 2000000000); "
            "print(t.verify('k' * 32, x, 'r1', now=1999999900).client, 'vapula_runner' in sys.modules)")
    done = subprocess.run([sys.executable, "-I", "-c", code, ticket.__file__], capture_output=True, text=True,
                          cwd=tmp_path, timeout=30)
    assert done.stdout.split() == ["c", "False"], done.stderr
