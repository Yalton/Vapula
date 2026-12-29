"""Pruning warm slots: what goes, what never does, and what a wrong clock, lost records or a
broken Docker cost.

The unit tests give `Slots` the stand-in for Docker of test_warm.py and two clocks the tests
move; nothing sleeps to let an interval pass. The test at the end makes real volumes: they carry
the instance label of the test's own temporary work root, the test checks first that no volume
has that label, and it counts every other volume of the machine before and after.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_execute import FAKE_DOCKER, IMAGE, needs_run_image
from test_server import SECRET, FakeDocker, Port, config, write_config
from test_warm import Bench, _volumes
from vapula_runner import execute as ex
from vapula_runner import prune
from vapula_runner import server as srv
from vapula_runner import warm

DAY = 86400.0
TWO_WEEKS = 14 * DAY


@pytest.fixture
def bench(tmp_path):
    made = Bench(tmp_path, max_slots=40)
    made.slots.prune(TWO_WEEKS)         # the pass at start-up: from here the clock is watched
    made.later(warm.CLOCK_SETTLE)
    return made


def state(bench) -> dict:
    return json.loads((bench.work_root / "warm" / "state.json").read_text())["slots"]


def unrecorded(bench, name="vrun-warm-fleet-demo-00000000000000aa", **labels) -> str:
    """A volume with this runner's labels that no record knows: what a runner that died between
    making a slot and writing it down leaves, or what is left when the records are lost."""
    bench.docker.volumes[name] = {"vapula.runner": "1", "vapula.runner.kind": "warm",
                                  "vapula.runner.instance": ex.instance_id(bench.work_root), **labels}
    return name


# --- by age --------------------------------------------------------------------

def test_a_slot_unused_for_fifteen_days_goes_and_one_used_thirteen_days_ago_stays(bench):
    assert bench.run(tree="old")["kept"] is True
    bench.later(2 * DAY)
    assert bench.run(tree="new")["kept"] is True
    bench.later(13 * DAY - 10)
    done = bench.slots.prune(TWO_WEEKS)
    assert (done.listed, done.by_age, done.removed, done.failures) == (True, True, [bench.volume("old")], 0)
    assert list(bench.docker.volumes) == [bench.volume("new")] and list(state(bench)) == [bench.volume("new")]
    assert not (bench.work_root / "warm" / f"{bench.volume('old')}.files.json").exists()
    # Exactly at the limit it stays; a moment past it, it goes. Its tree's next run makes a new one.
    bench.later(DAY + 10)
    assert bench.slots.prune(TWO_WEEKS).removed == []
    bench.later(1)
    assert bench.slots.prune(TWO_WEEKS).removed == [bench.volume("new")] and bench.docker.volumes == {}
    assert bench.run(tree="new")["state"] == "new"


def test_a_use_counts_from_the_end_of_the_last_run_that_kept_the_slot(bench):
    bench.run()
    bench.later(13 * DAY)
    assert bench.run()["state"] == "warm"
    bench.later(13 * DAY)
    assert bench.slots.prune(TWO_WEEKS).removed == [] and bench.volume() in bench.docker.volumes


def test_a_slot_a_run_holds_never_goes_whatever_its_age_or_the_budget(tmp_path):
    bench = Bench(tmp_path, max_slots=40, budget_bytes=1)
    bench.slots.prune(TWO_WEEKS)
    bench.later(warm.CLOCK_SETTLE)
    bench.slots.budget_bytes = 1 << 40
    bench.run(tree="held")
    bench.run(tree="free")
    lease, _ = bench.acquire(tree="held")
    bench.later(30 * DAY)
    bench.slots.budget_bytes = 1        # over it, and by age both are due
    done = bench.slots.prune(TWO_WEEKS)
    assert done.removed == [bench.volume("free")] and list(bench.docker.volumes) == [bench.volume("held")]
    assert bench.slots.held() == {bench.volume("held"): lease.run_id}
    bench.slots.budget_bytes = 1 << 40
    assert bench.slots.release(lease, True)["kept"] is True         # and the run that held it keeps it


def test_a_slot_taken_between_the_listing_and_its_turn_is_left(bench):
    bench.run()
    bench.later(20 * DAY)
    listed, taken = bench.slots._listed, []

    def and_then_a_run_takes_it(repo=""):
        found = listed(repo)
        if not repo and not taken:
            taken.append(bench.acquire()[0])        # after the listing, before the pass decides
        return found

    bench.slots._listed = and_then_a_run_takes_it
    assert bench.slots.prune(TWO_WEEKS).removed == [] and taken[0] is not None
    assert bench.docker.removed == [] and bench.slots.release(taken[0], True)["kept"] is True


# --- whose volumes -----------------------------------------------------------------

def test_only_volumes_with_this_runners_instance_and_kind_warm_are_listed_or_removed(bench):
    bench.run()
    mine = bench.volume()
    others = {
        "vrun-warm-fleet-demo-0000000000000001": {"vapula.runner": "1", "vapula.runner.kind": "warm",
                                                  "vapula.runner.instance": "another-runner"},
        "vrun-warm-fleet-demo-0000000000000002": {},
        "vrun-warm-fleet-demo-0000000000000003": {"vapula.runner": "1", "vapula.runner.kind": "warm"},
        "vrun-cache-nuget": {"vapula.runner": "1", "vapula.runner.kind": "cache"},
        # Labelled like a slot of this runner, and not named like one.
        "vrun-cache-pip": {"vapula.runner": "1", "vapula.runner.kind": "warm",
                           "vapula.runner.instance": ex.instance_id(bench.work_root)},
        "somebodys-data": {"vapula.runner": "1", "vapula.runner.kind": "warm",
                           "vapula.runner.instance": ex.instance_id(bench.work_root)},
    }
    bench.docker.volumes.update({name: dict(labels) for name, labels in others.items()})
    # Even with records that name them, as old as can be: the records are not what is trusted.
    path = bench.work_root / "warm" / "state.json"
    found = json.loads(path.read_text())
    for name in others:
        found["slots"][name] = {"repo": "fleet-demo", "bytes": 1 << 40, "last_used": 1.0}
    path.write_text(json.dumps(found))
    bench.restart()
    bench.slots.budget_bytes = 1
    bench.slots.unrecorded_age = 0
    bench.slots.prune(TWO_WEEKS)
    for _ in range(3):
        bench.later(30 * DAY)
        bench.slots.prune(TWO_WEEKS)
    assert bench.docker.removed == [mine] and sorted(bench.docker.volumes) == sorted(others)
    instance = ex.instance_id(bench.work_root)
    for call in bench.docker.calls:
        if call[:2] == ["volume", "ls"]:
            assert [call[at + 1] for at, word in enumerate(call) if word == "--filter"][:3] == [
                "label=vapula.runner=1", "label=vapula.runner.kind=warm", f"label=vapula.runner.instance={instance}"]
        assert call[0] not in ("image", "rmi", "system") or call[:2] == ["image", "inspect"]
        assert "prune" not in call


def test_a_volume_whose_labels_changed_since_the_listing_is_not_removed(bench):
    bench.run()
    bench.later(20 * DAY)
    listed = bench.slots._listed

    def and_then_it_is_somebody_elses(repo=""):
        found = listed(repo)
        bench.docker.volumes[bench.volume()] = {"vapula.runner": "1", "vapula.runner.kind": "warm",
                                                "vapula.runner.instance": "another-runner"}
        return found

    bench.slots._listed = and_then_it_is_somebody_elses
    done = bench.slots.prune(TWO_WEEKS)
    assert done.removed == [] and done.failures == 1 and bench.docker.removed == []


# --- volumes without a record, and records without a volume --------------------------

def test_a_labelled_volume_without_a_record_goes_only_after_it_has_been_seen_for_an_hour(bench):
    name = unrecorded(bench)
    assert bench.slots.prune(TWO_WEEKS).removed == []
    bench.later(warm.UNRECORDED_MIN_AGE - 1)
    assert bench.slots.prune(TWO_WEEKS).removed == [] and name in bench.docker.volumes
    bench.later(1)
    assert bench.slots.prune(TWO_WEEKS).removed == [name] and bench.docker.volumes == {}
    # The wait is counted by the clock that only goes forward: setting the time does not shorten it.
    name = unrecorded(bench)
    bench.slots.prune(TWO_WEEKS)
    bench.now += 10 * 365 * DAY
    assert bench.slots.prune(TWO_WEEKS).removed == [] and name in bench.docker.volumes


def test_a_slot_being_made_while_a_pass_runs_is_not_removed(bench):
    """The volume is there and its record is not yet: the pass that listed it waits for the lock
    `acquire` holds, and then finds the record and the run's hold."""
    bench.slots.unrecorded_age = 0          # without the second line: the lock alone must do
    docker, passes = bench.docker, []
    waited = threading.Event()

    def create_and_let_a_pass_see_it(args, timeout):
        done = docker(args, timeout)
        if args[:2] == ["volume", "create"]:
            passing = threading.Thread(target=lambda: passes.append(bench.slots.prune(TWO_WEEKS)))
            passing.start()
            # The pass has the volume in its listing and cannot go on while the slot is made.
            deadline = time.monotonic() + 10
            while docker.verbs().count("volume ls") < 3 and time.monotonic() < deadline:
                waited.wait(0.01)
            passing.join(0.2)
            assert passing.is_alive() and passes == []
            passes.append(passing)
        return done

    bench.slots._call = create_and_let_a_pass_see_it
    lease, info = bench.acquire()
    passes[0].join(10)
    assert info["state"] == "new" and passes[1].removed == [] and docker.removed == []
    assert bench.volume() in docker.volumes and bench.slots.held() == {bench.volume(): lease.run_id}
    assert bench.slots.release(lease, True)["kept"] is True


