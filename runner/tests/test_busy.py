"""Busy elsewhere (busy.py, vap-oq6f.54): a lock file another process holds keeps new runs off this
host, and nothing else does.

The other process is a real one that takes the lock with flock, as the tools of the other work on
a pool host do. Nothing here depends on who runs the tests: no case rests on a file's permissions.
"""

from __future__ import annotations

import fcntl
import os
import subprocess
import sys

import pytest

from test_server import config, docker, make_port, port, write_config  # noqa: F401
from vapula_runner import busy
from vapula_runner import server as srv

HOLD = ("import fcntl, sys\n"
        "handle = open(sys.argv[1], 'a')\n"
        "fcntl.flock(handle, fcntl.LOCK_SH if sys.argv[2] == 'shared' else fcntl.LOCK_EX)\n"
        "print('held', flush=True)\n"
        "sys.stdin.read()\n")


class Holder:
    """Another process that holds *path* with flock until `release()`."""

    def __init__(self, path, kind="exclusive"):
        self.process = subprocess.Popen([sys.executable, "-c", HOLD, str(path), kind], stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, text=True)
        assert self.process.stdout.readline().strip() == "held"

    def release(self):
        if self.process.poll() is None:
            self.process.stdin.close()
            self.process.wait(10)
        self.process.stdout.close()


@pytest.fixture
def hold():
    made = []

    def start(path, kind="exclusive"):
        made.append(Holder(path, kind))
        return made[-1]

    yield start
    for holder in made:
        holder.release()


@pytest.fixture
def lock(tmp_path):
    path = tmp_path / "other-work" / "lock"
    path.parent.mkdir()
    path.write_text("")
    return path


# --- the test of one lock file -----------------------------------------------

def test_a_lock_held_by_another_process_is_busy_and_released_is_not(lock, hold):
    assert busy.held(str(lock)) == ""           # it exists all the time; that alone says nothing
    holder = hold(lock)
    why = busy.held(str(lock))
    assert why and str(lock) in why and "holds" in why
    assert busy.reason([str(lock)]) == why
    holder.release()
    assert busy.held(str(lock)) == "" and busy.reason([str(lock)]) == ""


def test_a_missing_lock_file_or_directory_is_not_busy(tmp_path, lock):
    assert busy.held(str(tmp_path / "no-such-directory" / "lock")) == ""
    assert busy.held(str(lock / "below-a-file")) == ""
    assert busy.reason([str(tmp_path / "gone"), str(lock)]) == ""
    assert busy.reason([]) == ""


def test_the_test_takes_no_lock_so_a_tool_that_does_not_wait_never_loses_to_it(lock, monkeypatch):
    # sundering's tools take their lock with `flock -n` and report the box busy when refused: a test
    # that held the file, even shared and for an instant, could make an idle box look busy to them.
    def refuse(*_):
        raise AssertionError("the test must not take a lock")

    monkeypatch.setattr(fcntl, "flock", refuse)
    monkeypatch.setattr(fcntl, "lockf", refuse)
    opened = []
    real = os.open
    monkeypatch.setattr(os, "open", lambda path, *more, **kw: opened.append(path) or real(path, *more, **kw))
    assert busy.held(str(lock)) == ""
    assert str(lock) not in [str(path) for path in opened]


def test_a_lock_held_shared_is_work_too_and_two_tests_never_see_each_other(lock, hold):
    # The test takes nothing, so the heartbeat and a run request, or two runners on one host, cannot
    # see each other; and work that holds the file shared is seen (vap-oq6f.60).
    assert busy.held(str(lock)) == "" and busy.held(str(lock)) == ""
    holder = hold(lock, "shared")
    assert "holds" in busy.held(str(lock))
    holder.release()
    assert busy.held(str(lock)) == ""


def test_a_process_waiting_for_the_lock_is_not_a_holder(lock, hold):
    holder = hold(lock)
    waiter = subprocess.Popen([sys.executable, "-c", HOLD, str(lock), "exclusive"], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True)
    try:
        assert "holds" in busy.held(str(lock))
        waiter.stdin.close()            # it ends as soon as it gets the lock
        holder.release()
        waiter.wait(10)
        assert busy.held(str(lock)) == ""
    finally:
        waiter.kill()
        waiter.stdout.close()


def test_a_lock_on_another_file_with_the_same_number_elsewhere_is_not_this_one(lock, tmp_path, monkeypatch):
    found = os.stat(lock)
    listing = tmp_path / "locks"
    monkeypatch.setattr(busy, "LOCKS", str(listing))
    ours = f"{os.major(found.st_dev):02x}:{os.minor(found.st_dev):02x}:{found.st_ino}"
    other = os.getpid() + 1                 # any process but this one, which may itself be number 1
    listing.write_text(f"1: FLOCK  ADVISORY  WRITE {other} ff:fe:{found.st_ino} 0 EOF\n"
                       f"2: -> FLOCK  ADVISORY  WRITE {other} {ours} 0 EOF\n"
                       f"3: FLOCK  ADVISORY  WRITE {os.getpid()} {ours} 0 EOF\n"
                       "4: nonsense\n")
    assert busy.held(str(lock)) == ""
    listing.write_text(f"1: POSIX  ADVISORY  READ {other} {ours} 0 EOF\n")
    assert "holds" in busy.held(str(lock))


