"""The crash sweeper: what it removes, what it never touches, and what a broken Docker costs.

As in test_server.py, the unit tests drive a stand-in `docker` program and need
no Docker. This stand-in keeps each container's labels, so that a listing by
label answers as Docker's does. The test at the end starts one real container
from a run image and skips when it is not present locally; the sweeper under
test lists by the instance of a work root made for that test alone, so it
cannot see any other container of the machine.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

from test_execute import IMAGE, _deep_tree, _remove_deep_tree, needs_run_image
from test_server import SECRET, Port, config, write_config
from vapula_runner import control
from vapula_runner import execute as ex
from vapula_runner import server as srv
from vapula_runner import sweep

FAKE_DOCKER = r'''
import json, os, shutil, sys, time
from pathlib import Path

state = Path(os.environ["FAKE_DOCKER_STATE"])
mode = (state / "mode").read_text().strip() if (state / "mode").exists() else "exit:0"
args = sys.argv[1:]
with open(state / "log", "a") as log:
    log.write(json.dumps(args) + "\n")

def options(flag):
    return [args[at + 1] for at, word in enumerate(args[:-1]) if word == flag]

def container(name):
    return state / ("container-" + name)

def make(name, image):
    labels = dict(label.split("=", 1) for label in options("--label"))
    container(name).write_text(json.dumps({"labels": labels, "image": image}))

def said():
    extra = state / "stderr"
    return extra.read_text() if extra.exists() else ""

if args[0] == "volume":
    (state / "volume-touched").touch()
elif args[0] == "create":
    make(options("--name")[0], args[args.index("--workdir") + 2])
elif args[0] == "start":
    name = args[-1]
    sys.stdout.write("out\n"); sys.stdout.flush()
    status = int(mode[5:]) if mode.startswith("exit:") else 0
    if mode == "hang":
        status = 137
        while not (state / ("killed-" + name)).exists():
            time.sleep(0.02)
    container(name).unlink(missing_ok=True)   # --rm
    sys.exit(status)
elif args[0] == "kill":
    (state / ("killed-" + args[-1])).touch()
elif args[0] == "rm":
    if mode == "rm-hangs":
        time.sleep(60)
    if mode == "rm-fails":
        sys.exit("Error response from daemon: cannot remove " + said())
    (state / ("killed-" + args[-1])).touch()
    container(args[-1]).unlink(missing_ok=True)
elif args[0] == "ps" and "--format" in args:
    if mode == "ps-hangs":
        time.sleep(60)
    if mode == "ps-fails":
        sys.exit("Cannot connect to the Docker daemon " + said())
    wanted = [word[len("label="):].split("=", 1) for word in options("--filter") if word.startswith("label=")]
    names = [word[len("name=^"):-1] for word in options("--filter") if word.startswith("name=^")]
    for path in sorted(state.glob("container-*")):
        found = json.loads(path.read_text() or "{}")
        labels = found.get("labels", {})
        name = path.name[len("container-"):]
        if names and name not in names:
            continue
        if all(labels.get(key) == value for key, value in wanted):
            if options("--format")[0].startswith("{{.Names}}"):
                print("\t".join([name, labels.get("vapula.runner.run", ""), found.get("image", "")]))
            else:       # the labels of one container, asked by name
                print(labels.get("vapula.runner", "") + "\t" + labels.get("vapula.runner.run", ""))
    if mode == "ps-garbage":
        print("not a name!\tr1\timage")
        print("-rf\t\t")
elif args[0] == "ps":
    name = args[-1].removeprefix("name=^").removesuffix("$")
    if container(name).exists():
        print(name)
elif args[0] == "run":
    name = options("--name")[0]
    if "sh" in options("--entrypoint") and (state / "helper-works").exists():
        source = [word for word in options("--mount") if word.startswith("type=bind,src=")][0]
        workspace = Path(source[len("type=bind,src="):].rsplit(",dst=", 1)[0])
        for path in workspace.iterdir():       # what the run user's find -delete does
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
'''


class Docker:
    """The stand-in docker: its containers, its calls, and how it misbehaves."""

    def __init__(self, tmp_path: Path, monkeypatch):
        self.state = tmp_path / "docker-state"
        self.state.mkdir()
        script = tmp_path / "fake_docker.py"
        script.write_text(FAKE_DOCKER)
        monkeypatch.setenv("FAKE_DOCKER_STATE", str(self.state))
        self.argv = [sys.executable, str(script)]

    def mode(self, mode: str, stderr: str = "") -> None:
        (self.state / "mode").write_text(mode)
        (self.state / "stderr").write_text(stderr)

    def add(self, name: str, run_id: str = "", instance: str = "", image: str = "run-python:local",
            kind: str = "run", labelled: bool = True) -> None:
        labels = {"vapula.runner": "1", "vapula.runner.kind": kind} if labelled else {}
        if run_id:
            labels["vapula.runner.run"] = run_id
        if instance:
            labels["vapula.runner.instance"] = instance
        (self.state / f"container-{name}").write_text(json.dumps({"labels": labels, "image": image}))

    def calls(self) -> list:
        log = self.state / "log"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def clear(self) -> None:
        (self.state / "log").unlink(missing_ok=True)

    def containers(self) -> list:
        return sorted(path.name[len("container-"):] for path in self.state.glob("container-*"))


class Clock:
    def __init__(self):
        self.at = 1000.0

    def __call__(self) -> float:
        return self.at


@pytest.fixture
def docker(tmp_path, monkeypatch):
    return Docker(tmp_path, monkeypatch)


@pytest.fixture
def make_port(tmp_path, docker):
    made = []

    def make(**changes) -> Port:
        made.append(Port(tmp_path, docker.argv, **changes))
        return made[-1]

    yield make
    for port in made:
        port.stop()
    assert threading.active_count() < 12, "threads were left running"


@pytest.fixture
def port(make_port):
    return make_port()


def sweeper(port: Port, **options) -> sweep.Sweeper:
    options.setdefault("clock", Clock())
    return sweep.Sweeper(port.service, **options)


def orphan(port: Port, docker: Docker, run_id: str, *, container: bool = True, image: str = "run-python:local",
           age: int = 100) -> Path:
    """What a run of a runner that died left: its directory, with files, and its container."""
    workspace = ex.create_run_dir(port.work_root, run_id, image)
    (workspace / "src").mkdir()
    (workspace / "src" / "a.txt").write_text("a\n")
    run_dir = workspace.parent
    marker = json.loads((run_dir / ex.RUN_DIR_MARKER).read_text())
    marker["created"] = int(time.time()) - age
    (run_dir / ex.RUN_DIR_MARKER).write_text(json.dumps(marker) + "\n")
    if container:
        docker.add(f"vrun-{run_id}", run_id, ex.instance_id(port.work_root), image)
    return run_dir


def left(port: Port) -> list:
    return sorted(path.name for path in port.work_root.iterdir())


def detached(port: Port, docker: Docker, run_id: str) -> None:
    """A run that hangs in its container until it is cancelled."""
    docker.mode("hang")
    assert port.run(run_id, {"detach": True})[0] == 202
    deadline = time.monotonic() + 10
    while f"vrun-{run_id}" not in docker.containers() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert f"vrun-{run_id}" in docker.containers()


def cancel(port: Port, run_id: str) -> None:
    assert port.service.cancel_run(run_id)
    port.wait(run_id)


# --- what is removed ---------------------------------------------------------

def test_what_a_crash_left_is_gone_after_one_sweep_and_nothing_else_is_touched(port, docker, tmp_path):
    run_dir = orphan(port, docker, "r1")
    orphan(port, docker, "r2", container=False)                     # a directory whose container is gone
    docker.add("vrun-r3", "r3", ex.instance_id(port.work_root))     # a container whose directory is gone
    docker.add("vrun-r1_clean", "r1", ex.instance_id(port.work_root), kind="helper")
    # Not this runner's: another runner's container, an unlabelled one of the same name pattern.
    docker.add("vrun-other", "other", ex.instance_id(tmp_path / "another-work-root"))
    docker.add("vrun-nolabel", labelled=False)
    docker.add("vrun-old", "old")                                   # a runner from before the instance label
    (port.service.outputs_dir / "r9.tar.gz").write_bytes(b"kept for a client")
    (port.work_root / "notes").mkdir()
    (port.work_root / "vrun-UPPER").mkdir()                         # not a run id
    journal = (port.work_root / "started.log").read_text()

    done = sweeper(port).sweep()

    assert done.listed and done.failures == []
    assert sorted(done.containers) == ["vrun-r1", "vrun-r1_clean", "vrun-r3"]
    assert sorted(done.directories) == ["r1", "r2"]
    assert not run_dir.exists()
    assert docker.containers() == ["vrun-nolabel", "vrun-old", "vrun-other"]
    assert left(port) == ["notes", "outputs", "started.log", "vrun-UPPER"]
    assert (port.service.outputs_dir / "r9.tar.gz").read_bytes() == b"kept for a client"
    assert (port.work_root / "started.log").read_text() == journal
    listing = next(call for call in docker.calls() if call[0] == "ps" and "--format" in call)
    assert [listing[at + 1] for at, word in enumerate(listing) if word == "--filter"] == \
        ["label=vapula.runner=1", f"label=vapula.runner.instance={ex.instance_id(port.work_root)}"]
    # No volume is ever listed, inspected or removed: cache volumes are out of the sweeper's reach.
    assert not any(call[0] == "volume" for call in docker.calls())
    assert not (docker.state / "volume-touched").exists()
    for name in ("vrun-nolabel", "vrun-old", "vrun-other"):
        (docker.state / f"container-{name}").unlink()
    (port.work_root / "notes").rmdir()
    (port.work_root / "vrun-UPPER").rmdir()
    (port.service.outputs_dir / "r9.tar.gz").unlink()


def test_a_labelled_container_of_no_run_is_removed_and_a_name_docker_would_not_give_is_never_used(port, docker):
    docker.add("vrun-stray", "", ex.instance_id(port.work_root))
    docker.mode("ps-garbage")
    done = sweeper(port).sweep()
    assert done.containers == ["vrun-stray"] and docker.containers() == []
    removed = [call[-1] for call in docker.calls() if call[0] == "rm"]
    assert removed == ["vrun-stray"]


def test_two_runners_on_one_host_have_different_instances_and_one_work_root_has_one_runner(tmp_path, docker):
    first = srv.Service(config(tmp_path, work_root=str(tmp_path / "one")), docker=docker.argv)
    second = srv.Service(config(tmp_path, work_root=str(tmp_path / "two")), docker=docker.argv)
    try:
        assert sweep.Sweeper(first).instance != sweep.Sweeper(second).instance
        docker.add("vrun-r1", "r1", sweep.Sweeper(second).instance)
        assert sweep.Sweeper(first).sweep().containers == [] and docker.containers() == ["vrun-r1"]
        with pytest.raises(srv.ConfigError, match="another runner is using the work root") as refused:
            srv.Service(config(tmp_path, work_root=str(tmp_path / "one")), docker=docker.argv)
        assert SECRET not in str(refused.value)
        assert sweep.Sweeper(second).sweep().containers == ["vrun-r1"]
    finally:
        first.stop(0)
        second.stop(0)
    srv.Service(config(tmp_path, work_root=str(tmp_path / "one")), docker=docker.argv).stop(0)   # free again


@pytest.mark.parametrize("changes, reason", [
    (dict(sweep_interval=0), "sweep_interval must be a number, at least 1"),
    (dict(sweep_interval="often"), "sweep_interval must be a number"),
    (dict(sweep_min_age=-1), "sweep_min_age must be a number, at least 0"),
    (dict(sweep_min_age=True), "sweep_min_age must be a number"),
])
def test_the_sweepers_settings_are_checked(tmp_path, changes, reason):
    with pytest.raises(srv.ConfigError, match=reason):
        config(tmp_path, **changes)
    found = config(tmp_path, sweep_interval=45, sweep_min_age=0)
    assert (found.sweep_interval, found.sweep_min_age) == (45, 0)
    assert (config(tmp_path).sweep_interval, config(tmp_path).sweep_min_age) == (300, 60)


# --- what is never touched ---------------------------------------------------

def test_a_live_run_keeps_its_container_its_helpers_and_its_directory(port, docker):
    detached(port, docker, "r1")
    docker.add("vrun-r1_init0", "r1", ex.instance_id(port.work_root), kind="helper")
    docker.add("vrun-r1_clean", "r1", ex.instance_id(port.work_root), kind="helper")
    docker.clear()
    found = sweeper(port)
    for _ in range(3):
        found._clock.at += 1000                 # however old it is
        done = found.sweep()
        assert (done.containers, done.directories, done.failures) == ([], [], [])
    assert docker.containers() == ["vrun-r1", "vrun-r1_clean", "vrun-r1_init0"]
    assert (port.work_root / "vrun-r1" / "workspace" / "src" / "a.txt").read_text() == "a\n"
    words = [call[0] for call in docker.calls() if call[0] != "start"]     # the run's own start may come late
    assert words == ["ps"] * 3                  # it looked, and did nothing
    cancel(port, "r1")
    for name in ("vrun-r1_init0", "vrun-r1_clean"):
        (docker.state / f"container-{name}").unlink(missing_ok=True)
    assert "vrun-r1" not in left(port)


def test_the_slot_helpers_a_crashed_runner_left_are_removed_and_those_of_a_live_run_never(port, docker):
    """`vrun-<run id>_warm` makes a warm slot's directories and `vrun-<run id>_measure` measures
    it (warm.py). Both carry the run's and the instance's labels, so a runner that died while
    one ran, or that was cancelled just as Docker made one, leaves them to the sweeper."""
    instance = ex.instance_id(port.work_root)
    detached(port, docker, "live")
    for run_id in ("live", "dead", "gone"):
        docker.add(f"vrun-{run_id}_warm", run_id, instance, kind="helper")
        docker.add(f"vrun-{run_id}_measure", run_id, instance, kind="helper")
    orphan(port, docker, "dead")                # its directory and container are there as well
    docker.add("vrun-other_warm", "other", ex.instance_id(port.work_root.parent / "another"), kind="helper")
    docker.clear()
    found = sweeper(port)
    done = found.sweep()
    assert sorted(done.containers) == ["vrun-dead", "vrun-dead_measure", "vrun-dead_warm", "vrun-gone_measure",
                                       "vrun-gone_warm"]
    assert done.directories == ["dead"] and done.failures == []
    for _ in range(3):
        found._clock.at += 1000                 # however long the live run's helpers take
        done = found.sweep()
        assert (done.containers, done.directories) == ([], [])
    assert docker.containers() == ["vrun-live", "vrun-live_measure", "vrun-live_warm", "vrun-other_warm"]
    # Slots are volumes, and the sweeper never touches a volume: the pruner has those.
    assert not any(call[0] == "volume" for call in docker.calls())
    assert not (docker.state / "volume-touched").exists()
    cancel(port, "live")
    for name in ("vrun-live_warm", "vrun-live_measure", "vrun-other_warm"):
        (docker.state / f"container-{name}").unlink(missing_ok=True)


def test_a_finished_runs_kept_outputs_and_state_survive_every_sweep(port, docker):
    assert port.run("r1", {"outputs": ["results/**"]})[0] == 200
    kept = list(port.service.outputs_dir.iterdir())
    assert [path.name for path in kept] == ["r1.tar.gz"]
    found = sweeper(port)
    for _ in range(3):
        found._clock.at += 1000
        assert found.sweep().directories == []
    assert list(port.service.outputs_dir.iterdir()) == kept
    status, data = port.call("GET", "/v1/runs/r1/outputs", ticket=port.ticket("r1"))
    assert status == 200 and len(data) > 0


def test_a_run_admitted_whose_container_does_not_exist_yet_is_not_swept(port, docker):
    ticket = port.service.ticket(port.ticket("r1"), "r1")
    record = port.service.reserve(ticket, srv.check_request(port.config, {"command": ["true"]}))
    found = sweeper(port)
    assert found.sweep().directories == []                          # admitted: no directory, no container
    port.service.prepare(record, ticket.expires)
    assert left(port) == ["image-usage.json", "outputs", "started.log", "vrun-r1"] and docker.containers() == []
    done = found.sweep()
    assert (done.containers, done.directories) == ([], []) and "vrun-r1" in left(port)
    port.service.abandon(record)
    assert "vrun-r1" not in left(port)


def test_a_run_that_starts_between_the_listing_and_the_removal_is_left_alone(port, docker, monkeypatch):
    """The listing says leftover; the table, asked just before the removal, says live."""
    orphan(port, docker, "r1")
    found = sweeper(port)
    asked = port.service.live_run_ids

    def live_run_ids():
        seen = asked()                          # no run is live; then one of this id is admitted
        ticket = port.service.ticket(port.ticket("r1"), "r1")
        live_run_ids.record = port.service.reserve(ticket, srv.check_request(port.config, {"command": ["true"]}))
        return seen

    monkeypatch.setattr(port.service, "live_run_ids", live_run_ids)
    done = found.sweep()
    assert (done.containers, done.directories, done.failures) == ([], [], [])
    assert docker.containers() == ["vrun-r1"] and "vrun-r1" in left(port)
    assert not any(call[0] == "rm" for call in docker.calls())
    # Once that run is over, the next pass takes what is left.
    port.service.abandon(live_run_ids.record)
    monkeypatch.setattr(port.service, "live_run_ids", asked)
    found._clock.at += 59
    assert found.sweep().containers == []       # a leftover again, counted from when it was live
    found._clock.at += 1
    done = found.sweep()
    assert done.containers == ["vrun-r1"] and docker.containers() == [] and "vrun-r1" not in left(port)


def test_no_run_of_an_id_is_accepted_while_its_leftovers_are_being_removed(port, docker, monkeypatch):
    orphan(port, docker, "r1")
    reclaim, answers = ex.reclaim, []

    def slow(*args, **options):
        answers.append(port.run("r1"))          # a client arrives with this very run id, mid-removal
        return reclaim(*args, **options)

    monkeypatch.setattr(ex, "reclaim", slow)
    done = sweeper(port).sweep()
    assert done.directories == ["r1"]
    status, data = answers[0]
    assert status == 409 and "being removed" in data["error"]
    assert port.service._sweeping == set() and port.service._active == 0
    assert port.run("r1")[0] == 200             # and afterwards the id is free


def test_the_table_is_the_truth_about_what_the_sweeper_may_take(port, docker):
    service = port.service
    assert service.sweep_claim("r1") == "unknown"
    assert service.sweep_claim("r1") is None                        # one sweeper at a time per id
    service.sweep_release("r1")
    detached(port, docker, "r2")
    assert service.sweep_claim("r2") is None                        # live
    cancel(port, "r2")
    assert service.sweep_claim("r2") == "ended"                     # kept for its client, and over
    service.sweep_release("r2")
    port.stop()
    assert service.sweep_claim("r3") is None                        # a stopping runner sweeps nothing
    port.start()


def test_a_leftover_first_seen_after_start_up_is_removed_only_once_it_has_been_seen_for_the_minimum_age(
        make_port, docker):
    port = make_port(sweep_min_age=60)
    found = sweeper(port)
    assert found.sweep().listed                 # the first pass: nothing was there
    orphan(port, docker, "r1")
    for elapsed in (0, 30, 29.9):
        found._clock.at += elapsed
        done = found.sweep()
        assert (done.containers, done.directories) == ([], []) and "vrun-r1" in left(port)
    # It goes away by itself and comes back: the wait starts again.
    (docker.state / "container-vrun-r1").unlink()
    shutil.rmtree(port.work_root / "vrun-r1")
    found._clock.at += 1
    found.sweep()
    orphan(port, docker, "r1")
    found._clock.at += 1
    assert found.sweep().directories == []
    found._clock.at += 60
    done = found.sweep()
    assert (done.containers, done.directories) == (["vrun-r1"], ["r1"])
    assert docker.containers() == [] and "vrun-r1" not in left(port)


def test_a_run_whose_own_clean_up_failed_is_taken_once_it_is_over(make_port, docker, monkeypatch):
    port = make_port(sweep_min_age=60)
    found = sweeper(port)
    found.sweep()
    with monkeypatch.context() as patched:
        patched.setattr(shutil, "rmtree", lambda *args, **options: None)     # the clean-up removes nothing
        status, _ = port.run("r1")
    assert status == 200 and port.record("r1").clean is False and "vrun-r1" in left(port)
    assert found.sweep().directories == []                          # seen now
    found._clock.at += 60
    assert found.sweep().directories == ["r1"] and "vrun-r1" not in left(port)
    assert port.record("r1").state == "finished"                    # its state is still there to read


# --- links and what is outside the work root ---------------------------------

def test_a_link_in_the_work_root_never_leads_the_sweeper_elsewhere(port, docker, tmp_path, caplog):
    outside = tmp_path / "outside"
    target = ex.create_run_dir(outside, "evil").parent              # a labelled run directory, elsewhere
    (target / "workspace" / "precious.txt").write_text("precious\n")
    (port.work_root / "vrun-evil").symlink_to(target)
    (port.work_root / "vrun-file").write_text("a file, not a directory")
    with caplog.at_level(logging.WARNING, logger="vapula_runner"):
        found = sweeper(port)
        for _ in range(2):
            done = found.sweep()
            assert (done.containers, done.directories, done.failures) == ([], [], [])
    assert (target / "workspace" / "precious.txt").read_text() == "precious\n"
    assert (port.work_root / "vrun-evil").is_symlink()
    assert caplog.text.count("vrun-evil in the work root is not a directory; left alone") == 1     # said once
    (port.work_root / "vrun-evil").unlink()
    (port.work_root / "vrun-file").unlink()


def test_links_inside_a_leftover_directory_are_removed_not_followed(port, docker, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious.txt").write_text("precious\n")
    run_dir = orphan(port, docker, "r1")
    (run_dir / "workspace" / "link").symlink_to(outside)
    (run_dir / "workspace" / "src" / "file-link").symlink_to(outside / "precious.txt")
    other = orphan(port, docker, "r2", container=False)             # its workspace itself is a link
    shutil.rmtree(other / "workspace")
    (other / "workspace").symlink_to(outside)
    done = sweeper(port).sweep()
    assert sorted(done.directories) == ["r1", "r2"] and done.failures == []
    assert left(port) == ["outputs", "started.log"]
    assert sorted(path.name for path in outside.iterdir()) == ["precious.txt"]
    assert (outside / "precious.txt").read_text() == "precious\n"
    assert not any(call[0] == "run" for call in docker.calls())     # no helper was given a path either


def test_a_directory_that_is_replaced_by_a_link_after_the_listing_is_left_alone(port, docker, tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    target = ex.create_run_dir(outside, "r1").parent
    (target / "workspace" / "precious.txt").write_text("precious\n")
    run_dir = orphan(port, docker, "r1", container=False)
    found = sweeper(port)
    claim = port.service.sweep_claim

    def swap(run_id):
        if not run_dir.is_symlink():
            shutil.rmtree(run_dir)
            run_dir.symlink_to(target)
        return claim(run_id)

    monkeypatch.setattr(port.service, "sweep_claim", swap)
    done = found.sweep()
    assert done.directories == [] and (target / "workspace" / "precious.txt").read_text() == "precious\n"
    run_dir.unlink()


def test_a_directory_without_this_runners_marker_is_left_unless_it_is_empty(port, docker, caplog):
    (port.work_root / "vrun-empty").mkdir()                         # a crash before the marker was written
    unmarked = port.work_root / "vrun-unmarked"
    (unmarked / "workspace").mkdir(parents=True)
    (unmarked / "workspace" / "data.txt").write_text("whose?\n")
    wrong = orphan(port, docker, "r1", container=False)             # a marker of another run id
    (wrong / ex.RUN_DIR_MARKER).write_text(json.dumps({"vapula.runner": 1, "vapula.runner.run": "r2"}))
    with caplog.at_level(logging.WARNING, logger="vapula_runner"):
        done = sweeper(port).sweep()
    assert done.directories == ["empty"]
    assert left(port) == ["outputs", "started.log", "vrun-r1", "vrun-unmarked"]
    assert (unmarked / "workspace" / "data.txt").read_text() == "whose?\n"
    assert "holds no marker of this runner and is not empty; left alone" in caplog.text
    shutil.rmtree(unmarked)
    shutil.rmtree(wrong)


# --- files the runner's user cannot delete, and trees too deep to name -------

def held_back(monkeypatch):
    """rmtree as the runner's user meets it when a run left files of the run user: a tree that
    holds a file named `held` is not removed (only the run user can)."""
    real = shutil.rmtree

    def rmtree(path, *args, **options):
        if not any(Path(path).rglob("held")):
            real(path, *args, **options)

    monkeypatch.setattr(shutil, "rmtree", rmtree)


def test_files_of_the_run_user_are_deleted_by_the_same_helper_as_at_the_end_of_a_run(make_port, docker, monkeypatch):
    port = make_port(images=["run-python:local", "run-dotnet8:local"])
    run_dir = orphan(port, docker, "r1", image="run-dotnet8:local")
    (run_dir / "workspace" / "out").mkdir()
    (run_dir / "workspace" / "out" / "held").write_text("the run user's\n")
    held_back(monkeypatch)
    (docker.state / "helper-works").touch()
    done = sweeper(port).sweep()
    assert done.directories == ["r1"] and done.failures == [] and left(port) == ["outputs", "started.log"]
    helper, = [call for call in docker.calls() if call[0] == "run"]
    # execute.workspace_clean_argv, in the image the run itself used, on this run's workspace only.
    spec = ex.RunSpec(run_id="r1", workspace=run_dir / "workspace", image="run-dotnet8:local", command=("true",))
    assert helper == ex.workspace_clean_argv(spec, "vrun-r1_clean")
    assert "--network" in helper and helper[helper.index("--network") + 1] == "none"
    assert f"vapula.runner.instance={ex.instance_id(port.work_root)}" in helper
    # "_" cannot be in a run id: the helper's name is no run's container.
    assert not ex._RUN_ID.fullmatch("r1_clean")
    assert docker.containers() == []


@pytest.mark.parametrize("image, allowed, used", [
    ("run-dotnet8:local", ["run-python:local"], "run-python:local"),    # no longer allowed: the default image
    ("", ["run-python:local"], "run-python:local"),                     # a marker from before images were noted
])
def test_the_helper_runs_only_in_an_image_this_runner_allows(make_port, docker, monkeypatch, image, allowed, used):
    port = make_port(images=allowed, default_image="run-python:local")
    run_dir = orphan(port, docker, "r1", image=image, container=False)
    (run_dir / "workspace" / "held").write_text("the run user's\n")
    held_back(monkeypatch)
    (docker.state / "helper-works").touch()
    assert sweeper(port).sweep().directories == ["r1"]
    helper, = [call for call in docker.calls() if call[0] == "run"]
    assert helper[helper.index("sh") + 1] == used


def test_without_an_allowed_image_what_only_the_run_user_can_delete_is_reported_and_tried_again(
        make_port, docker, monkeypatch, caplog):
    port = make_port(images=["run-python:local"], default_image="")
    run_dir = orphan(port, docker, "r1", image="gone:latest")
    (run_dir / "workspace" / "held").write_text("the run user's\n")
    found = sweeper(port)
    with monkeypatch.context() as patched, caplog.at_level(logging.WARNING, logger="vapula_runner"):
        held_back(patched)
        done = found.sweep()
        assert done.containers == ["vrun-r1"] and done.directories == []
        assert done.failures == [f"run directory {run_dir} could not be removed"]
        assert not any(call[0] == "run" for call in docker.calls())
        assert "could not be removed" in caplog.text
        assert found.sweep().failures != []                         # every pass tries
    assert found.sweep().directories == ["r1"]                      # and takes it when it can


def test_a_tree_far_deeper_than_a_path_can_name_never_ends_the_pass(port, docker):
    run_dir = orphan(port, docker, "deep")
    orphan(port, docker, "r2")
    _deep_tree(run_dir / "workspace", 1500)
    try:
        done = sweeper(port).sweep()
        assert "r2" in done.directories and sorted(done.containers) == ["vrun-deep", "vrun-r2"]
        if run_dir.exists():                    # older Pythons cannot remove it: reported, not raised
            assert done.failures and "deep" not in done.directories
    finally:
        if (run_dir / "workspace").exists():
            _remove_deep_tree(run_dir / "workspace", 1500)
            shutil.rmtree(run_dir)
    assert left(port) == ["outputs", "started.log"]


# --- a Docker that fails or hangs --------------------------------------------

def test_without_a_listing_nothing_is_touched_and_the_first_pass_is_still_to_come(port, docker, monkeypatch, caplog):
    orphan(port, docker, "r1")
    found = sweeper(port)
    with caplog.at_level(logging.WARNING, logger="vapula_runner"):
        docker.mode("ps-fails", stderr=f"token={SECRET}")
        assert found.sweep().listed is False
        assert sweep.Sweeper(port.service, docker=[str(port.work_root / "no-such-docker")]).sweep().listed is False
        docker.mode("ps-hangs")
        limit = sweep.LIST_TIMEOUT
        monkeypatch.setattr(sweep, "LIST_TIMEOUT", 0.3)
        began = time.monotonic()
        assert found.sweep().listed is False
        assert time.monotonic() - began < 10
        monkeypatch.setattr(sweep, "LIST_TIMEOUT", limit)
    assert docker.containers() == ["vrun-r1"] and "vrun-r1" in left(port)
    assert "docker could not list the containers" in caplog.text and "docker could not be run" in caplog.text
    assert "did not list the containers within" in caplog.text
    assert SECRET not in caplog.text and "[secret]" in caplog.text
    # Docker answers again: what the crash left still goes at once, however young.
    # The short limit above was only for the hang: a busy machine can take
    # longer than 0.3 s just to start the fake docker.
    docker.mode("exit:0")
    done = found.sweep()
    assert (done.containers, done.directories) == (["vrun-r1"], ["r1"])


def test_a_container_that_cannot_be_removed_keeps_its_directory_and_ends_the_pass_after_a_few(
        port, docker, monkeypatch, caplog):
    for number in range(5):
        orphan(port, docker, f"r{number}")
    monkeypatch.setattr(ex.time, "sleep", lambda seconds: None)     # the wait for a removal to show
    docker.mode("rm-fails", stderr=f"with {SECRET}")
    found = sweeper(port)
    with caplog.at_level(logging.WARNING, logger="vapula_runner"):
        done = found.sweep()
    assert done.containers == [] and done.directories == [] and len(done.failures) == sweep.MAX_FAILURES
    assert len(docker.containers()) == 5 and len(left(port)) == 7   # nothing by path under a live container
    assert not any(call[0] == "run" for call in docker.calls())
    assert SECRET not in caplog.text and SECRET not in " ".join(done.failures)
    docker.mode("exit:0")
    assert len(found.sweep().directories) == 5


def test_a_removal_that_hangs_is_given_up_after_its_time_limit(port, docker, monkeypatch):
    orphan(port, docker, "r1")
    normal = ex._CONTROL_TIMEOUT
    monkeypatch.setattr(ex, "_CONTROL_TIMEOUT", 0.3)
    docker.mode("rm-hangs")
    began = time.monotonic()
    done = sweeper(port).sweep()
    assert time.monotonic() - began < 10
    assert done.directories == [] and "timed out" in done.failures[0] and "vrun-r1" in left(port)
    docker.mode("exit:0")
    # The next sweep has the normal limit: on a loaded host one docker call of the stand-in can
    # take longer than 0.3 s, and the removal would time out again (vap-as8i).
    monkeypatch.setattr(ex, "_CONTROL_TIMEOUT", normal)
    assert sweeper(port).sweep().directories == ["r1"]


def test_a_docker_that_hangs_holds_up_neither_the_data_port_nor_the_stop(port, docker, monkeypatch):
    orphan(port, docker, "r1")
    docker.mode("ps-hangs")
    monkeypatch.setattr(sweep, "LIST_TIMEOUT", 3)
    found = sweep.Sweeper(port.service)
    found.start()
    try:
        began = time.monotonic()
        assert port.call("GET", "/v1/runs/nope", ticket=port.ticket("nope"))[0] == 404
        assert port.run("r2")[0] == 200         # a run starts, runs and ends while the sweeper hangs
        assert time.monotonic() - began < 3
    finally:
        began = time.monotonic()
        found.close(wait=0.2)                   # does not wait for docker
        assert time.monotonic() - began < 2
    found._thread.join(10)
    assert not found._thread.is_alive()
    docker.mode("exit:0")
    assert sweeper(port).sweep().directories == ["r1"]


def test_a_fault_in_a_pass_does_not_end_the_sweeper(make_port, docker, monkeypatch, caplog):
    port = make_port(sweep_interval=1)
    found = sweep.Sweeper(port.service)
    passes = []

    def broken():
        passes.append(len(passes))
        if len(passes) == 1:
            raise RuntimeError("a fault")
        return sweep.Swept()

    monkeypatch.setattr(found, "sweep", broken)
    with caplog.at_level(logging.ERROR, logger="vapula_runner"):
        found.start()
        deadline = time.monotonic() + 10
        while len(passes) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        found.close()
    assert len(passes) >= 2 and not found._thread.is_alive()
    assert "the pass failed; it will be tried again" in caplog.text


def test_closing_stops_a_pass_before_its_next_removal(port, docker, monkeypatch):
    for run_id in ("r1", "r2", "r3"):
        orphan(port, docker, run_id)
    found = sweeper(port)
    reclaim = ex.reclaim

    def stop_after_one(*args, **options):
        found._stop.set()
        return reclaim(*args, **options)

    with monkeypatch.context() as patched:
        patched.setattr(ex, "reclaim", stop_after_one)
        assert found.sweep().directories == ["r1"]
    assert left(port) == ["outputs", "started.log", "vrun-r2", "vrun-r3"]
    found._stop.clear()
    assert sorted(found.sweep().directories) == ["r2", "r3"]


def test_the_thread_sweeps_at_once_then_at_its_interval_and_stops_when_closed(make_port, docker):
    port = make_port(sweep_interval=1, sweep_min_age=0)
    orphan(port, docker, "r1")
    found = sweep.Sweeper(port.service)
    found.start()
    try:
        deadline = time.monotonic() + 10
        while "vrun-r1" in left(port) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert "vrun-r1" not in left(port) and docker.containers() == []
        orphan(port, docker, "r2")              # appears later: the next pass, a second on
        while "vrun-r2" in left(port) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert "vrun-r2" not in left(port)
    finally:
        found.close()
    assert not found._thread.is_alive()


# --- telling the controller --------------------------------------------------

def test_a_run_an_earlier_process_held_is_noted_as_lost_once_and_a_run_of_this_process_never(
        make_port, docker, monkeypatch):
    port = make_port(sweep_min_age=0)
    lost = []
    found = sweeper(port, on_lost=lambda run_id, reason: lost.append((run_id, reason)))
    orphan(port, docker, "r1")                                      # made before this runner started
    orphan(port, docker, "r2", age=-5)                              # made after it started: not a crash's
    docker.add("vrun-r3", "r3", ex.instance_id(port.work_root))     # no directory to date it by
    done = found.sweep()
    assert sorted(done.directories) == ["r1", "r2"] and done.lost == ["r1"]
    assert lost == [("r1", sweep.LOST_REASON)]
    # A run of this process whose clean-up failed has reported its own result.
    with monkeypatch.context() as patched:
        patched.setattr(shutil, "rmtree", lambda *args, **options: None)
        assert port.run("r4")[0] == 200
    marker = port.work_root / "vrun-r4" / ex.RUN_DIR_MARKER
    marker.write_text(json.dumps({**json.loads(marker.read_text()), "created": 1}))
    assert found.sweep().directories == ["r4"] and len(lost) == 1
    # A listener that fails costs the note, not the pass.
    orphan(port, docker, "r5")
    found.on_lost = lambda run_id, reason: 1 / 0
    done = found.sweep()
    assert done.directories == ["r5"] and done.lost == []
    assert sweeper(port).sweep().lost == []                         # nobody to tell: a runner standing alone


def test_the_control_loop_reports_a_lost_run_as_failed_and_never_over_a_result_it_holds(tmp_path):
    from test_control import TOKEN, URL, Runs, Script, record

    settings = config(tmp_path, controller_url=URL, runner_token=TOKEN)
    script = Script()
    loop = control.Control(settings, Runs(), "http://127.0.0.1:8787", controller=script, clock=Clock(),
                           pressure=lambda: None, cores=lambda: None)
    loop.run_ended(record("r1"))
    loop.run_lost("r1", sweep.LOST_REASON)                          # its own result stands
    loop.run_lost("r2", sweep.LOST_REASON + "\nsecond line")
    assert loop.running_runs() == ["r1", "r2"]                      # listed until the controller has them
    loop.step()
    assert script.of("/runs/r1/result")[0]["state"] == "finished"
    lost, = script.of("/runs/r2/result")
    assert lost == {"state": "failed", "reason": sweep.LOST_REASON + "?second line", "timings": {}}
    assert loop.unreported() == []


# --- the daemon --------------------------------------------------------------

def daemon(tmp_path, **changes):
    """The real daemon, with the stand-in docker first on its PATH."""
    state = tmp_path / "docker-state"
    state.mkdir(exist_ok=True)
    tools = tmp_path / "tools"
    tools.mkdir(exist_ok=True)
    (tools / "fake_docker.py").write_text(FAKE_DOCKER)
    (tools / "docker").write_text(f"#!/bin/sh\nexec '{sys.executable}' '{tools / 'fake_docker.py'}' \"$@\"\n")
    (tools / "docker").chmod(0o755)
    path = write_config(tmp_path, default_image="run-python:local", **changes)
    env = {**os.environ, "PATH": f"{tools}{os.pathsep}{os.environ.get('PATH', '')}", "FAKE_DOCKER_STATE": str(state)}
    return subprocess.Popen([sys.executable, "-m", "vapula_runner", "--config", str(path)], stderr=subprocess.PIPE,
                            text=True, cwd=Path(srv.__file__).parent.parent, env=env)


def wait_until(condition, seconds: float = 20) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


def test_a_runner_killed_during_a_run_removes_what_it_left_when_it_starts_again_and_stops_on_sigterm(tmp_path):
    state, work = tmp_path / "docker-state", tmp_path / "work"
    state.mkdir()
    (state / "mode").write_text("hang")
    first = daemon(tmp_path)
    second = None
    try:
        number = int(first.stderr.readline().split(" port ")[1].split(",")[0])
        client = Port.__new__(Port)
        client.port = number
        assert client.run("r1", {"detach": True})[0] == 202
        assert wait_until(lambda: (state / "container-vrun-r1").exists())
        first.kill()                            # kill -9: no clean-up of any kind
        first.wait(timeout=20)
        assert (state / "container-vrun-r1").exists() and (work / "vrun-r1" / "workspace" / "src" / "a.txt").exists()
        # The lock on the work root went with the killed process: the next runner can start.
        second = daemon(tmp_path)
        assert "listening on 127.0.0.1 port " in second.stderr.readline()
        assert wait_until(lambda: not (work / "vrun-r1").exists() and not (state / "container-vrun-r1").exists())
        # While it runs, the work root is its own: another runner there is refused.
        third = daemon(tmp_path)
        refused = third.stderr.read()
        assert third.wait(timeout=20) == 2 and "another runner is using the work root" in refused
        third.stderr.close()
        second.send_signal(signal.SIGTERM)
        rest = second.stderr.read()
        assert second.wait(timeout=20) == 0 and "stopped" in rest and SECRET not in rest
        assert "sweep: removed what no live run owned: containers vrun-r1; run directories of r1" in rest
    finally:
        for process in (first, second):
            if process is not None:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=20)
                process.stderr.close()
    assert sorted(path.name for path in work.iterdir()) in (
        ["outputs", "started.log"], ["image-usage.json", "outputs", "started.log"])
    # The killed runner's `docker start --attach` ends with its container.
    assert wait_until(lambda: (state / "killed-vrun-r1").exists())


# --- with a real container ---------------------------------------------------

VICTIM = r'''
import sys
from vapula_runner import execute as ex

work_root, run_id, image, volume = sys.argv[1:5]
workspace = ex.create_run_dir(work_root, run_id, image)
command = ("mkdir -p out/deep && echo result > out/deep/result.txt && chmod 700 out && "
           "touch ~/.cache/pip/kept && echo started && sleep 300")
spec = ex.RunSpec(run_id=run_id, workspace=workspace, image=image, command=["sh", "-c", command], cpus=1,
                  memory="512m", timeout=600, network="none",
                  caches=[ex.CacheVolume(volume, "/home/worker/.cache/pip")])
for chunk in ex.Run(spec).output():
    sys.stdout.buffer.write(chunk)
    sys.stdout.flush()
'''


def _docker(*args: str) -> str:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=60, check=True).stdout


@needs_run_image
def test_real_runner_death_leaves_a_container_and_a_directory_that_one_sweep_removes_and_the_cache_survives(tmp_path):
    run_id = "t-" + uuid.uuid4().hex[:10]
    name, volume = f"vrun-{run_id}", f"vrun-cache-{run_id}-pip"
    work = tmp_path / "work"
    script = tmp_path / "victim.py"
    script.write_text(VICTIM)
    victim = subprocess.Popen([sys.executable, str(script), str(work), run_id, IMAGE, volume], stdout=subprocess.PIPE,
                              env={**os.environ, "PYTHONPATH": str(Path(srv.__file__).parent.parent)})
    service = None
    try:
        assert victim.stdout.readline() == b"started\n"
        victim.kill()                           # the runner dies; nothing of it cleans up
        victim.wait(timeout=30)
        running = _docker("ps", "--quiet", "--no-trunc", "--filter", f"name=^{name}$").split()
        assert len(running) == 1                # the container outlived it
        run_dir = work / name
        assert (run_dir / "workspace" / "out").stat().st_uid == ex.RUN_UID
        # The runner starts again: a Service that knows no run, and its sweeper.
        service = srv.Service(config(tmp_path, images=[IMAGE], default_image=IMAGE))
        found = sweep.Sweeper(service)
        # It sees the one container of this test's work root and no other on this machine.
        assert found._containers() == [(name, run_id, IMAGE)]
        done = found.sweep()
        assert (done.containers, done.directories, done.failures) == ([name], [run_id], [])
        assert _docker("ps", "--all", "--quiet", "--filter", f"label=vapula.runner.run={run_id}").strip() == ""
        assert not run_dir.exists() and sorted(path.name for path in work.iterdir()) == ["outputs", "started.log"]
        labels = json.loads(_docker("volume", "inspect", volume))[0]["Labels"]
        assert labels == {"vapula.runner": "1", "vapula.runner.kind": "cache"}      # the cache is kept
    finally:
        if victim.poll() is None:
            victim.kill()
            victim.wait(timeout=30)
        victim.stdout.close()
        if service is not None:
            service.stop(0)
        subprocess.run(["docker", "rm", "--force", name], capture_output=True, timeout=60)
        subprocess.run(["docker", "volume", "rm", "--force", volume], capture_output=True, timeout=60)


# --- after the review --------------------------------------------------------

def test_directories_that_can_never_be_removed_do_not_keep_a_later_runs_container_alive(
        make_port, docker, monkeypatch):
    """Three leftovers whose directory cannot go (files of the run user, no image for the helper)
    must not end the pass before the container of a fourth, which may still be running."""
    port = make_port(images=["run-python:local"], default_image="")
    for run_id in ("r1", "r2", "r3"):
        run_dir = orphan(port, docker, run_id, image="gone:latest")
        (run_dir / "workspace" / "held").write_text("the run user's\n")
    orphan(port, docker, "r4")
    orphan(port, docker, "r5", container=False)
    found = sweeper(port)
    with monkeypatch.context() as patched:
        held_back(patched)
        for _ in range(3):                      # in every pass, not only the first
            done = found.sweep()
            assert docker.containers() == []
            assert "vrun-r4" not in left(port) and "vrun-r5" not in left(port)
            assert len(done.failures) == 3
            found._clock.at += 100
    assert sorted(done.containers) == [] and left(port) == ["outputs", "started.log", "vrun-r1", "vrun-r2", "vrun-r3"]
    assert sorted(found.sweep().directories) == ["r1", "r2", "r3"]


def test_containers_are_removed_for_every_leftover_before_any_directory(port, docker, monkeypatch):
    for run_id in ("r1", "r2", "r3"):
        orphan(port, docker, run_id)
    seen = []
    reclaim = ex.reclaim

    def noting(work_root, run_id, *args, **options):
        seen.append((run_id, docker.containers()))
        return reclaim(work_root, run_id, *args, **options)

    monkeypatch.setattr(ex, "reclaim", noting)
    assert sorted(sweeper(port).sweep().directories) == ["r1", "r2", "r3"]
    assert seen == [("r1", []), ("r2", []), ("r3", [])]


def test_a_container_of_a_runs_name_without_this_runners_labels_is_not_removed_and_keeps_its_directory(
        port, docker, caplog):
    foreign = orphan(port, docker, "old", container=False)
    docker.add("vrun-old", labelled=False)                          # somebody else's, of the same name
    wrong = orphan(port, docker, "r2", container=False)
    docker.add("vrun-r2", "r3")                                     # labelled, but as another run's
    (port.work_root / "vrun-r4").mkdir()                            # an empty directory, and a foreign container
    docker.add("vrun-r4", labelled=False)
    found = sweeper(port)
    with caplog.at_level(logging.WARNING, logger="vapula_runner"):
        for _ in range(2):
            done = found.sweep()
            assert (done.containers, done.directories, done.failures) == ([], [], [])
    assert docker.containers() == ["vrun-old", "vrun-r2", "vrun-r4"]
    assert foreign.exists() and wrong.exists() and (port.work_root / "vrun-r4").exists()
    assert not any(call[0] in ("rm", "run", "kill") for call in docker.calls())
    assert caplog.text.count("a container named vrun-old does not carry this runner's labels") == 1
    for name in ("vrun-old", "vrun-r2", "vrun-r4"):
        (docker.state / f"container-{name}").unlink()
    assert sorted(found.sweep().directories) == ["old", "r2", "r4"]  # the name is free: the directories go


def test_a_container_from_before_the_instance_label_goes_with_its_marked_directory(port, docker):
    """Labelled as a runner's and as this run's, without an instance: with the run's marked
    directory in this work root it is this runner's own leftover."""
    orphan(port, docker, "r1", container=False)
    docker.add("vrun-r1", "r1")                                     # no instance label
    docker.add("vrun-r2", "r2")                                     # the same, but no directory here: not ours
    done = sweeper(port).sweep()
    assert done.directories == ["r1"] and docker.containers() == ["vrun-r2"] and "vrun-r1" not in left(port)
    (docker.state / "container-vrun-r2").unlink()