def test_a_record_whose_volume_is_gone_is_forgotten(bench):
    bench.run(tree="t1")
    bench.run(tree="t2")
    del bench.docker.volumes[bench.volume("t1")]            # removed by hand
    done = bench.slots.prune(TWO_WEEKS)
    assert (done.forgotten, done.removed) == ([bench.volume("t1")], [])
    assert list(state(bench)) == [bench.volume("t2")]
    assert not (bench.work_root / "warm" / f"{bench.volume('t1')}.files.json").exists()
    assert bench.slots.total_bytes() == 4096


@pytest.mark.parametrize("damage", ["missing", "not json", "half written", "wrong shape", "times that are not times"])
def test_lost_or_damaged_records_never_empty_the_host_in_one_pass(tmp_path, monkeypatch, damage):
    bench = Bench(tmp_path, max_slots=40)
    for index in range(5):
        bench.run(tree=f"t{index}")
    path = bench.work_root / "warm" / "state.json"
    whole = path.read_text()
    if damage == "missing":
        path.unlink()
    elif damage == "not json":
        path.write_text("{not json")
    elif damage == "half written":
        path.write_text(whole[:len(whole) // 2])
    elif damage == "wrong shape":
        path.write_text(json.dumps({"version": 1, "slots": [1, 2, 3]}))
    else:
        found = json.loads(whole)
        for entry, bad in zip(found["slots"].values(), [None, "yesterday", True, float("nan"), float("inf")]):
            entry["last_used"] = bad
        path.write_text(json.dumps(found))
    monkeypatch.setattr(warm, "MAX_PRUNED", 2)
    bench.restart()
    # The pass that first sees them, and every pass of the next hour, removes nothing.
    assert bench.slots.prune(TWO_WEEKS).removed == []
    bench.later(warm.UNRECORDED_MIN_AGE - 1)
    assert bench.slots.prune(TWO_WEEKS).removed == [] and len(bench.docker.volumes) == 5
    # A tree that runs in that hour gets a new slot, as at any run without records (or its own
    # again, where only the time of its last use was unreadable); either way it stays.
    assert bench.run(tree="t3")["state"] == ("warm" if damage == "times that are not times" else "new")
    bench.later(1)
    # Then they go, a few each pass: no run would have used one as it is.
    done = bench.slots.prune(TWO_WEEKS)
    assert len(done.removed) == 2 and done.more and len(bench.docker.volumes) == 3
    bench.slots.prune(TWO_WEEKS)
    assert bench.slots.prune(TWO_WEEKS).removed == [] and list(bench.docker.volumes) == [bench.volume("t3")]


def test_the_records_are_replaced_whole_or_not_at_all(bench, monkeypatch):
    bench.run()
    before = (bench.work_root / "warm" / "state.json").read_text()

    def dies(source, target):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(os, "replace", dies)
    bench.later(60)
    assert bench.run()["kept"] is False             # the list of files could not be kept either
    assert (bench.work_root / "warm" / "state.json").read_text() == before
    json.loads(before)


# --- the clock ---------------------------------------------------------------------

def many(bench, count: int) -> None:
    for index in range(count):
        assert bench.run(tree=f"t{index}")["kept"] is True


def test_the_pass_at_start_up_judges_nothing_by_age(tmp_path):
    bench = Bench(tmp_path)
    bench.run()
    bench.now += 20 * DAY               # the runner was down for three weeks
    bench.restart()
    done = bench.slots.prune(TWO_WEEKS)
    assert (done.removed, done.by_age) == ([], False) and "has not run steadily" in done.why
    bench.later(warm.CLOCK_SETTLE)
    assert bench.slots.prune(TWO_WEEKS).removed == [bench.volume()]


def test_a_clock_years_ahead_at_boot_and_then_corrected_prunes_nothing(tmp_path):
    bench = Bench(tmp_path, max_slots=40)
    many(bench, 5)
    bench.restart()
    bench.now += 10 * 365 * DAY         # the host booted with its clock ten years ahead
    assert bench.slots.prune(TWO_WEEKS).removed == []
    bench.mono += 90
    bench.now += 90 - 10 * 365 * DAY    # the time server put it right
    for _ in range(3):
        bench.later(3600)
        assert bench.slots.prune(TWO_WEEKS).removed == []
    assert len(bench.docker.volumes) == 5


def test_a_clock_set_ahead_while_running_is_not_believed_at_once_and_then_bounded(bench):
    many(bench, 20)
    bench.now += 10 * 365 * DAY         # set ahead by ten years, and it stays so
    done = bench.slots.prune(TWO_WEEKS)
    assert (done.removed, done.by_age) == ([], False) and len(bench.docker.volumes) == 20
    bench.later(warm.CLOCK_SETTLE - 1)
    assert bench.slots.prune(TWO_WEEKS).removed == []
    # A clock that stays wrong is not told from a host that was away: what bounds it is the
    # most one pass removes, oldest first.
    bench.later(1)
    done = bench.slots.prune(TWO_WEEKS)
    assert len(done.removed) == warm.MAX_PRUNED == 16 and done.more
    assert done.removed == [bench.volume(f"t{index}") for index in range(16)]
    assert len(bench.docker.volumes) == 4


def test_a_clock_that_went_back_prunes_nothing_by_age(bench):
    many(bench, 3)
    bench.later(20 * DAY)
    bench.run(tree="latest")
    bench.now -= 365 * DAY              # set back a year; steady again an hour on
    bench.slots.prune(TWO_WEEKS)
    bench.later(3600)
    done = bench.slots.prune(TWO_WEEKS)
    assert (done.removed, done.by_age) == ([], False) and "earlier than the latest use" in done.why
    assert len(bench.docker.volumes) == 4


def test_a_future_dated_slot_stops_blocking_age_pruning_after_a_day(bench, caplog):
    bench.run(tree="old")
    bench.later(TWO_WEEKS + 100)
    bench.run(tree="future")
    # Simulate one slot recorded in the far future (damaged or temporary clock jump).
    with bench.slots._lock:
        slots = bench.slots._slots()
        slots[bench.volume("future")]["last_used"] = bench.now + 30 * DAY
        bench.slots._save()
    done = bench.slots.prune(TWO_WEEKS)
    assert (done.removed, done.by_age) == ([], False) and done.why == warm.CLOCK_BEHIND
    # After CLOCK_BEHIND_RESET on the monotonic clock, the future timestamp is clamped and age pruning resumes.
    bench.later(warm.CLOCK_BEHIND_RESET)
    with caplog.at_level(logging.WARNING, logger="vapula_runner"):
        done = bench.slots.prune(TWO_WEEKS)
    assert done.by_age is True
    assert done.removed == [bench.volume("old")]
    assert any("clamped" in m for m in caplog.messages)


# --- the budget ----------------------------------------------------------------------

def test_a_pass_brings_the_slots_within_the_budget_least_recently_used_first(bench):
    for tree in ("t1", "t2", "t3"):
        bench.docker.kilobytes[bench.volume(tree)] = 3 << 10
        bench.run(tree=tree)
        bench.later(60)
    assert bench.slots.total_bytes() == 9 << 20
    bench.slots.budget_bytes = 4 << 20      # the owner lowered warm_budget_bytes
    done = bench.slots.prune(TWO_WEEKS)
    assert done.removed == [bench.volume("t1"), bench.volume("t2")] and bench.slots.total_bytes() == 3 << 20


# --- a Docker that fails ---------------------------------------------------------------

def test_a_docker_that_does_not_answer_leaves_everything(bench):
    many(bench, 3)
    unrecorded(bench)
    bench.later(30 * DAY)
    before = (dict(bench.docker.volumes), state(bench))
    bench.docker.down = True
    done = bench.slots.prune(TWO_WEEKS)
    assert (done.listed, done.removed, done.forgotten) == (False, [], [])
    bench.docker.down = False
    bench.docker.failing.add("volume ls")
    assert bench.slots.prune(TWO_WEEKS).listed is False
    assert (dict(bench.docker.volumes), state(bench)) == before and bench.docker.removed == []
    # Not even a record is forgotten on the word of a Docker that lists and then does not answer.
    bench.docker.failing = {"volume inspect"}
    del bench.docker.volumes[bench.volume("t0")]
    done = bench.slots.prune(TWO_WEEKS)
    assert done.forgotten == [] and done.removed == [] and bench.volume("t0") in state(bench)


def test_slots_that_cannot_be_removed_do_not_keep_a_pass_from_the_others(bench, caplog):
    many(bench, 6)
    bench.later(30 * DAY)
    stuck = [bench.volume(f"t{number}") for number in range(3)]     # the three longest unused
    bench.docker.stuck |= set(stuck)
    bench.docker.calls.clear()
    with caplog.at_level(logging.WARNING, logger="vapula_runner"):
        done = bench.slots.prune(TWO_WEEKS)
    assert done.removed == [bench.volume(f"t{number}") for number in range(3, 6)] and done.failures == 3
    assert bench.docker.verbs().count("volume rm") == 6 and sorted(bench.docker.volumes) == sorted(stuck)
    # No such slot is used as it is, and the next pass tries it again without waiting two weeks.
    assert all(state(bench)[name]["spoiled"] is True for name in stuck)
    bench.docker.stuck.clear()
    assert bench.acquire(tree="t0")[0].fresh
    assert bench.slots.prune(TWO_WEEKS).removed == stuck[1:]


def test_a_pass_tries_at_most_sixteen_removals_whether_they_work_or_not(bench):
    many(bench, 20)
    bench.later(30 * DAY)
    bench.slots.prune(TWO_WEEKS)        # twenty runs moved the wall clock: it is watched anew from here
    bench.later(warm.CLOCK_SETTLE)
    bench.docker.stuck |= set(bench.docker.volumes)
    bench.docker.calls.clear()
    done = bench.slots.prune(TWO_WEEKS)
    assert (done.removed, done.failures, done.more) == ([], warm.MAX_PRUNED, True)
    assert bench.docker.verbs().count("volume rm") == warm.MAX_PRUNED == 16


def test_a_slot_that_cannot_be_removed_does_not_keep_a_pass_from_the_budget(bench):
    for tree in ("t1", "t2", "t3"):
        bench.docker.kilobytes[bench.volume(tree)] = 3 << 10
        bench.run(tree=tree)
        bench.later(60)
    bench.slots.budget_bytes = 7 << 20
    bench.docker.stuck.add(bench.volume("t1"))      # the least recently used, first in line
    done = bench.slots.prune(TWO_WEEKS)
    assert done.removed == [bench.volume("t2")] and done.failures == 1 and bench.slots.total_bytes() == 6 << 20


def test_a_slot_left_in_use_or_unremoved_goes_in_the_next_pass_not_after_two_weeks(bench):
    many(bench, 3)
    path = bench.work_root / "warm" / "state.json"
    found = json.loads(path.read_text())
    found["slots"][bench.volume("t0")]["busy"] = "r-of-a-dead-runner"
    found["slots"][bench.volume("t1")]["spoiled"] = True
    path.write_text(json.dumps(found))
    slots = bench.restart()
    lease, _ = bench.acquire(tree="t2")             # a live run: its slot says busy too, and is held
    done = slots.prune(TWO_WEEKS)
    assert sorted(done.removed) == sorted([bench.volume("t0"), bench.volume("t1")])
    assert list(bench.docker.volumes) == [bench.volume("t2")]
    bench.slots.release(lease, True)


def test_what_docker_says_reaches_the_log_as_one_bounded_line(bench, caplog):
    bench.run()
    bench.later(30 * DAY)
    docker = bench.docker

    def fails_loudly(args, timeout):
        if args[:2] == ["volume", "rm"]:
            return subprocess.CompletedProcess(args, 1, "", "no\nnew line\x1b[31m " + "x" * 5000)
        return docker(args, timeout)

    bench.slots._call = fails_loudly
    with caplog.at_level(logging.INFO, logger="vapula_runner"):
        bench.slots.prune(TWO_WEEKS)
    lines = [record.getMessage() for record in caplog.records]
    assert any("could not be removed (no?new line?[31m xxx" in line for line in lines)
    assert all(len(line) < 400 and "\n" not in line and "\x1b" not in line for line in lines)


def test_one_pass_at_a_time(bench):
    bench.run()
    bench.later(30 * DAY)
    assert bench.slots._passing.acquire(blocking=False)
    try:
        done = bench.slots.prune(TWO_WEEKS)
    finally:
        bench.slots._passing.release()
    assert (done.listed, done.removed, done.why) == (False, [], "a pass is under way")
    assert bench.docker.removed == []


def test_closing_during_a_pass_stops_it_before_the_next_removal(bench):
    many(bench, 4)
    bench.later(30 * DAY)
    done = bench.slots.prune(TWO_WEEKS, stop=lambda: len(bench.docker.removed) >= 1)
    assert done.removed == [bench.volume("t0")] and len(bench.docker.volumes) == 3
    assert len(bench.slots.prune(TWO_WEEKS).removed) == 3


# --- what the heartbeat is given -----------------------------------------------------

def test_the_bytes_of_all_slots_are_summed_from_the_records_without_waiting_or_asking_docker(bench):
    assert bench.slots.total_bytes() == 0
    for tree, kilobytes in (("t1", 1000), ("t2", 24)):
        bench.docker.kilobytes[bench.volume(tree)] = kilobytes
        bench.run(tree=tree)
    bench.docker.calls.clear()
    assert bench.slots.total_bytes() == 1024 * 1024 and bench.docker.calls == []
    # While a run's start or end holds the lock (across docker calls that may take minutes),
    # the heartbeat gets the sum as of the last change, at once.
    answered = []
    with bench.slots._lock:
        asking = threading.Thread(target=lambda: answered.append(bench.slots.total_bytes()))
        asking.start()
        asking.join(10)
        assert answered == [1024 * 1024]
    # After a restart it is read from the records.
    assert bench.restart().total_bytes() == 1024 * 1024


def test_damaged_sizes_in_the_records_never_make_a_heartbeat_the_controller_refuses(bench):
    for index, bad in enumerate([-5, 2 ** 70, 1.5, True, "big", None]):
        bench.run(tree=f"t{index}")
    found = json.loads((bench.work_root / "warm" / "state.json").read_text())
    for entry, bad in zip(found["slots"].values(), [-5, 2 ** 70, 1.5, True, "big", None]):
        entry["bytes"] = bad
    (bench.work_root / "warm" / "state.json").write_text(json.dumps(found))
    assert bench.restart().total_bytes() == 0
    bench.run(tree="good")
    total = bench.slots.total_bytes()
    assert total == 4096 and isinstance(total, int) and 0 <= total <= 2 ** 62


# --- the thread ------------------------------------------------------------------------

class Passes:
    """The slots, as far as the Pruner asks: each pass is counted, and may block or fail."""

    def __init__(self):
        self.calls = []
        self.block = threading.Event()
        self.block.set()
        self.entered = threading.Event()
        self.fail_first = False
        self.listed = True

    def prune(self, max_age, stop=None):
        self.calls.append((max_age, stop))
        self.entered.set()
        if self.fail_first and len(self.calls) == 1:
            raise RuntimeError("a fault in the pass")
        self.block.wait(30)
        return warm.Pruned(listed=self.listed)


def pruner(passes, interval=3600.0, **options) -> prune.Pruner:
    service = SimpleNamespace(slots=passes, config=SimpleNamespace(prune_interval=interval,
                                                                   prune_unused_seconds=TWO_WEEKS))
    return prune.Pruner(service, **options)


def until(condition, seconds: float = 10) -> bool:
    waited = threading.Event()
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        waited.wait(0.01)
    return condition()


def test_the_thread_prunes_at_once_then_at_its_interval_and_stops_when_closed():
    passes = Passes()
    found = pruner(passes, interval=0.05)
    found.start()
    try:
        assert until(lambda: len(passes.calls) >= 3)
        assert passes.calls[0][0] == TWO_WEEKS and passes.calls[0][1]() is False
    finally:
        found.close()
    assert not found._thread.is_alive() and passes.calls[0][1]() is True
    count = len(passes.calls)
    threading.Event().wait(0.2)
    assert len(passes.calls) == count


def test_a_fault_in_a_pass_does_not_end_the_pruner(caplog):
    passes = Passes()
    passes.fail_first = True
    found = pruner(passes, interval=0.05)
    with caplog.at_level(logging.ERROR, logger="vapula_runner"):
        found.start()
        try:
            assert until(lambda: len(passes.calls) >= 2)
        finally:
            found.close()
    assert "prune: the pass failed; it will be tried again" in caplog.text


def test_a_pass_that_is_asked_for_comes_without_waiting_for_the_interval(monkeypatch, caplog):
    monkeypatch.setattr(prune, "ASKED_MIN_SECONDS", 0.05)
    passes = Passes()
    found = pruner(passes)              # an hour between passes
    found.start()
    try:
        assert until(lambda: len(passes.calls) == 1)
        with caplog.at_level(logging.INFO, logger="vapula_runner"):
            for _ in range(50):         # every run of a busy hour asks
                found.ask()
            assert until(lambda: len(passes.calls) == 2)
        threading.Event().wait(0.2)
        assert len(passes.calls) == 2 and "the work root's disk is short" in caplog.text
    finally:
        found.close()
    assert not found._thread.is_alive()


def test_asking_and_closing_never_wait_for_a_pass_that_hangs():
    passes = Passes()
    passes.block.clear()                # Docker hangs in the pass
    found = pruner(passes)
    found.start()
    try:
        assert passes.entered.wait(10)
        began = time.monotonic()
        found.ask()
        assert time.monotonic() - began < 1
        found.close(wait=0.2)
        assert time.monotonic() - began < 5 and passes.calls[0][1]() is True       # told to stop
    finally:
        passes.block.set()
        found._thread.join(10)
    assert not found._thread.is_alive() and len(passes.calls) == 1


def test_a_pass_logs_what_it_deleted_and_nothing_when_it_did_nothing(tmp_path, caplog):
    bench = Bench(tmp_path)
    found = pruner(bench.slots)
    with caplog.at_level(logging.INFO, logger="vapula_runner"):
        assert found.prune().removed == []
        assert not [record for record in caplog.records if record.getMessage().startswith("prune:")]
        bench.run()
        bench.later(warm.CLOCK_SETTLE)
        found.prune()
        bench.later(30 * DAY)
        assert found.prune().removed == [bench.volume()]
    assert f"prune: deleted 1 warm slots ({bench.volume()}), forgot 0 records, 0 failures" in caplog.text


def test_a_clock_behind_the_latest_use_is_said_once_not_every_pass(tmp_path, caplog):
    bench = Bench(tmp_path)
    found = pruner(bench.slots)
    bench.run()
    found.prune()
    bench.now -= 365 * DAY
    with caplog.at_level(logging.INFO, logger="vapula_runner"):
        for _ in range(4):
            bench.later(3600)
            assert found.prune().by_age is False
    said = [record.getMessage() for record in caplog.records if record.getMessage().startswith("prune:")]
    assert said == ["prune: no slot is judged by its age: this host's clock is earlier than the latest use of a slot"]


# --- through the data port -------------------------------------------------------------

WARM = {"paths": ["obj"], "repo": "fleet/demo", "tree": "t1"}


@pytest.fixture
def docker(tmp_path, monkeypatch):
    return FakeDocker(tmp_path, monkeypatch)


def test_a_run_that_finds_the_disk_short_asks_for_a_pass_and_is_never_held_up_or_failed_by_it(
        tmp_path, docker, monkeypatch):
    port = Port(tmp_path, docker.argv, prune_min_free_bytes=1 << 40)
    try:
        free = [1 << 50]
        monkeypatch.setattr(srv.disk.shutil, "disk_usage", lambda path: SimpleNamespace(free=free[0]))
        asked = []
        port.service.disk_short = lambda: asked.append(1)
        assert port.run("r1")[0] == 200 and asked == []         # enough room: nobody is asked
        free[0] = (1 << 40) - 1
        assert port.run("r2")[0] == 200 and asked == [1]

        # Whatever asking does, and whatever the disk says, the run goes on.
        def breaks():
            raise RuntimeError("the pruner is broken")

        port.service.disk_short = breaks
        assert port.run("r3")[0] == 200 and port.wait("r3").state == "finished"
        monkeypatch.setattr(srv.disk.shutil, "disk_usage", lambda path: (_ for _ in ()).throw(OSError(5, "I/O")))
        assert port.run("r4")[0] == 200 and port.wait("r4").state == "finished"
        # With a real pruner whose pass hangs in Docker, the run still starts and ends at once.
        passes = Passes()
        passes.block.clear()
        monkeypatch.setattr(srv.disk.shutil, "disk_usage", lambda path: SimpleNamespace(free=0))
        found = pruner(passes)
        port.service.disk_short = found.ask
        found.start()
        try:
            assert passes.entered.wait(10)
            began = time.monotonic()
            assert port.run("r5")[0] == 200 and time.monotonic() - began < 10
        finally:
            found.close(wait=0.2)
            passes.block.set()
            found._thread.join(10)
    finally:
        port.stop()
    assert port.left_behind() == []


def test_with_prune_min_free_bytes_zero_a_run_never_asks(tmp_path, docker, monkeypatch):
    port = Port(tmp_path, docker.argv, prune_min_free_bytes=0)
    try:
        monkeypatch.setattr(srv.disk.shutil, "disk_usage", lambda path: (_ for _ in ()).throw(AssertionError("asked")))
        port.service.disk_short = lambda: (_ for _ in ()).throw(AssertionError("asked"))
        assert port.run("r1")[0] == 200
    finally:
        port.stop()


def test_the_pruners_settings_are_configuration(tmp_path):
    found = srv.load_config(write_config(tmp_path))
    assert (found.prune_interval, found.prune_unused_seconds, found.prune_min_free_bytes) == (3600, 14 * 86400, 10 << 30)
    read = srv.load_config(write_config(tmp_path, prune_interval=600, prune_unused_seconds=86400,
                                        prune_min_free_bytes=0))
    assert (read.prune_interval, read.prune_unused_seconds, read.prune_min_free_bytes) == (600, 86400, 0)
    for bad in ({"prune_interval": 0}, {"prune_interval": "hourly"}, {"prune_unused_seconds": 0},
                {"prune_unused_seconds": 59}, {"prune_unused_seconds": True}, {"prune_min_free_bytes": -1},
                {"prune_min_free_bytes": 1.5}):
        with pytest.raises(srv.ConfigError):
            config(tmp_path, **bad)


def test_a_pruner_over_a_whole_service_removes_an_old_slot_through_the_docker_command(tmp_path, docker):
    """The whole path with the stand-in docker program: a run makes a slot, the records say it
    was last used long ago, and a pass of the service's own pruner deletes it by `docker volume rm`."""
    port = Port(tmp_path, docker.argv)
    try:
        status, _ = port.run("r1", {"warm": WARM})
        assert status == 200 and port.wait("r1").warm["kept"] is True
        slots = port.service.slots
        name, = slots._slots()
        cache = docker.state / "labels-vrun-cache-pip"
        cache.write_text(json.dumps({"vapula.runner": "1", "vapula.runner.kind": "cache"}))
        (docker.state / "volume-vrun-cache-pip").write_text("1")
        # Both clocks are the test's: the pass judges age only once the wall clock has kept step
        # with the monotonic one for CLOCK_SETTLE, so a real clock read in between (a slow or
        # stepped CI host) must not decide it (vap-ddcj).
        clock, wall = [time.monotonic()], [max(time.time(), slots._slots()[name]["last_used"])]
        slots._monotonic = lambda: clock[0]
        slots._clock = lambda: wall[0]
        found = prune.Pruner(port.service)
        first = found.prune()
        # The first pass must be the one that starts the steady count. A pass that could not list
        # the slots never starts it, and the second pass then fails for that reason instead.
        assert first.listed and first.removed == [] and not first.by_age, first
        # A second past CLOCK_SETTLE, so float rounding of a large monotonic reading cannot
        # leave the count a hair short of it.
        clock[0] += warm.CLOCK_SETTLE + 1
        wall[0] += warm.CLOCK_SETTLE + 1
        slots._slots()[name]["last_used"] -= 15 * DAY
        second = found.prune()
        assert second.removed == [name], (second, slots._slots())
        assert not (docker.state / f"volume-{name}").exists() and cache.exists()
        removed = [call for call in docker.calls() if call[:2] == ["volume", "rm"]]
        assert removed == [["volume", "rm", name]]
    finally:
        port.stop()


def test_a_docker_that_hangs_costs_a_pass_its_time_limit_and_nothing_else(tmp_path):
    """Every docker call of a pass goes through execute._docker_call: at the limit the command's
    whole process group is killed and the pass is over, with nothing removed."""
    script = tmp_path / "hangs.py"
    script.write_text("import os, sys, time\nopen(sys.argv[1], 'a').write(str(os.getpid()) + '\\n')\ntime.sleep(120)\n")
    docker = [sys.executable, str(script), str(tmp_path / "pids")]
    slots = warm.Slots(tmp_path / "work", call=lambda args, timeout: ex._docker_call(docker, args, 0.3))
    began = time.monotonic()
    done = slots.prune(TWO_WEEKS)
    assert done.listed is False and done.removed == [] and time.monotonic() - began < 20
    pid = int((tmp_path / "pids").read_text().split()[0])
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


# --- the daemon --------------------------------------------------------------------------

def test_the_daemon_lists_only_its_own_slots_at_start_deletes_nothing_and_stops_on_sigterm(tmp_path):
    state, tools = tmp_path / "docker-state", tmp_path / "tools"
    state.mkdir()
    tools.mkdir()
    (tools / "fake_docker.py").write_text(FAKE_DOCKER)
    (tools / "docker").write_text(f"#!/bin/sh\nexec '{sys.executable}' '{tools / 'fake_docker.py'}' \"$@\"\n")
    (tools / "docker").chmod(0o755)
    instance = ex.instance_id((tmp_path / "work").resolve())
    mine = {"vapula.runner": "1", "vapula.runner.kind": "warm", "vapula.runner.instance": instance}
    for name, labels in (("vrun-warm-demo-00000000000000aa", mine), ("vrun-cache-pip", {"vapula.runner": "1"})):
        (state / f"volume-{name}").write_text("1")
        (state / f"labels-{name}").write_text(json.dumps(labels))
    path = write_config(tmp_path, default_image="run-python:local")
    env = {**os.environ, "PATH": f"{tools}{os.pathsep}{os.environ.get('PATH', '')}", "FAKE_DOCKER_STATE": str(state)}
    process = subprocess.Popen([sys.executable, "-m", "vapula_runner", "--config", str(path)], stderr=subprocess.PIPE,
                               text=True, cwd=Path(srv.__file__).parent.parent, env=env)
    try:
        assert "listening on 127.0.0.1 port " in process.stderr.readline()

        def listed() -> list:
            log = state / "log"
            calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
            return [call for call in calls if call[0] == "volume"]

        assert until(lambda: listed() != [], 20)
        process.send_signal(signal.SIGTERM)
        rest = process.stderr.read()
        assert process.wait(timeout=20) == 0 and "stopped" in rest and SECRET not in rest
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=20)
        process.stderr.close()
    assert listed() == [
        ["volume", "ls", "--quiet", "--filter", "label=vapula.runner=1", "--filter",
         "label=vapula.runner.kind=warm", "--filter", f"label=vapula.runner.instance={instance}"],
        ["volume", "ls", "--filter", "label=vapula.runner=1", "--filter",
         "label=vapula.runner.kind=cache", "--format", "{{.Name}}"],
    ]
    assert (state / "volume-vrun-warm-demo-00000000000000aa").exists() and (state / "volume-vrun-cache-pip").exists()


def test_the_daemon_deletes_what_a_dead_runner_left_of_its_slots_before_it_serves(tmp_path):
    state, tools, work = tmp_path / "docker-state", tmp_path / "tools", tmp_path / "work"
    for made in (state, tools, work, work / "warm"):
        made.mkdir(mode=0o700)
    (tools / "fake_docker.py").write_text(FAKE_DOCKER)
    (tools / "docker").write_text(f"#!/bin/sh\nexec '{sys.executable}' '{tools / 'fake_docker.py'}' \"$@\"\n")
    (tools / "docker").chmod(0o755)
    instance = ex.instance_id(work.resolve())
    mine = {"vapula.runner": "1", "vapula.runner.kind": "warm", "vapula.runner.instance": instance}
    cut, kept = "vrun-warm-demo-" + "a" * 32, "vrun-warm-demo-" + "b" * 32
    for name in (cut, kept):
        (state / f"volume-{name}").write_text("1")
        (state / f"labels-{name}").write_text(json.dumps(mine))
    record = {"repo": "demo", "image": "run-python:local", "image_id": "sha256:" + "ab" * 32, "dirs": [],
              "bytes": 1 << 20, "last_used": time.time(), "last_end": time.time()}
    (work / "warm" / "state.json").write_text(json.dumps({"version": 1, "slots": {
        cut: {**record, "key": "a" * 32, "busy": "r-of-the-dead-runner"}, kept: {**record, "key": "b" * 32}}}))
    path = write_config(tmp_path, default_image="run-python:local", prune_interval=3600)
    env = {**os.environ, "PATH": f"{tools}{os.pathsep}{os.environ.get('PATH', '')}", "FAKE_DOCKER_STATE": str(state)}
    process = subprocess.Popen([sys.executable, "-m", "vapula_runner", "--config", str(path)], stderr=subprocess.PIPE,
                               text=True, cwd=Path(srv.__file__).parent.parent, env=env)

    def calls() -> list:
        log = state / "log"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    try:
        assert "listening on 127.0.0.1 port " in process.stderr.readline()
        assert until(lambda: any(call[:2] == ["volume", "ls"] for call in calls()), 20)     # the pruner's first pass
        process.send_signal(signal.SIGTERM)
        rest = process.stderr.read()
        assert process.wait(timeout=20) == 0 and "stopped" in rest
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=20)
        process.stderr.close()
    seen = calls()
    # The labels were read, the slot removed, and Docker asked once where it keeps its data,
    # all before the pruner (started after them) first listed anything.
    first = next(index for index, call in enumerate(seen) if call[:2] == ["volume", "ls"])
    assert seen[:3] == [["volume", "inspect", "--format", "{{json .Labels}}", cut], ["volume", "rm", cut],
                        ["info", "--format", "{{.DockerRootDir}}"]] and first >= 3
    assert [call for call in seen if call[0] == "info"] == [["info", "--format", "{{.DockerRootDir}}"]]
    assert not (state / f"volume-{cut}").exists() and (state / f"volume-{kept}").exists()
    assert f"deleted 1 slots left in use by a runner that stopped ({cut})" in rest
    assert set(json.loads((work / "warm" / "state.json").read_text())["slots"]) == {kept}


