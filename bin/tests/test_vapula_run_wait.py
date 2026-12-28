"""A run waiting on a full runner never reaches it with a ticket that is over (vap-wkme)."""
from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
import json
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1] / "vapula"


def load_cli():
    loader = importlib.machinery.SourceFileLoader("vapula_cli_wait", str(BIN))
    spec = importlib.util.spec_from_loader("vapula_cli_wait", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class Clock:
    """One clock for time.time, time.monotonic and time.sleep."""

    def __init__(self, now=1_000_000.0):
        self.now = now

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class Answer:
    def __init__(self, status, error, retry_after=None):
        self.status, self.reason = status, "refused"
        self.body = json.dumps({"error": error}).encode()
        self.retry_after = retry_after

    def read(self, _limit=-1):
        body, self.body = self.body, b""
        return body

    def getheader(self, name):
        return self.retry_after if name == "Retry-After" else None


class FullRunner:
    """A runner that stays full, and refuses a ticket that is over by its own clock (*ahead* seconds fast)."""

    def __init__(self, cli, clock, expires, ahead=0.0):
        self.runner = cli._Runner("databox", "127.0.0.1", 9, "ticket", expires, "r-1")
        self.clock, self.ahead, self.starts = clock, ahead, []
        self.runner.start = self.start

    def start(self, _request, _snapshot, _size):
        self.starts.append(self.clock.now)
        if self.clock.now + self.ahead >= self.runner.expires:
            return Answer(401, "ticket refused: expired")
        return Answer(503, "the runner is at its limit of 2 runs", retry_after="10")


@pytest.fixture
def cli_and_clock(monkeypatch):
    cli = load_cli()
    clock = Clock()
    monkeypatch.setattr(cli.time, "time", clock.time)
    monkeypatch.setattr(cli.time, "monotonic", clock.time)
    monkeypatch.setattr(cli.time, "sleep", clock.sleep)
    return cli, clock


def attend(cli, clock, full):
    args = argparse.Namespace(wait=1800, detach=False)
    return cli._attend(args, None, full.runner, b"{}", None, 0, None, [], None, clock.now + 1800)


def test_a_ticket_that_would_end_during_the_pause_is_given_back_before_the_pause(cli_and_clock):
    cli, clock = cli_and_clock
    # 12 s of ticket left, and the full runner asks for 10 s between tries: the second try
    # would reach it with a ticket that is over.
    full = FullRunner(cli, clock, expires=int(clock.now) + 12)
    clock.now += 5
    with pytest.raises(cli._HostBusy) as busy:
        attend(cli, clock, full)
    assert busy.value.what == "stayed full"
    assert len(full.starts) == 1


def test_a_ticket_the_runner_calls_over_after_a_wait_is_given_back(cli_and_clock):
    cli, clock = cli_and_clock
    # The runner's clock is 15 s ahead of this machine's: by this machine's clock the ticket
    # has time left, by the runner's it is over at the third try.
    full = FullRunner(cli, clock, expires=int(clock.now) + 60, ahead=15)
    clock.now += 30
    with pytest.raises(cli._HostBusy) as busy:
        attend(cli, clock, full)
    assert busy.value.what == "stayed full"
    assert "expired" in busy.value.reason
    # Full at 45 and 55 s by the runner's clock, over at 65 s: given back at the third try.
    assert len(full.starts) == 3


def test_an_expired_ticket_at_the_first_try_is_still_an_error(cli_and_clock):
    cli, clock = cli_and_clock
    full = FullRunner(cli, clock, expires=int(clock.now) + 60, ahead=120)
    with pytest.raises(cli.RunError) as error:
        attend(cli, clock, full)
    assert "ticket refused: expired" in str(error.value)