def test_a_docker_that_does_not_say_whose_a_container_is_leaves_the_directory(port, docker, monkeypatch):
    orphan(port, docker, "r1", container=False)
    found = sweeper(port)
    named = found._named
    monkeypatch.setattr(found, "_named", lambda name: None)
    done = found.sweep()
    assert done.directories == [] and len(done.failures) == 1 and "vrun-r1" in left(port)
    monkeypatch.setattr(found, "_named", named)
    assert found.sweep().directories == ["r1"]


def test_a_link_put_in_a_run_directorys_place_just_before_the_removal_is_not_followed(
        port, docker, tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    target = ex.create_run_dir(outside, "r1").parent
    (target / "workspace" / "precious.txt").write_text("precious\n")
    run_dir = orphan(port, docker, "r1", container=False)
    read = ex.read_marker

    def swap(directory):                        # after the sweeper's own check of the path
        marker = read(directory)
        shutil.rmtree(run_dir)
        run_dir.symlink_to(target)
        return marker

    monkeypatch.setattr(ex, "read_marker", swap)
    done = sweeper(port).sweep()
    assert done.directories == [] and done.failures != []
    assert (target / "workspace" / "precious.txt").read_text() == "precious\n" and run_dir.is_symlink()
    assert (target / ex.RUN_DIR_MARKER).exists()
    run_dir.unlink()


def test_a_marker_that_is_a_link_a_pipe_or_too_long_is_no_marker_and_never_waited_for(port, docker, tmp_path):
    real = ex.create_run_dir(tmp_path / "elsewhere", "r1").parent / ex.RUN_DIR_MARKER
    link = orphan(port, docker, "r1", container=False)
    (link / ex.RUN_DIR_MARKER).unlink()
    (link / ex.RUN_DIR_MARKER).symlink_to(real)
    pipe = orphan(port, docker, "r2", container=False)
    (pipe / ex.RUN_DIR_MARKER).unlink()
    os.mkfifo(pipe / ex.RUN_DIR_MARKER)
    long = orphan(port, docker, "r3", container=False)
    marker = json.loads((long / ex.RUN_DIR_MARKER).read_text())
    (long / ex.RUN_DIR_MARKER).write_text(json.dumps({**marker, "padding": "x" * 100000}))
    began = time.monotonic()
    assert [ex.read_marker(path) for path in (link, pipe, long)] == [None, None, None]
    done = sweeper(port).sweep()
    assert time.monotonic() - began < 10
    assert done.directories == [] and left(port) == ["outputs", "started.log", "vrun-r1", "vrun-r2", "vrun-r3"]
    assert real.exists()
    for path in (link, pipe, long):
        shutil.rmtree(path)


def test_the_marker_is_complete_or_absent_and_what_a_crash_before_it_left_is_removed(port, docker, monkeypatch):
    replace, seen = os.replace, []

    def crash(source, target):
        seen.append((json.loads(Path(source).read_text()), os.path.lexists(target)))
        raise OSError(errno.EIO, "the runner died here")

    with monkeypatch.context() as patched:
        patched.setattr(ex.os, "replace", crash)
        with pytest.raises(OSError):
            ex.create_run_dir(port.work_root, "r1", "run-python:local")
    (written, existed), = seen
    assert written["vapula.runner.run"] == "r1" and existed is False       # written whole, under another name
    torn = port.work_root / "vrun-r1"
    assert ex.read_marker(torn) is None and [path.name for path in torn.iterdir()] == [ex.RUN_DIR_MARKER + ".tmp"]
    # What a runner from before the rename could leave: an empty marker, and an empty workspace.
    empty = port.work_root / "vrun-r2"
    (empty / "workspace").mkdir(parents=True)
    (empty / ex.RUN_DIR_MARKER).write_text("")
    # Anything more than that is not the sweeper's to judge.
    more = port.work_root / "vrun-r3"
    (more / "workspace").mkdir(parents=True)
    (more / ex.RUN_DIR_MARKER).write_text("{")
    (more / "workspace" / "data.txt").write_text("whose?\n")
    other = port.work_root / "vrun-r4"
    other.mkdir()
    (other / ex.RUN_DIR_MARKER).symlink_to(more / "workspace" / "data.txt")
    done = sweeper(port).sweep()
    assert sorted(done.directories) == ["r1", "r2"]
    assert left(port) == ["outputs", "started.log", "vrun-r3", "vrun-r4"]
    assert (more / "workspace" / "data.txt").read_text() == "whose?\n"
    assert replace is os.replace
    shutil.rmtree(more)
    shutil.rmtree(other)
    assert ex.read_marker(ex.create_run_dir(port.work_root, "r5").parent)["vapula.runner.run"] == "r5"
    shutil.rmtree(port.work_root / "vrun-r5")


HOLDER = r"""
import os, sys, time
child = os.fork()
if child == 0:
    if sys.argv[1] == "own-session":
        os.setsid()                             # out of reach of a kill of docker's process group
    open(sys.argv[2], "w").write(str(os.getpid()))
    time.sleep(60)                              # holding docker's stdout and stderr open
    os._exit(0)
time.sleep(60)
"""


def _dead(pid: int) -> bool:
    """Gone, or killed and not yet reaped (nothing reaps an orphan where pytest is process 1)."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"
    except (OSError, IndexError):
        return True


@pytest.mark.parametrize("how", ["same-group", "own-session"])
def test_a_docker_whose_child_holds_its_output_open_costs_one_time_limit(tmp_path, monkeypatch, how):
    script, noted = tmp_path / "holder.py", tmp_path / "child"
    script.write_text(HOLDER)
    monkeypatch.setattr(ex, "_KILL_WAIT", 0.5)
    began = time.monotonic()
    child = None
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            ex._docker_call([sys.executable, str(script), how, str(noted)], ["ps"], 1)
        assert time.monotonic() - began < 10
        child = int(noted.read_text())
        if how == "same-group":                 # killed with docker
            assert wait_until(lambda: _dead(child), 5)
    finally:
        if child is None and noted.exists():
            child = int(noted.read_text())
        if child is not None:
            try:
                os.kill(child, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_the_listing_is_bounded_in_the_same_way(port, docker, tmp_path, monkeypatch):
    script, noted = tmp_path / "holder.py", tmp_path / "child"
    script.write_text(HOLDER)
    orphan(port, docker, "r1")
    monkeypatch.setattr(sweep, "LIST_TIMEOUT", 1)
    began = time.monotonic()
    try:
        done = sweep.Sweeper(port.service, docker=[sys.executable, str(script), "same-group", str(noted)]).sweep()
        assert done.listed is False and time.monotonic() - began < 10 and "vrun-r1" in left(port)
    finally:
        if noted.exists():
            try:
                os.kill(int(noted.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass
    assert sweeper(port).sweep().directories == ["r1"]


def test_a_runner_whose_run_did_not_stop_in_time_keeps_the_work_root(tmp_path, docker):
    from test_control import record

    service = srv.Service(config(tmp_path), docker=docker.argv)
    stuck = record("r1")                        # a run still cleaning up: never done
    service._records["r1"] = stuck
    service.stop(0)
    try:
        with pytest.raises(srv.ConfigError, match="another runner is using the work root"):
            srv.Service(config(tmp_path), docker=docker.argv)
    finally:
        held = service._root_lock
        assert held is not None
        os.close(held)                          # what the end of the process does
    srv.Service(config(tmp_path), docker=docker.argv).stop(0)


def test_a_work_root_that_cannot_be_locked_is_said_to_be_that(tmp_path, docker, monkeypatch):
    def refuse(descriptor, how):
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(srv.fcntl, "flock", refuse)
    with pytest.raises(srv.ConfigError, match="cannot be locked .No locks available.*local file system") as refused:
        srv.Service(config(tmp_path), docker=docker.argv)
    assert "another runner" not in str(refused.value)


@needs_run_image
def test_real_docker_lists_by_both_labels_and_tells_whose_a_named_container_is(tmp_path):
    """Two containers made here and never started, labelled with values no other has."""
    unique = uuid.uuid4().hex[:12]
    mine, other, bare = f"vrun-t-{unique}-a", f"vrun-t-{unique}-b", f"vrun-t-{unique}-c"
    service = srv.Service(config(tmp_path, images=[IMAGE], default_image=IMAGE))
    found = sweep.Sweeper(service)
    try:
        _docker("create", "--name", mine, *ex.labels(f"t-{unique}-a", "run", found.instance), IMAGE, "true")
        _docker("create", "--name", other, *ex.labels(f"t-{unique}-b", "run", "0" * 16 + unique), IMAGE, "true")
        _docker("create", "--name", bare, "--label", f"vapula.test={unique}", IMAGE, "true")
        assert found._containers() == [(mine, f"t-{unique}-a", IMAGE)]
        # By name, the instance is not asked for: a runner's label and this run's are.
        assert [found._named(name) for name in (mine, other, bare, f"vrun-t-{unique}-d")] == \
            ["ours", "ours", "other", "absent"]
    finally:
        service.stop(0)
        for name in (mine, other, bare):
            subprocess.run(["docker", "rm", "--force", name], capture_output=True, timeout=60)