# --- with real volumes ---------------------------------------------------------------------

@needs_run_image
def test_real_pass_deletes_this_runners_old_slot_and_no_other_volume_of_the_machine(tmp_path):
    """Real Docker, with slots of this test's own work root only. Every other volume of the
    machine is counted before and after; a labelled volume of another instance, made here, and a
    cache volume, made here, both stay."""
    work = tmp_path / "work"
    instance = ex.instance_id(work)
    mine = f"label={ex.INSTANCE_LABEL}={instance}"
    assert _volumes(mine) == [], "a volume with this test's instance label was there before the test"
    tag = uuid.uuid4().hex[:10]
    foreign, cache = f"vrun-warm-vapula-test-{tag}-foreign", f"vrun-cache-vapula-test-{tag}"
    before = set(_volumes())
    made = []
    clock = {"now": time.time(), "mono": 100.0}
    slots = warm.Slots(work, clock=lambda: clock["now"], monotonic=lambda: clock["mono"])
    work.mkdir()
    workspace = tmp_path / "ws"
    workspace.mkdir()

    def later(seconds: float) -> None:
        clock["now"] += seconds
        clock["mono"] += seconds

    try:
        for name, labels in ((foreign, {ex.LABEL: "1", ex.KIND_LABEL: "warm", ex.INSTANCE_LABEL: "test-" + tag}),
                             (cache, {ex.LABEL: "1", ex.KIND_LABEL: "cache"})):
            flags = [word for key, value in labels.items() for word in ("--label", f"{key}={value}")]
            subprocess.run(["docker", "volume", "create", *flags, name], check=True, capture_output=True, timeout=120)
            made.append(name)
        slots.prune(TWO_WEEKS)
        later(warm.CLOCK_SETTLE)
        leases = {}
        for tree in ("old", "new", "held"):
            lease, info = slots.acquire("t-" + uuid.uuid4().hex[:10], "alice", IMAGE, workspace,
                                        warm.WarmRequest(("obj",), "vapula-test/" + tag, tree))
            assert lease is not None, info
            leases[tree] = lease
        assert slots.release(leases["old"], True)["kept"] is True
        later(2 * DAY)
        assert slots.release(leases["new"], True)["kept"] is True
        assert slots.total_bytes() > 0
        later(13 * DAY)
        own = sorted(_volumes(mine))
        assert own == sorted(lease.volume for lease in leases.values())
        done = slots.prune(TWO_WEEKS)
        assert done.removed == [leases["old"].volume] and done.failures == 0
        assert sorted(_volumes(mine)) == sorted([leases["new"].volume, leases["held"].volume])
        assert slots.release(leases["held"], True)["kept"] is True
        # A volume of this runner without a record: seen for an hour, then gone.
        del slots._slots()[leases["new"].volume]
        slots._save()
        assert slots.prune(TWO_WEEKS).removed == []
        later(warm.UNRECORDED_MIN_AGE)
        assert slots.prune(TWO_WEEKS).removed == [leases["new"].volume]
        assert set(made) <= set(_volumes())
    finally:
        for volume in _volumes(mine):
            assert volume.startswith("vrun-warm-vapula-test-")
            subprocess.run(["docker", "volume", "rm", volume], capture_output=True, timeout=120)
        for volume in made:
            subprocess.run(["docker", "volume", "rm", volume], capture_output=True, timeout=120)
    after = set(_volumes())
    assert _volumes(mine) == []
    # Volumes other sessions made or removed meanwhile are theirs; none that was there is gone by
    # this test's hand: whatever is missing never carried this test's instance label.
    assert not {name for name in before - after if tag in name}
    containers = subprocess.run(["docker", "ps", "--all", "--quiet", "--filter", mine], capture_output=True,
                                text=True, timeout=120).stdout.strip()
    assert containers == ""