def test_a_list_of_locks_that_cannot_be_read_counts_as_busy(lock, tmp_path, monkeypatch):
    monkeypatch.setattr(busy, "LOCKS", str(tmp_path / "no-such-list"))
    why = busy.held(str(lock))
    assert why and "cannot test" in why


def test_any_one_held_lock_of_several_is_enough_and_is_the_one_named(tmp_path, lock, hold):
    other = tmp_path / "second.lock"
    other.write_text("")
    hold(other)
    why = busy.reason([str(lock), str(other)])
    assert str(other) in why and str(lock) not in why


def test_a_lock_file_that_cannot_be_looked_at_counts_as_busy_and_says_so(tmp_path):
    # Not a matter of permissions (the tests may run as root): a link that leads to itself.
    loop = tmp_path / "loop"
    os.symlink(loop, loop)
    why = busy.held(str(loop))
    assert why and str(loop) in why and "cannot" in why


def test_the_reason_is_one_short_printable_line(tmp_path, hold):
    path = tmp_path / ("long-" * 40 + "\tname")
    path.write_text("")
    hold(path)
    why = busy.reason([str(path)])
    assert why and len(why) <= busy.MAX_REASON and why.isprintable()


# --- the configuration key ---------------------------------------------------

def test_busy_locks_is_read_and_is_empty_unless_set(tmp_path):
    assert list(srv.load_config(write_config(tmp_path)).busy_locks) == []
    found = srv.load_config(write_config(tmp_path, busy_locks=["/home/bench/sundering-eval/lock", "/run/lock/x"]))
    assert list(found.busy_locks) == ["/home/bench/sundering-eval/lock", "/run/lock/x"]


@pytest.mark.parametrize("value", [
    "/one/path", ["relative/lock"], ["~/sundering-eval/lock"], [7], [""], ["/a\x00b"], ["/a\nb"],
    ["/x"] * (busy.MAX_LOCKS + 1), ["/" + "x" * 5000], None])
def test_unusable_busy_locks_are_refused(tmp_path, value):
    with pytest.raises(srv.ConfigError, match="busy_locks"):
        config(tmp_path, busy_locks=value)


# --- the data port -----------------------------------------------------------

def test_a_new_run_is_refused_while_the_lock_is_held_and_taken_when_it_is_released(make_port, docker, lock, hold):
    port = make_port(busy_locks=[str(lock)])
    noticed = []
    port.service.busy_noticed = lambda: noticed.append(True)
    assert port.service.busy_elsewhere() == ""
    holder = hold(lock)
    assert str(lock) in port.service.busy_elsewhere()
    status, data = port.run("r1")
    assert status == 503 and data["reason"] == "host busy" and str(lock) in data["error"]
    assert port.last.getheader("Retry-After")
    assert noticed == [True]                    # the control loop is told, to say so to the controller now
    assert port.service._active == 0 and port.service._records == {}
    assert not list(port.work_root.glob("vrun-*"))
    holder.release()
    assert port.run("r2")[0] == 200
    assert noticed == [True]


def test_a_run_already_going_is_not_touched_and_can_still_be_read_and_cancelled(make_port, docker, lock, hold):
    port = make_port(busy_locks=[str(lock)])
    docker.mode("hang")
    assert port.run("r1", {"detach": True})[0] == 202
    hold(lock)
    assert port.run("r2")[0] == 503
    status, data = port.call("GET", "/v1/runs/r1", ticket=port.ticket("r1"))
    assert status == 200 and data["state"] not in ("failed", "cancelled")
    assert port.call("POST", "/v1/runs/r1/cancel", ticket=port.ticket("r1"))[0] == 202
    port.wait("r1")


def test_a_refusal_for_another_reason_does_not_say_host_busy(make_port, docker):
    port = make_port(max_runs=1)
    docker.mode("hang")
    assert port.run("r1", {"detach": True})[0] == 202
    status, data = port.run("r2")
    assert status == 503 and "reason" not in data
    assert port.call("POST", "/v1/runs/r1/cancel", ticket=port.ticket("r1"))[0] == 202
    port.wait("r1")


def test_without_busy_locks_nothing_is_tested(port, monkeypatch):
    monkeypatch.setattr(busy, "held", lambda path: pytest.fail("no lock file is configured"))
    assert port.service.busy_elsewhere() == ""
    assert port.run("r1")[0] == 200