# --- unused run images (vap-oq6f.44) -------------------------------------------

THIRTY_DAYS = 30 * DAY


def test_unused_allowlisted_images_prune_after_30_days_with_safety_guards(tmp_path, monkeypatch):
    now = [1_700_000_000.0]
    active: set[str] = set()
    # Map image ref -> list of RepoTags (None means not present locally).
    local_images = {
        "img-old:1": ["img-old:1"],
        "img-recent:1": ["img-recent:1"],
        "img-active:1": ["img-active:1"],
        "img-aliased:1": ["img-aliased:1", "other/alias:latest"],
        "img-in-use:1": ["img-in-use:1"],
        "img-unlisted:1": ["img-unlisted:1"],
    }
    rm_calls: list[list[str]] = []

    def fake_docker_call(_docker, args, _timeout):
        if args[:2] == ["image", "inspect"]:
            ref = args[-1]
            if ref not in local_images:
                return SimpleNamespace(returncode=1, stdout="", stderr="No such image")
            return SimpleNamespace(returncode=0, stdout=json.dumps(local_images[ref]) + "\n", stderr="")
        if args[:2] == ["image", "rm"]:
            rm_calls.append(list(args))
            assert "-f" not in args and "--force" not in args
            ref = args[-1]
            if ref == "img-in-use:1":
                return SimpleNamespace(returncode=1, stdout="", stderr="image is being used by stopped container")
            local_images.pop(ref, None)
            return SimpleNamespace(returncode=0, stdout=f"Untagged: {ref}\n", stderr="")
        raise AssertionError(f"unexpected docker call: {args}")

    monkeypatch.setattr(ex, "_docker_call", fake_docker_call)
    tracker = prune.ImageUsage(
        tmp_path,
        allowed_images=("img-old:1", "img-recent:1", "img-active:1", "img-aliased:1", "img-in-use:1"),
        active_images=lambda: set(active),
        wall_clock=lambda: now[0],
    )
    # First pass seeds last_used for existing allowlisted images and removes nothing.
    first = tracker.prune(THIRTY_DAYS)
    assert first.removed == [] and first.failures == 0
    assert rm_calls == []

    # Advance 15 days and record a run using img-recent:1.
    now[0] += 15 * DAY
    tracker.record("img-recent:1")
    active.add("img-active:1")

    # Advance 16 more days (31 days since seed; 16 days since img-recent:1 was used).
    now[0] += 16 * DAY
    done = tracker.prune(THIRTY_DAYS)
    assert done.removed == ["img-old:1"]
    assert done.failures == 1  # img-in-use:1 refused by docker image rm without -f
    assert rm_calls == [["image", "rm", "img-old:1"], ["image", "rm", "img-in-use:1"]]
    assert "img-old:1" not in local_images
    assert "img-recent:1" in local_images
    assert "img-active:1" in local_images
    assert "img-aliased:1" in local_images
    assert "img-in-use:1" in local_images
    assert "img-unlisted:1" in local_images

    # Disabled when max_age == 0.
    now[0] += 60 * DAY
    assert tracker.prune(0).removed == []


@needs_run_image
def test_real_unused_image_is_pruned_without_touching_shared_images(tmp_path):
    tag = f"vapula-prune-test-{uuid.uuid4().hex[:12]}:1"
    alias = f"vapula-prune-test-{uuid.uuid4().hex[:12]}:alias"
    ctx = tmp_path / "imgctx"
    ctx.mkdir()
    (ctx / "Dockerfile").write_text("FROM scratch\nLABEL vapula.prune.test=1\n")
    built = subprocess.run(["docker", "build", "-q", "-t", tag, str(ctx)],
                           capture_output=True, text=True, timeout=60)
    assert built.returncode == 0, built.stderr
    now = [1_700_000_000.0]
    try:
        tracker = prune.ImageUsage(tmp_path, allowed_images=(tag,), wall_clock=lambda: now[0])
        assert tracker.prune(THIRTY_DAYS).removed == []  # first observation seeds last_used

        # Another tag pointing at the same image ID blocks removal.
        subprocess.run(["docker", "tag", tag, alias], check=True, capture_output=True, timeout=30)
        now[0] += 31 * DAY
        assert tracker.prune(THIRTY_DAYS).removed == []

        # Removing the extra tag allows safe deletion of the unused allowlisted test image.
        subprocess.run(["docker", "image", "rm", alias], check=True, capture_output=True, timeout=30)
        done = tracker.prune(THIRTY_DAYS)
        assert done.removed == [tag] and done.failures == 0
        inspect = subprocess.run(["docker", "image", "inspect", tag], capture_output=True, timeout=30)
        assert inspect.returncode != 0
    finally:
        for ref in (alias, tag):
            subprocess.run(["docker", "image", "rm", ref], capture_output=True, timeout=30)


def test_missing_lists_only_the_allowed_images_docker_says_it_does_not_have(tmp_path, monkeypatch):
    """vap-ynq7: a missing run image takes its label off the host; a Docker that fails otherwise does not."""
    answers = {
        "run-python:local": SimpleNamespace(returncode=0, stdout="sha256:ab\n", stderr=""),
        "run-go:local": SimpleNamespace(returncode=1, stdout="", stderr="Error response from daemon: No such image: run-go:local"),
        "run-dotnet8:local": SimpleNamespace(returncode=1, stdout="", stderr="Cannot connect to the Docker daemon"),
    }

    def fake_docker_call(_docker, args, _timeout):
        assert args[:2] == ["image", "inspect"]
        return answers[args[-1]]

    monkeypatch.setattr(ex, "_docker_call", fake_docker_call)
    tracker = prune.ImageUsage(tmp_path, allowed_images=tuple(answers))
    assert tracker.missing() == ["run-go:local"]
