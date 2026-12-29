"""Warm build slots: the request's paths, the slot of a tree, its bounds, and what keeps a warm
run correct.

The unit tests give `Slots` a stand-in for Docker that lives in the test, and a clock the test
moves. The tests at the end start real containers through a real data port and skip when the
run image is not present locally. They touch only volumes that carry the instance label of
their own temporary work root, and check first that no such volume was there before.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

from test_execute import IMAGE, needs_run_image
from test_server import FakeDocker, Port, directory, frames, make_port, member, snapshot, symlink  # noqa: F401
from vapula_runner import execute as ex
from vapula_runner import server as srv
from vapula_runner import warm

assert FakeDocker       # the `docker` fixture below builds on it


# --- the request -------------------------------------------------------------

def test_a_warm_request_is_read():
    found = warm.check({"paths": ["obj", "tests/Core.Tests/bin"], "repo": "fleet/exampleapp", "tree": "a1b2"})
    assert found == warm.WarmRequest(("obj", "tests/Core.Tests/bin"), "fleet/exampleapp", "a1b2", False)
    assert warm.check({"paths": ["obj"], "repo": "r", "tree": "t", "clean": True}).clean is True


@pytest.mark.parametrize("change, reason", [
    ({"paths": []}, "1 to 128"), ({"paths": "obj"}, "1 to 128"), ({"paths": ["p%d" % n for n in range(129)]}, "1 to 128"),
    ({"paths": ["/obj"]}, "plain names"), ({"paths": ["../obj"]}, "inside the tree"),
    ({"paths": ["a/../../obj"]}, "inside the tree"), ({"paths": ["./obj"]}, "inside the tree"),
    ({"paths": ["a//b"]}, "plain names"), ({"paths": ["obj/"]}, "plain names"), ({"paths": [""]}, "plain names"),
    ({"paths": [".git"]}, ".git"), ({"paths": ["sub/.GIT/objects"]}, ".git"),
    ({"paths": ["tests/**/obj"]}, "wildcards"), ({"paths": ["ob?"]}, "wildcards"), ({"paths": ["*"]}, "wildcards"),
    ({"paths": ["a,readonly"]}, "plain names"), ({"paths": ["a b"]}, "plain names"),
    ({"paths": ["a\nb"]}, "plain names"), ({"paths": ["a\0b"]}, "plain names"), ({"paths": ["a=b"]}, "plain names"),
    ({"paths": ['a"b']}, "plain names"), ({"paths": ["é"]}, "plain names"), ({"paths": [7]}, "plain names"),
    ({"paths": ["x" * 256]}, "plain names"), ({"paths": ["/".join("d" * 17)]}, "deep"),
    ({"paths": ["obj", "obj"]}, "twice"), ({"paths": ["obj", "obj/sub"]}, "inside another"),
    ({"paths": ["a/b/c", "a/b"]}, "inside another"),
    ({"repo": ""}, "warm.repo"), ({"repo": "r" * 201}, "warm.repo"), ({"repo": "a\nb"}, "warm.repo"),
    ({"repo": None}, "warm.repo"), ({"tree": ""}, "warm.tree"), ({"tree": "a/b"}, "warm.tree"),
    ({"tree": "t" * 65}, "warm.tree"), ({"tree": None}, "warm.tree"), ({"clean": "yes"}, "warm.clean"),
    ({"volume": "vrun-cache-nuget"}, "an object with"), ({"client": "bob"}, "an object with"),
])
def test_a_warm_request_that_is_not_plain_is_refused(change, reason):
    raw = {key: value for key, value in {"paths": ["obj"], "repo": "fleet/demo", "tree": "t1", **change}.items()
           if value is not None}
    with pytest.raises(ValueError, match=reason):
        warm.check(raw)
    with pytest.raises(ValueError):
        warm.check(["obj"])


def test_a_slot_is_named_for_its_repository_and_keyed_by_client_repository_and_tree():
    name = warm.volume_name("Fleet/ExampleApp", warm.slot_key("alice", "Fleet/ExampleApp", "t1"))
    assert name.startswith("vrun-warm-fleet-exampleapp-") and ex._WARM_VOLUME.fullmatch(name)
    keys = {warm.slot_key(*who) for who in [("alice", "r", "t1"), ("bob", "r", "t1"), ("alice", "r2", "t1"),
                                            ("alice", "r", "t2"), ("alice", 'r","t1', ""), ("alice\0r", "", "t1")]}
    assert len(keys) == 6 and all(len(key) == 32 for key in keys)
    # Whatever a repository calls itself, the name stays one Docker takes, and is never empty.
    for repo in ("../../etc", "a,b=c", "é", "-", "x" * 200, "UPPER case"):
        assert ex._WARM_VOLUME.fullmatch(warm.volume_name(repo, "0" * 32)), repo
        assert len(warm.volume_name(repo, "0" * 32)) <= 83      # far inside what Docker and a file name take
    # 128 bits: the key is all that separates one client's slot from another's on a runner.
    assert warm.KEY_LENGTH == 32 and not ex._WARM_VOLUME.fullmatch("vrun-warm-" + "x" * 300)
    assert warm.subdir("obj") != warm.subdir("bin") and ex._WARM_SUBDIR.fullmatch(warm.subdir("obj"))


# --- mount points in the unpacked snapshot ------------------------------------

def tree(tmp_path, **files) -> Path:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    for path, text in files.items():
        (workspace / path).parent.mkdir(parents=True, exist_ok=True)
        (workspace / path).write_text(text)
    return workspace


def test_mount_points_are_made_as_real_empty_directories(tmp_path):
    workspace = tree(tmp_path, **{"src/a.c": "a", "tests/t.c": "t"})
    (workspace / "build").mkdir()       # empty in the snapshot: the caller ran from it
    for path in (workspace / "tests", workspace):
        os.utime(path, (1234.5, 1234.5))
    warm.mount_points(workspace, ["obj", "tests/Core/bin", "build"], "build")
    # Making them does not change the time of the directories the snapshot brought.
    assert (workspace.stat().st_mtime, (workspace / "tests").stat().st_mtime) == (1234.5, 1234.5)
    assert all((workspace / path).is_dir() and not any((workspace / path).iterdir())
               for path in ("obj", "tests/Core/bin", "build"))


def test_a_warm_path_the_snapshot_holds_files_under_is_refused(tmp_path):
    workspace = tree(tmp_path, **{"bin/tool.sh": "#!/bin/sh\n"})
    with pytest.raises(warm.WarmError, match="holds files in the snapshot"):
        warm.mount_points(workspace, ["obj", "bin"])
    assert (workspace / "bin/tool.sh").read_text() == "#!/bin/sh\n"


def test_a_warm_path_through_a_link_or_a_file_is_refused_and_nothing_is_made_beyond_it(tmp_path):
    workspace = tree(tmp_path, **{"real/keep.txt": "k", "file": "f"})
    (tmp_path / "outside").mkdir()
    (workspace / "door").symlink_to(tmp_path / "outside")
    (workspace / "inner").symlink_to("real")
    for path in ("door/obj", "door", "inner/obj", "file/obj", "file"):
        with pytest.raises(warm.WarmError, match="a file or a link"):
            warm.mount_points(workspace, [path])
    assert list((tmp_path / "outside").iterdir()) == [] and sorted(os.listdir(workspace / "real")) == ["keep.txt"]


def test_a_working_directory_beneath_a_warm_path_is_refused(tmp_path):
    workspace = tree(tmp_path, **{"src/a.c": "a"})
    (workspace / "build/sub").mkdir(parents=True)
    (workspace / "into").symlink_to("build/sub")
    for workdir in ("build/sub", "into"):
        with pytest.raises(warm.WarmError, match="inside the warm path 'build'"):
            warm.mount_points(workspace, ["build"], workdir)
    warm.mount_points(workspace, ["build/sub"], "build")        # above it, or the path itself, is fine
    warm.mount_points(workspace, ["build/sub"], "build/sub")


# --- modification times --------------------------------------------------------

def test_a_new_slot_leaves_every_file_the_time_the_client_sent(tmp_path):
    workspace = tree(tmp_path, **{"a.c": "a", "sub/b.c": "b"})
    os.utime(workspace / "a.c", (100.25, 100.25))
    os.utime(workspace / "sub/b.c", (200, 200))
    kept = warm.stamp(workspace, [("a.c", 100.25, 1), ("sub/b.c", 200, 1)], None, 5000)
    assert kept == {"a.c": [100.25, 1, 100.25], "sub/b.c": [200, 1, 200]}
    assert ((workspace / "a.c").stat().st_mtime, (workspace / "sub/b.c").stat().st_mtime) == (100.25, 200)


def test_a_changed_or_new_file_is_newer_than_all_the_earlier_run_built_and_the_rest_keep_their_time(tmp_path):
    workspace = tree(tmp_path, **{"same.c": "s", "edited.c": "e", "resized.c": "rr", "new.c": "n", "older.c": "o"})
    previous = {"same.c": [100, 1, 100], "edited.c": [100, 1, 100], "resized.c": [100, 1, 100],
                "older.c": [300, 1, 300], "gone.c": [100, 1, 100]}
    # The client's clock is far behind this host's: an edit made during the earlier run has a
    # time before everything that run wrote (say at 4000), and would look built already.
    files = [("same.c", 100, 1), ("edited.c", 150, 1), ("resized.c", 100, 2), ("new.c", 50, 1), ("older.c", 200, 1)]
    for path, mtime, _ in files:
        os.utime(workspace / path, (mtime, mtime))
    kept = warm.stamp(workspace, files, previous, 5000)
    times = {path: (workspace / path).stat().st_mtime for path, _, _ in files}
    assert times == {"same.c": 100, "edited.c": 5000, "resized.c": 5000, "new.c": 5000, "older.c": 5000}
    assert kept["edited.c"] == [150, 1, 5000] and kept["same.c"] == [100, 1, 100] and "gone.c" not in kept
    # The next run: nothing changed on the client, so nothing changes here, not even the file
    # that was given this host's time: a build tool that noted that time finds it again.
    for path, mtime, _ in files:
        os.utime(workspace / path, (mtime, mtime))
    again = warm.stamp(workspace, files, kept, 9000)
    assert {path: (workspace / path).stat().st_mtime for path, _, _ in files} == times and again == kept


def test_stamping_never_follows_a_link(tmp_path):
    workspace = tree(tmp_path, **{"a.c": "a"})
    (tmp_path / "outside.txt").write_text("outside")
    os.utime(tmp_path / "outside.txt", (10, 10))
    (workspace / "link.c").symlink_to(tmp_path / "outside.txt")
    warm.stamp(workspace, [("link.c", 5, 1)], {}, 7000)
    assert (tmp_path / "outside.txt").stat().st_mtime == 10


# --- slots, with a stand-in for Docker -----------------------------------------

class Docker:
    """Volumes with labels, and the two helper containers, as `Slots` calls for them."""

    def __init__(self):
        self.volumes: dict = {}         # name -> labels
        self.dirs: dict = {}            # name -> directories made in the volume's top
        self.calls: list = []
        self.kilobytes: dict = {}       # name -> what du reports
        self.image_id = "sha256:" + "11" * 32
        self.version = "29.9.1"
        self.failing: set = set()       # verbs that fail, such as "volume rm"
        self.stuck: set = set()         # volumes that cannot be removed (a container still uses them)
        self.down = False
        self.removed: list = []

    def __call__(self, args, timeout):
        self.calls.append(list(args))
        if self.down:
            raise subprocess.TimeoutExpired(args, timeout)

        def done(code=0, out="", err=""):
            return subprocess.CompletedProcess(args, code, out, err)

        verb = " ".join(args[:2]) if args[0] in ("volume", "image") else args[0]
        if verb in self.failing:
            return done(1, err="Error response from daemon: it failed")
        if verb == "version":
            return done(out=self.version + "\n")
        if verb == "volume inspect":
            if args[-1] not in self.volumes:
                return done(1, err=f"Error response from daemon: get {args[-1]}: no such volume")
            return done(out=json.dumps(self.volumes[args[-1]] or None) + "\n")
        if verb == "volume create":
            labels = dict(args[index + 1].split("=", 1) for index, word in enumerate(args) if word == "--label")
            self.volumes[args[-1]], self.dirs[args[-1]] = labels, set()
            return done(out=args[-1] + "\n")
        if verb == "volume rm":
            if args[-1] not in self.volumes:
                return done(1, err=f"Error response from daemon: get {args[-1]}: no such volume")
            if args[-1] in self.stuck:
                return done(1, err=f"Error response from daemon: remove {args[-1]}: volume is in use")
            del self.volumes[args[-1]]
            self.removed.append(args[-1])
            return done()
        if verb == "volume ls":
            wanted = [args[index + 1][len("label="):].split("=", 1) for index, word in enumerate(args)
                      if word == "--filter"]
            return done(out="".join(name + "\n" for name, labels in self.volumes.items()
                                    if all(labels.get(key) == value for key, value in wanted)))
        if verb == "image inspect":
            return done(out=self.image_id + "\n") if self.image_id else done(1, err="No such image")
        if verb == "run":
            mount = next(args[index + 1] for index, word in enumerate(args) if word == "--mount")
            volume = mount.split("src=")[1].split(",")[0]
            if "du" in args:
                return done(out=f"{self.kilobytes.get(volume, 4)}\t/warm\n")
            self.dirs[volume] |= set(args[args.index(warm.PREPARE_SCRIPT) + 2:])
            return done()
        raise AssertionError(f"unexpected docker call {args}")

    def verbs(self) -> list:
        return [" ".join(call[:2]) if call[0] in ("volume", "image") else call[0] if call[0] != "run" else
                "run:" + ("du" if "du" in call else "prepare") for call in self.calls]


class Bench:
    def __init__(self, tmp_path: Path, **limits):
        self.work_root = tmp_path / "work"
        self.work_root.mkdir(exist_ok=True)
        self.docker = Docker()
        self.now = 1_000_000.0
        self.mono = 50.0                # the monotonic clock; `later` moves both
        self.limits = limits
        self.workspace = tmp_path / "ws"
        self.workspace.mkdir(exist_ok=True)
        self.runs = 0
        self.slots = self.restart()

    def restart(self) -> warm.Slots:
        self.slots = warm.Slots(self.work_root, clock=lambda: self.now, monotonic=lambda: self.mono,
                                call=self.docker, remove_container=lambda name: "", **self.limits)
        return self.slots

    def later(self, seconds: float) -> None:
        """Time passes, on the wall clock and on the monotonic one alike."""
        self.now += seconds
        self.mono += seconds

    def acquire(self, tree="t1", client="alice", repo="fleet/demo", paths=("obj",), clean=False, image="run-a",
                files=()):
        self.runs += 1
        return self.slots.acquire(f"r{self.runs}", client, image, self.workspace,
                                  warm.WarmRequest(tuple(paths), repo, tree, clean), files)

    def run(self, keep=True, seconds=10, **request) -> dict:
        """One whole run: acquire, time passes, release. What the client is told."""
        lease, info = self.acquire(**request)
        if lease is None:
            return info
        self.now += seconds
        return self.slots.release(lease, keep)

    def volume(self, tree="t1", client="alice", repo="fleet/demo") -> str:
        return warm.volume_name(repo, warm.slot_key(client, repo, tree))


@pytest.fixture
def bench(tmp_path):
    return Bench(tmp_path)


def test_the_first_run_of_a_tree_makes_a_labelled_slot_and_the_second_finds_it(bench):
    lease, info = bench.acquire(paths=("obj", "tests/Core/bin"))
    name = bench.volume()
    assert info == {"state": "new", "kept": False, "bytes": None, "reason": ""} and lease.fresh
    assert bench.docker.volumes == {name: {
        "vapula.runner": "1", "vapula.runner.kind": "warm", "vapula.runner.instance": ex.instance_id(bench.work_root),
        "vapula.runner.warm.repo": "fleet-demo", "vapula.runner.warm.key": warm.slot_key("alice", "fleet/demo", "t1"),
        "vapula.runner.warm.image": "run-a"}}
    assert lease.mounts == (ex.WarmMount(name, warm.subdir("obj"), "obj"),
                            ex.WarmMount(name, warm.subdir("tests/Core/bin"), "tests/Core/bin"))
    assert bench.docker.dirs[name] == {warm.subdir("obj"), warm.subdir("tests/Core/bin")}
    bench.docker.kilobytes[name] = 2048
    assert bench.slots.release(lease, True) == {"state": "new", "kept": True, "bytes": 2048 * 1024, "reason": ""}
    assert bench.slots.held() == {}
    # The second run of the tree: the same volume, nothing made again.
    before = len(bench.docker.calls)
    lease, info = bench.acquire(paths=("obj", "tests/Core/bin"))
    assert info["state"] == "warm" and not lease.fresh and lease.volume == name
    assert bench.docker.verbs()[before:] == ["volume inspect", "image inspect"]      # the version was asked once
    assert bench.docker.verbs().count("version") == 1
    assert bench.slots.release(lease, True)["kept"] is True
    # A path added to the repository file gets its directory; the others are left as they are.
    lease, _ = bench.acquire(paths=("obj", "build"))
    assert bench.docker.dirs[name] == {warm.subdir("obj"), warm.subdir("tests/Core/bin"), warm.subdir("build")}
    prepare = next(call for call in reversed(bench.docker.calls) if call[0] == "run")
    assert prepare[prepare.index(warm.PREPARE_SCRIPT) + 2:] == [warm.subdir("build")]


def test_the_helper_containers_are_bounded_and_see_only_the_volume(bench):
    lease, _ = bench.acquire()
    bench.slots.release(lease, True)
    prepare, measure = [call for call in bench.docker.calls if call[0] == "run"]
    name, instance = bench.volume(), ex.instance_id(bench.work_root)
    common = ["--label", "vapula.runner=1", "--label", "vapula.runner.kind=helper", "--label", "vapula.runner.run=r1",
              "--label", f"vapula.runner.instance={instance}", "--network", "none",
              "--security-opt", "no-new-privileges", "--cap-drop", "ALL",
              "--pids-limit", "64", "--memory", "256m", "--cpus", "1"]
    assert prepare == ["run", "--rm", "--name", "vrun-r1_warm", *common, "--user", "0:0", "--cap-add", "CHOWN",
                       "--mount", f"type=volume,src={name},dst=/warm,volume-nocopy", "--entrypoint", "sh", "run-a",
                       "-c", warm.PREPARE_SCRIPT, "sh", warm.subdir("obj")]
    assert measure == ["run", "--rm", "--name", "vrun-r1_measure", *common, "--user", "0:0",
                       "--cap-add", "DAC_READ_SEARCH", "--read-only",
                       "--mount", f"type=volume,src={name},dst=/warm,readonly,volume-nocopy",
                       "--entrypoint", "du", "run-a", "-sxk", "/warm"]


def test_a_slot_belongs_to_one_client_one_repository_and_one_tree(bench):
    assert bench.run()["kept"] is True
    for other in ({"client": "bob"}, {"tree": "t2"}, {"repo": "fleet/other"}):
        assert bench.run(**other)["state"] == "new", other
    assert len(bench.docker.volumes) == 4 and bench.run()["state"] == "warm"


def test_one_run_holds_a_slot_and_a_second_for_the_same_tree_runs_cold_at_once(bench):
    first, _ = bench.acquire()
    finished = []
    second = threading.Thread(target=lambda: finished.append(bench.acquire()))
    second.start()
    second.join(10)
    assert finished and finished[0][0] is None, "the second run waited for the first"
    assert finished[0][1] == {"state": "cold", "kept": False, "bytes": None,
                              "reason": "another run holds this tree's slot"}
    # Another tree is not held up, and once the first run is over the slot is there again.
    other, _ = bench.acquire(tree="t2")
    assert other is not None
    bench.slots.release(first, True)
    assert bench.acquire()[1]["state"] == "warm"


def test_a_fourth_tree_evicts_the_least_recently_used_slot_of_the_repository(bench):
    for tree in ("t1", "t2", "t3"):
        assert bench.run(tree=tree)["kept"] is True
    assert bench.run(tree="t1")["state"] == "warm"       # t2 is now the one used longest ago
    assert bench.run(repo="fleet/other", tree="t9")["kept"] is True     # another repository has its own three
    assert bench.docker.removed == []
    assert bench.run(tree="t4")["state"] == "new"
    assert bench.docker.removed == [bench.volume("t2")]
    assert sorted(bench.docker.volumes) == sorted([bench.volume("t1"), bench.volume("t3"), bench.volume("t4"),
                                                   bench.volume("t9", repo="fleet/other")])
    assert not (bench.work_root / "warm" / f"{bench.volume('t2')}.files.json").exists()


def test_a_slot_a_run_holds_is_never_evicted_and_with_every_slot_held_the_run_is_cold(bench):
    bench.run(tree="t1")
    bench.run(tree="t2")
    held, _ = bench.acquire(tree="t1")              # the least recently used, and in use
    bench.run(tree="t3")
    assert bench.run(tree="t4")["state"] == "new" and bench.docker.removed == [bench.volume("t2")]
    two, three = bench.acquire(tree="t3")[0], bench.acquire(tree="t4")[0]
    lease, info = bench.acquire(tree="t5")
    assert lease is None and info["reason"] == "all 3 slots of this repository are in use"
    assert bench.docker.removed == [bench.volume("t2")] and bench.volume("t5") not in bench.docker.volumes
    for lease in (held, two, three):
        assert bench.slots.release(lease, True)["kept"] is True


def test_clean_replaces_the_slot_before_the_run(bench):
    bench.run()
    lease, info = bench.acquire(clean=True)
    assert (info["state"], info["reason"], lease.fresh) == ("new", "--clean", True)
    assert bench.docker.removed == [bench.volume()] and bench.volume() in bench.docker.volumes
    assert bench.docker.dirs[bench.volume()] == {warm.subdir("obj")}        # made again in the new volume
    # Clean cannot take a slot from under the run that holds it.
    assert bench.acquire(clean=True)[1]["reason"] == "another run holds this tree's slot"
    assert bench.docker.removed == [bench.volume()]


def test_a_slot_is_replaced_when_the_run_image_changes(bench):
    bench.run(image="run-a")
    assert bench.run(image="run-b") == {"state": "new", "kept": True, "bytes": 4096,
                                        "reason": "the run image changed"}
    # The same name with other contents (a tag pulled again) is another image too.
    bench.docker.image_id = "sha256:" + "22" * 32
    assert bench.run(image="run-b")["reason"] == "the run image changed"
    assert bench.run(image="run-b") == {"state": "warm", "kept": True, "bytes": 4096, "reason": ""}
    assert bench.docker.removed == [bench.volume()] * 2


def test_a_slot_over_its_size_limit_after_a_run_is_deleted_and_the_result_says_so(tmp_path):
    bench = Bench(tmp_path, max_slot_bytes=1 << 20)
    bench.docker.kilobytes[bench.volume()] = 1024
    assert bench.run() == {"state": "new", "kept": True, "bytes": 1 << 20, "reason": ""}
    bench.docker.kilobytes[bench.volume()] = 1025
    info = bench.run()
    assert (info["state"], info["kept"], info["bytes"]) == ("warm", False, 1025 * 1024)
    assert "more than this runner's limit of 1048576" in info["reason"]
    assert bench.docker.volumes == {} and bench.slots.held() == {}
    assert bench.run()["state"] == "new"


def test_a_slot_that_cannot_be_measured_is_deleted(bench):
    bench.docker.failing.add("run")     # the helper fails: prepare for a new slot, du for an old one
    lease, info = bench.acquire()
    assert lease is None and info["reason"] == "the slot's directories could not be made"
    assert bench.docker.volumes == {} and bench.slots.held() == {}
    bench.docker.failing.clear()
    lease, _ = bench.acquire()
    bench.docker.failing.add("run")
    info = bench.slots.release(lease, True)
    assert (info["kept"], info["reason"]) == (False, "the slot's size could not be measured")
    assert bench.docker.volumes == {}


@pytest.mark.parametrize("output", ["", "12\t/other\n", "x\t/warm\n", "1\t/warm\n2\t/warm\n", "-5\t/warm\n",
                                    "9" * 16 + "\t/warm\n"])
def test_only_one_plain_number_from_the_measuring_helper_counts(bench, output):
    bench.slots._call = lambda args, timeout: subprocess.CompletedProcess(args, 0, output, "")
    assert bench.slots.measure("vrun-warm-x-0", "r1", "run-a") is None


def test_a_helper_that_does_not_end_in_time_is_removed_by_name(tmp_path):
    removed = []
    slots = warm.Slots(tmp_path, call=lambda args, timeout: (_ for _ in ()).throw(subprocess.TimeoutExpired(args, timeout)),
                       remove_container=lambda name: removed.append(name) or "")
    assert slots.measure("vrun-warm-x-0", "r7", "run-a") is None and removed == ["vrun-r7_measure"]


def test_what_a_killed_run_built_is_not_kept(bench):
    bench.run()
    info = bench.run(keep=False)
    assert info["kept"] is False and bench.docker.volumes == {}
    assert "run:du" not in bench.docker.verbs()[-3:]        # it is not even measured
    assert bench.run()["state"] == "new"


def test_slots_over_the_hosts_budget_go_least_recently_used_first(tmp_path):
    bench = Bench(tmp_path, budget_bytes=10 << 20, max_slots=5)
    for tree in ("t1", "t2", "t3"):
        bench.docker.kilobytes[bench.volume(tree)] = 3 << 10
        assert bench.run(tree=tree)["kept"] is True
    held, _ = bench.acquire(tree="t1")              # the oldest is in use: it stays
    bench.docker.kilobytes[bench.volume("t4")] = 3 << 10
    assert bench.run(tree="t4")["kept"] is True
    assert bench.docker.removed == [bench.volume("t2")]
    # A slot that is over the budget alone does not survive its own run.
    bench.docker.kilobytes[bench.volume("t5")] = 20 << 10
    info = bench.run(tree="t5")
    assert info["kept"] is False and "budget" in info["reason"] and bench.volume("t5") not in bench.docker.volumes
    assert bench.volume("t1") in bench.docker.volumes
    bench.slots.release(held, True)


def test_a_slot_whose_run_was_cut_off_by_a_dead_runner_is_replaced(bench):
    bench.run()
    bench.acquire()                 # the runner dies here: nothing releases the slot
    bench.restart()
    lease, info = bench.acquire()
    assert lease.fresh and info["reason"] == "its records are missing or a run in it was cut off"
    assert bench.docker.removed == [bench.volume()]


def test_a_slot_without_its_records_is_replaced_not_trusted(bench):
    bench.run()
    (bench.work_root / "warm" / f"{bench.volume()}.files.json").unlink()
    bench.restart()
    assert bench.run()["reason"] == "its list of files is missing"
    (bench.work_root / "warm" / "state.json").write_text("{not json")
    bench.restart()
    assert bench.run()["reason"] == "its records are missing or a run in it was cut off"
    assert bench.run() == {"state": "warm", "kept": True, "bytes": 4096, "reason": ""}


def test_the_list_of_files_goes_from_one_run_of_the_slot_to_the_next(bench):
    (bench.workspace / "a.c").write_text("a")
    (bench.workspace / "b.c").write_text("b")
    for path in ("a.c", "b.c"):
        os.utime(bench.workspace / path, (100, 100))
    assert bench.run(files=[("a.c", 100, 1), ("b.c", 100, 1)], seconds=50)["kept"] is True
    ended = bench.now               # the next run comes at once, and b.c was edited in between
    os.utime(bench.workspace / "b.c", (90, 90))
    lease, _ = bench.acquire(files=[("a.c", 100, 1), ("b.c", 90, 1)])
    assert (bench.workspace / "a.c").stat().st_mtime == 100
    # Later than the end of the earlier run by this host's clock, even when the clock has not
    # moved on (or went back), and only just: not ahead of what this run is about to build.
    given = lease.files["b.c"][2]
    assert ended < given <= ended + 0.001 and (bench.workspace / "b.c").stat().st_mtime == pytest.approx(given, abs=1e-5)
    assert lease.files == {"a.c": [100, 1, 100], "b.c": [90, 1, given]}
    bench.slots.release(lease, True)
    bench.now += 30
    os.utime(bench.workspace / "b.c", (95, 95))
    assert bench.acquire(files=[("a.c", 100, 1), ("b.c", 95, 1)])[0].files["b.c"] == [95, 1, bench.now]


def test_only_this_runners_own_volumes_are_ever_listed_or_removed(bench):
    instance = ex.instance_id(bench.work_root)
    name = bench.volume()
    foreign = {"vapula.runner": "1", "vapula.runner.kind": "warm", "vapula.runner.instance": "another-runner",
               "vapula.runner.warm.repo": "fleet-demo", "vapula.runner.warm.image": "run-a"}
    for labels in (foreign, {}, {"vapula.runner": "1", "vapula.runner.kind": "cache"}):
        bench.docker.volumes = {name: dict(labels)}
        lease, info = bench.acquire(clean=True)
        assert lease is None and info["reason"] == "a volume with the slot's name is not this runner's"
    # Other runners' slots of the repository do not count against this runner's three, and are not evicted.
    bench.docker.volumes = {f"vrun-warm-fleet-demo-{index:016d}": dict(foreign) for index in range(5)}
    bench.docker.volumes["vrun-cache-nuget"] = {"vapula.runner": "1", "vapula.runner.kind": "cache"}
    for tree in ("t1", "t2", "t3", "t4"):
        assert bench.run(tree=tree)["kept"] is True
    assert bench.docker.removed == [bench.volume("t1")] and len(bench.docker.volumes) == 9
    for call in bench.docker.calls:
        if call[:2] == ["volume", "ls"]:
            assert f"label=vapula.runner.instance={instance}" in call and "label=vapula.runner.kind=warm" in call


def test_a_docker_that_does_not_answer_means_a_cold_run_never_a_failed_one(bench):
    bench.docker.down = True
    lease, info = bench.acquire()
    assert lease is None and info["state"] == "cold" and bench.slots.held() == {}
    bench.docker.down = False
    lease, _ = bench.acquire()
    bench.docker.down = True
    assert bench.slots.release(lease, True)["kept"] is False and bench.slots.held() == {}
    # What could not be deleted is not used as it is the next time.
    bench.docker.down = False
    assert bench.acquire()[0].fresh and bench.docker.removed == [bench.volume()]


def test_a_slot_that_cannot_be_removed_is_never_used_as_it_is(bench):
    bench.run()
    bench.docker.failing.add("volume rm")
    lease, info = bench.acquire(clean=True)
    assert lease is None and info["reason"] == "the slot must be replaced and could not be removed"
    lease, info = bench.acquire()           # not clean, and still not the old contents
    assert lease is None and info["state"] == "cold"
    bench.docker.failing.clear()
    assert bench.acquire()[0].fresh


@pytest.mark.parametrize("version", ["25.0.5", "20.10.24", "", "podman", "x.y"])
def test_a_docker_that_cannot_mount_one_directory_of_a_volume_means_cold_runs(bench, version):
    bench.docker.version = version
    lease, info = bench.acquire()
    assert lease is None and info["reason"] == "warm slots need Docker 26 or later on the host"
    assert [call[0] for call in bench.docker.calls] == ["version"]
    bench.docker.version = "26.0.0"         # upgraded: asked again, and then no more
    assert bench.run()["kept"] is True and bench.run()["state"] == "warm"
    assert [call[0] for call in bench.docker.calls].count("version") == 2


def test_warm_slots_can_be_switched_off(tmp_path):
    bench = Bench(tmp_path, max_slots=0)
    lease, info = bench.acquire()
    assert lease is None and info["reason"] == "warm slots are off on this runner" and bench.docker.calls == []


# --- the docker command line ---------------------------------------------------

def test_the_container_gets_each_warm_path_as_one_directory_of_the_volume(tmp_path):
    workspace = ex.create_run_dir(tmp_path / "work", "r1")
    (workspace / "src").mkdir()
    (workspace / "tests/Core/obj").mkdir(parents=True)
    (workspace / "obj").mkdir()
    mounts = [ex.WarmMount("vrun-warm-demo-0123", "aa11", "obj"), ex.WarmMount("vrun-warm-demo-0123", "bb22", "tests/Core/obj")]
    spec = ex.RunSpec(run_id="r1", workspace=workspace, image="run-a", command=["make"], warm=mounts, workdir="src")
    ex.validate(spec)
    argv = ex.create_argv(spec)
    at = argv.index(f"type=bind,src={workspace},dst=/workspace")
    assert argv[at + 1:at + 5] == [
        "--mount", "type=volume,src=vrun-warm-demo-0123,dst=/workspace/obj,volume-subpath=aa11,volume-nocopy",
        "--mount", "type=volume,src=vrun-warm-demo-0123,dst=/workspace/tests/Core/obj,volume-subpath=bb22,volume-nocopy"]


@pytest.mark.parametrize("mount, reason", [
    (ex.WarmMount("vrun-cache-nuget", "aa", "obj"), "not named vrun-warm"),
    (ex.WarmMount("/etc", "aa", "obj"), "not named vrun-warm"),
    (ex.WarmMount("vrun-warm-x,readonly", "aa", "obj"), "not named vrun-warm"),
    (ex.WarmMount("vrun-warm-x", "../up", "obj"), "plain name"),
    (ex.WarmMount("vrun-warm-x", "a/b", "obj"), "plain name"),
    (ex.WarmMount("vrun-warm-x", "aa", "../obj"), "plain relative path"),
    (ex.WarmMount("vrun-warm-x", "aa", "/obj"), "plain relative path"),
    (ex.WarmMount("vrun-warm-x", "aa", "obj,dst=/etc"), "plain relative path"),
    (ex.WarmMount("vrun-warm-x", "aa", "missing"), "not a real directory"),
    (ex.WarmMount("vrun-warm-x", "aa", "link"), "not a real directory"),
    (ex.WarmMount("vrun-warm-x", "aa", "src/a.txt"), "not a real directory"),
])
def test_a_warm_mount_that_is_not_plain_never_reaches_docker(tmp_path, mount, reason):
    workspace = ex.create_run_dir(tmp_path / "work", "r1")
    (workspace / "obj").mkdir()
    (workspace / "src").mkdir()
    (workspace / "src/a.txt").write_text("a")
    (workspace / "link").symlink_to("obj")
    with pytest.raises(ex.SpecError, match=reason):
        ex.validate(ex.RunSpec(run_id="r1", workspace=workspace, image="run-a", command=["make"], warm=[mount]))


def test_warm_mounts_do_not_overlap_and_the_working_directory_is_not_beneath_one(tmp_path):
    workspace = ex.create_run_dir(tmp_path / "work", "r1")
    (workspace / "obj/sub").mkdir(parents=True)

    def spec(*targets, workdir=""):
        return ex.RunSpec(run_id="r1", workspace=workspace, image="run-a", command=["make"], workdir=workdir,
                          warm=[ex.WarmMount("vrun-warm-x", f"d{index}", target) for index, target in enumerate(targets)])

    for targets in (("obj", "obj"), ("obj", "obj/sub"), ("obj/sub", "obj")):
        with pytest.raises(ex.SpecError, match="twice or lies inside"):
            ex.validate(spec(*targets))
    with pytest.raises(ex.SpecError, match="inside the warm path"):
        ex.validate(spec("obj", workdir="obj/sub"))
    ex.validate(spec("obj", workdir="obj"))


# --- through the data port, with a stand-in docker ------------------------------

WARM = {"paths": ["obj"], "repo": "fleet/demo", "tree": "t1"}


@pytest.fixture
def docker(tmp_path, monkeypatch):
    return FakeDocker(tmp_path, monkeypatch)


@pytest.fixture
def port(tmp_path, docker):
    made = Port(tmp_path, docker.argv)
    yield made
    made.stop()
    assert made.left_behind() == [] and docker.containers() == []


def final_frame(data: bytes) -> dict:
    return json.loads(frames(data)[-1][1])


def test_a_warm_run_mounts_the_slot_and_says_what_became_of_it(port, docker, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_DU", "100")
    status, data = port.run("r1", {"warm": WARM})
    assert status == 200
    name = warm.volume_name("fleet/demo", warm.slot_key("alice", "fleet/demo", "t1"))
    assert final_frame(data)["warm"] == {"state": "new", "kept": True, "bytes": 102400, "reason": ""}
    create = next(call for call in docker.calls() if call[0] == "create")
    assert f"type=volume,src={name},dst=/workspace/obj,volume-subpath={warm.subdir('obj')},volume-nocopy" in create
    # The slot is measured only once the run's own container is gone.
    verbs = [("du" if "du" in call else "prepare") if call[0] == "run" else " ".join(call[:2]) if call[0] in
             ("volume", "image") else call[0] for call in docker.calls()]
    assert verbs.index("start") < verbs.index("rm") < verbs.index("du")
    status, data = port.run("r2", {"warm": WARM})
    assert final_frame(data)["warm"] == {"state": "warm", "kept": True, "bytes": 102400, "reason": ""}
    # A request without warm paths says nothing about slots, as before.
    assert "warm" not in final_frame(port.run("r3")[1])
    # Status says the same as the final frame did.
    assert port.call("GET", "/v1/runs/r2", ticket=port.ticket("r2"))[1]["warm"]["state"] == "warm"


def test_the_slot_is_keyed_by_the_tickets_client_not_by_anything_in_the_request(port, docker):
    for run_id, client in (("r1", "alice"), ("r2", "mallory")):
        request = {"command": ["pytest", "-q"], "warm": WARM}
        status, data = port.call("POST", f"/v1/runs/{run_id}", body=srv_small(), request=request,
                                 ticket=port.ticket(run_id, client=client, request=request))
        assert status == 200 and final_frame(data)["warm"]["state"] == "new"
    volumes = sorted(path.name[len("labels-"):] for path in docker.state.glob("labels-*"))
    assert volumes == sorted(warm.volume_name("fleet/demo", warm.slot_key(client, "fleet/demo", "t1"))
                             for client in ("alice", "mallory"))


def srv_small() -> bytes:
    return snapshot(directory("src"), member("src/a.txt", b"a\n"))


@pytest.mark.parametrize("bad, reason", [
    ({"paths": ["../obj"]}, "inside the tree"), ({"paths": ["tests/**/obj"]}, "wildcards"),
    ({"paths": ["obj"], "volume": "vrun-cache-nuget"}, "an object with"), ("obj", "an object with"),
    ({"paths": ["obj,src=/"]}, "plain names"),
])
def test_a_request_with_unusable_warm_paths_is_refused_before_anything_is_made(port, docker, bad, reason):
    status, data = port.run("r1", {"warm": {**WARM, **bad} if isinstance(bad, dict) else bad})
    assert status == 400 and reason in data["error"]
    assert docker.calls() == [] and port.service._records == {}


def test_a_snapshot_that_holds_files_under_a_warm_path_is_refused(port, docker):
    data = snapshot(member("src/a.txt", b"a"), member("obj/old.o", b"o"))
    status, answer = port.run("r1", {"warm": WARM}, data=data)
    assert status == 400 and "holds files in the snapshot" in answer["error"]
    linked = snapshot(directory("real"), symlink("obj", "real"))
    status, answer = port.run("r2", {"warm": WARM}, data=linked)
    assert status == 400 and "a file or a link" in answer["error"]
    status, answer = port.run("r3", {"warm": WARM, "workdir": "obj/deep"}, data=snapshot(directory("obj/deep")))
    assert status == 400 and "inside the warm path" in answer["error"]
    assert docker.calls() == [] and port.wait_gone("r3")


def test_a_second_run_for_a_tree_whose_slot_is_held_runs_cold(port, docker, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_SECONDS", "1.5")
    first = threading.Thread(target=port.run, args=("r1", {"warm": WARM}))
    first.start()
    try:
        assert wait_for(lambda: port.service.slots.held())
        status, data = port.run("r2", {"warm": WARM})
        assert final_frame(data)["warm"] == {"state": "cold", "kept": False, "bytes": None,
                                             "reason": "another run holds this tree's slot"}
        create = next(call for call in docker.calls() if call[0] == "create" and "vrun-r2" in call)
        assert not any("volume-subpath" in word for word in create)
    finally:
        first.join()


def wait_for(condition, seconds=10) -> bool:
    done = threading.Event()
    for _ in range(int(seconds / 0.02)):
        if condition():
            return True
        done.wait(0.02)
    return False


def test_a_cancelled_or_failed_run_does_not_keep_what_it_built(port, docker):
    assert final_frame(port.run("r1", {"warm": WARM})[1])["warm"]["kept"] is True
    docker.mode("hang")
    status, _ = port.run("r2", {"warm": WARM, "timeout": 0.3})
    record = port.wait("r2")
    assert record.outcome == "timeout" and record.warm["kept"] is False
    assert "did not end by itself" in record.warm["reason"]
    assert list(docker.state.glob("labels-vrun-warm-*")) == []
    docker.mode("create-fails")
    port.run("r3", {"warm": WARM})
    assert port.wait("r3").warm["kept"] is False and list(docker.state.glob("labels-vrun-warm-*")) == []


# --- a cancel while the slot is prepared ------------------------------------------

def preparing(port, docker, run_id="r1"):
    """A run whose slot's helper container does not end: (the thread of its request, its answer)."""
    docker.mode("prepare-hangs")
    answer = []
    thread = threading.Thread(target=lambda: answer.append(port.run(run_id, {"warm": WARM})))
    thread.start()
    assert wait_for(lambda: (docker.state / f"container-vrun-{run_id}_warm").exists()), "the helper never started"
    return thread, answer


def no_slot_is_left(port, docker) -> bool:
    return (list(docker.state.glob("labels-vrun-warm-*")) == [] and port.service.slots.held() == {}
            and port.service.slots._slots() == {})


def test_a_cancel_while_the_slot_is_prepared_removes_the_helper_at_once_and_keeps_no_slot(port, docker):
    thread, answer = preparing(port, docker)
    began = time.monotonic()
    assert port.service.cancel_run("r1")
    record = port.wait("r1")
    thread.join(20)
    # Not at the end of the helper's time limit, which is the run's create timeout (15 minutes).
    assert time.monotonic() - began < 15
    assert (record.outcome, record.exit_status) == ("cancelled", 137)
    assert record.warm == {"state": "cold", "kept": False, "bytes": None,
                           "reason": "the run was cancelled while its slot was prepared"}
    assert final_frame(answer[0][1])["warm"] == record.warm
    # The helper was removed by name; the run's own container was never made.
    assert ["rm", "--force", "vrun-r1_warm"] in docker.calls() and docker.containers() == []
    assert "create" not in docker.verbs() and "start" not in docker.verbs()
    assert no_slot_is_left(port, docker) and record.clean is True
    # The tree's next run gets a new slot, as after any run that was cut off.
    docker.mode("exit:0")
    assert final_frame(port.run("r2", {"warm": WARM})[1])["warm"]["state"] == "new"


def test_a_cancel_while_a_new_path_is_added_to_an_old_slot_deletes_the_slot(port, docker):
    assert final_frame(port.run("r1", {"warm": WARM})[1])["warm"]["kept"] is True
    docker.mode("prepare-hangs")
    answer = []
    request = {"warm": {**WARM, "paths": ["obj", "build"]}}
    thread = threading.Thread(target=lambda: answer.append(port.run("r2", request)))
    thread.start()
    assert wait_for(lambda: (docker.state / "container-vrun-r2_warm").exists())
    assert port.service.cancel_run("r2")
    record = port.wait("r2")
    thread.join(20)
    assert record.warm["kept"] is False and "cancelled" in record.warm["reason"]
    assert no_slot_is_left(port, docker) and docker.containers() == []


def test_a_runner_that_stops_while_a_slot_is_prepared_does_not_wait_for_the_helper(tmp_path, docker):
    port = Port(tmp_path, docker.argv)
    stopped = False
    try:
        thread, _ = preparing(port, docker)
        began = time.monotonic()
        port.stop()             # as SIGTERM does: every run is cancelled and waited for
        stopped = True
        thread.join(20)
        assert time.monotonic() - began < 15
        assert docker.containers() == [] and list(docker.state.glob("labels-vrun-warm-*")) == []
        assert port.left_behind() == []
    finally:
        if not stopped:
            port.service.cancel_run("r1")
            port.stop()


def test_a_client_that_disconnects_while_the_slot_is_prepared_cancels_the_run(make_port, docker):
    import socket
    from test_server import SMALL, head
    port = make_port(keepalive=0.1)         # the runner notices a client that is gone at its next keep-alive
    docker.mode("prepare-hangs")
    connection = socket.create_connection(("127.0.0.1", port.port), timeout=10)
    connection.sendall(head(port, "r1", len(SMALL), {"command": ["pytest", "-q"], "warm": WARM}) + SMALL)
    assert wait_for(lambda: (docker.state / "container-vrun-r1_warm").exists())
    connection.close()
    record = port.wait("r1")
    assert record.warm["kept"] is False and "cancelled" in record.warm["reason"]
    assert docker.containers() == [] and no_slot_is_left(port, docker)


def test_a_run_cancelled_before_its_slot_is_asked_for_starts_no_helper(bench):
    cancelled = threading.Event()
    cancelled.set()
    lease, info = bench.slots.acquire("r1", "alice", "run-a", bench.workspace,
                                      warm.WarmRequest(("obj",), "fleet/demo", "t1"), cancelled=cancelled)
    assert lease is None and info["reason"] == "the run was cancelled while its slot was prepared"
    assert "run:prepare" not in bench.docker.verbs() and bench.docker.volumes == {} and bench.slots.held() == {}


def test_a_docker_command_is_ended_with_its_process_group_as_soon_as_it_is_cancelled(tmp_path):
    script = tmp_path / "slow.py"
    script.write_text("import os, subprocess, sys, time\n"
                      "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
                      "open(sys.argv[1], 'w').write(f'{os.getpid()} {child.pid}')\ntime.sleep(120)\n")
    cancelled = threading.Event()
    threading.Thread(target=lambda: wait_for(lambda: (tmp_path / "pids").exists()
                                             and len((tmp_path / "pids").read_text().split()) == 2)
                     and cancelled.set()).start()
    began = time.monotonic()
    with pytest.raises(ex.Interrupted):
        ex._docker_call([sys.executable, str(script)], [str(tmp_path / "pids")], 100, cancelled)
    assert time.monotonic() - began < 30

    def ended(pid: int) -> bool:
        try:
            return open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[0] == "Z"
        except OSError:
            return True         # gone, also between two looks

    for pid in map(int, (tmp_path / "pids").read_text().split()):
        assert wait_for(lambda: ended(pid))
    # Without a cancel it is as before: the answer, or the time limit.
    done = ex._docker_call([sys.executable, "-c"], ["print('ok')"], 30, threading.Event())
    assert (done.returncode, done.stdout) == (0, "ok\n")
    with pytest.raises(subprocess.TimeoutExpired):
        ex._docker_call([sys.executable, "-c"], ["import time; time.sleep(60)"], 0.3, threading.Event())


def test_the_warm_limits_are_configuration(tmp_path):
    from test_server import config
    found = config(tmp_path)
    assert (found.warm_max_slots, found.warm_max_slot_bytes, found.warm_budget_bytes) == (3, 5 << 30, 40 << 30)
    assert config(tmp_path, warm_max_slots=0).warm_max_slots == 0
    assert found.warm_max_total_slots == 64 and config(tmp_path, warm_max_total_slots=5).warm_max_total_slots == 5
    assert srv.Service(config(tmp_path, warm_max_total_slots=7)).slots.max_total_slots == 7
    for bad in ({"warm_max_slots": -1}, {"warm_max_slots": 1.5}, {"warm_max_slot_bytes": 0}, {"warm_budget_bytes": "40g"},
                {"warm_max_total_slots": 0}, {"warm_max_total_slots": 2.5}, {"warm_max_total_slots": True}):
        with pytest.raises(srv.ConfigError):
            config(tmp_path, **bad)


# --- with real containers --------------------------------------------------------

def _volumes(*filters: str) -> list:
    args = [word for item in filters for word in ("--filter", item)]
    return subprocess.run(["docker", "volume", "ls", "--quiet", *args], capture_output=True, text=True, timeout=120,
                          check=True).stdout.split()


@pytest.fixture
def real(tmp_path):
    """A real data port whose slots are its own: every volume it makes carries the instance of
    this test's work root, and only volumes with that label are removed afterwards."""
    instance = ex.instance_id(tmp_path / "work")
    mine = f"label={ex.INSTANCE_LABEL}={instance}"
    assert _volumes(mine) == [], "a volume with this test's instance label was there before the test"
    port = Port(tmp_path, ex.DOCKER, images=[IMAGE], default_image=IMAGE, max_cpus=2, default_cpus=1,
                default_memory="512m", warm_max_slot_bytes=8 << 20)
    port.repo = "vapula-test/" + uuid.uuid4().hex[:10]
    port.volumes = lambda: sorted(_volumes(mine))
    try:
        yield port
    finally:
        port.stop()
        for volume in _volumes(mine):
            assert volume.startswith("vrun-warm-vapula-test-")
            subprocess.run(["docker", "volume", "rm", volume], capture_output=True, timeout=120)
        containers = subprocess.run(["docker", "ps", "--all", "--quiet", "--filter", mine], capture_output=True,
                                    text=True, timeout=120).stdout.strip()
        assert (containers, _volumes(mine), port.left_behind()) == ("", [], [])


def real_run(port, script: str, tree: str = "t1", clean: bool = False, paths=("obj", "deep/out"), files=()):
    run_id = "t-" + uuid.uuid4().hex[:10]
    request = {"command": ["sh", "-c", script], "network": "none", "timeout": 60,
               "warm": {"paths": list(paths), "repo": port.repo, "tree": tree, **({"clean": True} if clean else {})}}
    data = snapshot(member("src/main.c", b"int main;\n", mtime=1_600_000_000), *files)
    status, body = port.run(run_id, request, data=data)
    assert status == 200, body
    found = frames(body)
    final = json.loads(found[-1][1])
    assert final["clean"] is True, final
    return b"".join(payload for kind, payload in found if kind == b"O").decode(), final


@needs_run_image
def test_real_slot_is_kept_per_tree_emptied_by_clean_and_the_fourth_tree_evicts_the_oldest(real):
    write = "id -u; echo built > obj/out.o && echo deep > deep/out/d.o && stat -c '%u %a' obj && echo wrote"
    text, final = real_run(real, write)
    assert "wrote" in text and text.splitlines()[0] == "10001", text
    assert (final["warm"]["state"], final["warm"]["kept"]) == ("new", True) and final["warm"]["bytes"] > 0
    first = real.volumes()
    assert len(first) == 1 and first[0].startswith("vrun-warm-vapula-test-")
    # The same tree sees what the earlier run built, in both paths; the source is fresh.
    text, final = real_run(real, "cat obj/out.o deep/out/d.o src/main.c; ls /workspace")
    assert text.splitlines()[:3] == ["built", "deep", "int main;"] and final["warm"]["state"] == "warm"
    # Another tree of the same repository does not.
    text, final = real_run(real, "ls obj deep/out | wc -l; echo other > obj/out.o", tree="t2")
    assert text.split()[0] == "3" and final["warm"]["state"] == "new"       # two headings and a blank line: nothing in either
    assert len(real.volumes()) == 2
    # --clean empties it before the run.
    text, final = real_run(real, "ls obj | wc -l; echo again > obj/out.o", clean=True)
    assert text.split()[0] == "0" and (final["warm"]["state"], final["warm"]["reason"]) == ("new", "--clean")
    # A third tree fits; the fourth evicts the least recently used, which is t2.
    real_run(real, "true", tree="t3")
    assert len(real.volumes()) == 3
    key = warm.slot_key("alice", real.repo, "t2")
    assert any(name.endswith(key) for name in real.volumes())
    real_run(real, "true", tree="t4")
    assert len(real.volumes()) == 3 and not any(name.endswith(key) for name in real.volumes())
    text, _ = real_run(real, "cat obj/out.o")
    assert text == "again\n"


@needs_run_image
def test_real_slot_survives_what_a_run_plants_in_it_and_an_oversized_one_is_deleted(real):
    # A link out of the slot, a directory closed to its owner, and a tree far deeper than a path
    # can name: none of it reaches the host, the size is still found, and the next run is unharmed.
    plant = ("ln -s /etc obj/etc && ln -s / obj/root && mkdir obj/locked && echo x > obj/locked/f && "
             "chmod 000 obj/locked && python3 -c \"import os\nos.chdir('obj')\nfor _ in range(1200):\n"
             "    os.mkdir('d'); os.chdir('d')\" && rmdir obj 2>&1; mv obj elsewhere 2>&1; echo planted")
    text, final = real_run(real, plant)
    assert "planted" in text and "busy" in text.lower(), text      # the mount point itself cannot be moved or removed
    assert final["warm"]["kept"] is True and final["warm"]["bytes"] > 1200 * 4096
    text, final = real_run(real, "readlink obj/etc; ls obj/etc/hostname >/dev/null && echo the-containers-own-etc; "
                                 "dd if=/dev/zero of=obj/big bs=1M count=9 2>/dev/null; echo filled")
    assert "the-containers-own-etc" in text and "filled" in text
    assert final["warm"]["kept"] is False and "more than this runner's limit" in final["warm"]["reason"]
    assert real.volumes() == []
    text, final = real_run(real, "ls obj | wc -l")
    assert text.strip() == "0" and final["warm"]["state"] == "new"


@needs_run_image
def test_real_edit_made_during_a_run_is_seen_as_newer_than_what_that_run_built(real):
    source = member("in.txt", b"one\n", mtime=1_600_000_000)
    build = "if [ obj/out -nt in.txt ]; then echo up-to-date; else cp in.txt obj/out; echo rebuilt; fi; cat obj/out"
    assert real_run(real, build, files=[source], paths=("obj",))[0] == "rebuilt\none\n"
    assert real_run(real, build, files=[source], paths=("obj",))[0] == "up-to-date\none\n"
    # Edited on a client whose clock is years behind this host's: by its own time the file is
    # older than the output, and a build that trusted that time would test the old contents.
    edited = member("in.txt", b"two\n", mtime=1_600_000_500)
    assert real_run(real, build, files=[edited], paths=("obj",))[0] == "rebuilt\ntwo\n"
    assert real_run(real, build, files=[edited], paths=("obj",))[0] == "up-to-date\ntwo\n"


# --- what a heartbeat lists (vap-oq6f.45) -------------------------------------

def test_the_slots_are_listed_for_the_heartbeat_by_key_with_whether_a_run_holds_them(bench):
    assert bench.slots.reported() == []
    bench.run(tree="t1")
    bench.later(60)
    lease, _ = bench.acquire(tree="t2")
    key = {tree: warm.slot_key("alice", "fleet/demo", tree) for tree in ("t1", "t2")}
    assert bench.volume("t2").endswith(key["t2"]) and len(key["t2"]) == 32
    # The most lately used first; one a run holds is not free, and is free again once released.
    assert bench.slots.reported() == [{"key": key["t2"], "free": False}, {"key": key["t1"], "free": True}]
    bench.slots.release(lease, True)
    assert bench.slots.reported() == [{"key": key["t2"], "free": True}, {"key": key["t1"], "free": True}]
    bench.slots.release(bench.acquire(tree="t1")[0], False)     # a run that was cut off: the slot is deleted
    assert bench.slots.reported() == [{"key": key["t2"], "free": True}]
    assert bench.restart().reported() == [{"key": key["t2"], "free": True}]


def test_the_list_never_waits_for_a_slot_that_is_being_made_and_never_asks_docker(bench):
    lease, _ = bench.acquire(tree="t1")
    calls = len(bench.docker.calls)
    listed = bench.slots.reported()
    with bench.slots._lock:                 # as while `acquire` waits for a helper container
        answered = []
        thread = threading.Thread(target=lambda: answered.append(bench.slots.reported()))
        thread.start()
        thread.join(5)
        assert answered == [listed] == [[{"key": warm.slot_key("alice", "fleet/demo", "t1"), "free": False}]]
    assert len(bench.docker.calls) == calls
    listed[0]["free"] = True                # the caller's copy: the next list is not changed by it
    assert bench.slots.reported()[0]["free"] is False
    bench.slots.release(lease, True)


def test_at_most_64_slots_are_listed_the_most_lately_used(tmp_path):
    bench = Bench(tmp_path, max_slots=100)
    for number in range(70):
        bench.run(tree=f"t{number}")
        bench.later(1)
    listed = bench.slots.reported()
    assert len(listed) == warm.MAX_REPORTED == 64
    assert [entry["key"] for entry in listed] == [warm.slot_key("alice", "fleet/demo", f"t{number}")
                                                  for number in range(69, 5, -1)]
    assert all(set(entry) == {"key", "free"} and entry["free"] is True for entry in listed)


# --- found in review ------------------------------------------------------------

def slot_records(bench) -> dict:
    return json.loads((bench.work_root / "warm" / "state.json").read_text())["slots"]


def damage(bench, volume: str, **changes) -> None:
    """Change what the records on disk say of *volume*, as a runner that died left them."""
    path = bench.work_root / "warm" / "state.json"
    found = json.loads(path.read_text())
    found["slots"][volume].update(changes)
    path.write_text(json.dumps(found))


def two_files(bench, **times) -> list:
    files = []
    for path in ("a.c", "b.c"):
        (bench.workspace / path).write_text(path)
        os.utime(bench.workspace / path, (times.get(path[0], 100),) * 2)
        files.append((path, times.get(path[0], 100), 3))
    return files


def test_a_clock_stepped_back_between_kept_runs_never_stamps_a_change_older_than_what_was_built(bench):
    assert bench.run(files=two_files(bench), seconds=50)["kept"] is True
    ended = bench.now                       # everything the first run built is no later than this
    bench.now -= 3600                       # the host's clock is set back an hour
    lease, _ = bench.acquire(files=two_files(bench))        # nothing changed: nothing is rebuilt
    bench.now += 10
    assert bench.slots.release(lease, True)["kept"] is True
    assert slot_records(bench)[bench.volume()]["last_end"] >= ended     # the end of a run never moves back
    lease, _ = bench.acquire(files=two_files(bench, b=90))  # b.c was edited
    first = lease.files["b.c"][2]
    assert first > ended and (bench.workspace / "b.c").stat().st_mtime == pytest.approx(first, abs=1e-5)
    assert lease.files["a.c"] == [100, 3, 100]
    bench.now += 10
    assert bench.slots.release(lease, True)["kept"] is True
    # And each later change is later again, whatever the clock says meanwhile.
    second = bench.acquire(files=two_files(bench, b=80))[0].files["b.c"][2]
    assert second > first and bench.now < ended


def test_a_file_changed_while_the_tree_ran_cold_on_another_host_is_seen_as_changed_on_return(bench):
    assert bench.run(files=two_files(bench), seconds=50)["kept"] is True
    ended = bench.now
    # The next run of the tree went to another host, cold, with b.c edited; this runner never
    # saw that snapshot. The client's clock is behind: the edit carries a time before the build.
    bench.later(600)
    lease, info = bench.acquire(files=two_files(bench, b=120))
    assert info["state"] == "warm" and lease.files["a.c"] == [100, 3, 100]
    assert lease.files["b.c"] == [120, 3, bench.now] and bench.now > ended
    assert (bench.workspace / "b.c").stat().st_mtime == bench.now


def test_the_image_recorded_for_a_slot_is_the_one_found_before_the_run_not_after_it(bench):
    before = bench.docker.image_id
    lease, _ = bench.acquire()
    assert lease.image_id == before
    bench.docker.image_id = "sha256:" + "22" * 32       # the tag is moved to another image during the run
    seen = len(bench.docker.calls)
    assert bench.slots.release(lease, True)["kept"] is True
    assert "image inspect" not in bench.docker.verbs()[seen:]
    assert slot_records(bench)[bench.volume()]["image_id"] == before
    # What the run built was built with the first image: the next run does not take it for the second's.
    lease, info = bench.acquire()
    assert lease.fresh and info["reason"] == "the run image changed"


def test_an_image_docker_cannot_name_before_the_run_means_the_slot_is_not_kept(bench):
    bench.docker.image_id = ""
    lease, _ = bench.acquire()
    assert lease is not None and lease.image_id == ""
    info = bench.slots.release(lease, True)
    assert info["kept"] is False and bench.docker.volumes == {}


@pytest.mark.parametrize("wrong", [{"dirs": 5}, {"dirs": None}, {"dirs": {"a": 1}}, {"last_end": "soon"}])
def test_a_damaged_record_never_leaves_its_slot_held(bench, wrong):
    bench.run()
    damage(bench, bench.volume(), **wrong)
    bench.restart()
    lease, info = bench.acquire()
    assert bench.slots.held() == ({} if lease is None else {bench.volume(): lease.run_id})
    if lease is None:
        # Not trusted, and gone: the next run of the tree starts a new slot.
        assert info["state"] == "cold" and bench.docker.volumes == {}
        lease, info = bench.acquire()
        assert lease.fresh
    bench.slots.release(lease, True)
    assert bench.slots.held() == {}


def test_a_fault_while_a_slot_is_prepared_drops_the_hold_whatever_it_is(bench, monkeypatch):
    class Stop(BaseException):
        pass

    def stamp(*arguments):
        raise Stop()
    monkeypatch.setattr(warm, "stamp", stamp)
    with pytest.raises(Stop):
        bench.acquire()
    assert bench.slots.held() == {}
    monkeypatch.undo()
    assert bench.acquire()[0].fresh         # what was left is replaced, not used


def test_at_start_up_the_slots_a_dead_runner_left_in_use_or_unremoved_are_deleted(tmp_path):
    bench = Bench(tmp_path, max_slots=10)
    bench.docker.kilobytes[bench.volume("kept")] = 1 << 10
    bench.run(tree="kept")
    for tree in ("cut", "stuck", "other"):
        bench.docker.kilobytes[bench.volume(tree)] = 1 << 10
        bench.run(tree=tree)
    bench.acquire(tree="cut")                   # the runner dies while this run holds the slot
    damage(bench, bench.volume("stuck"), spoiled=True)
    damage(bench, bench.volume("other"), busy="r9")
    bench.docker.volumes[bench.volume("other")] = {"vapula.runner": "1", "vapula.runner.kind": "warm",
                                                   "vapula.runner.instance": "another-runner"}
    slots = bench.restart()
    assert slots.total_bytes() == 4 << 20       # what the records say before anything is looked at
    assert sorted(slots.recover()) == sorted([bench.volume("cut"), bench.volume("stuck")])
    # Each removal read the labels first: a volume that is not this runner's stays, whatever the records say.
    assert set(bench.docker.volumes) == {bench.volume("kept"), bench.volume("other")}
    assert bench.docker.removed[-2:] != [] and bench.volume("other") not in bench.docker.removed
    assert set(slot_records(bench)) == {bench.volume("kept"), bench.volume("other")}
    assert slots.total_bytes() == 2 << 20 and slots.held() == {}
    assert slots.recover() == []                # nothing left that this runner may remove
    assert bench.acquire(tree="kept")[1]["state"] == "warm"


def test_start_up_does_not_wait_long_for_a_docker_that_does_not_answer(bench):
    for number in range(8):
        bench.run(tree=f"t{number}", repo=f"fleet/r{number}")
    for number in range(8):
        damage(bench, bench.volume(f"t{number}", repo=f"fleet/r{number}"), busy="r0")
    slots = bench.restart()
    bench.docker.down = True
    bench.docker.calls.clear()
    assert slots.recover() == [] and len(bench.docker.calls) <= 3
    bench.docker.down = False
    assert len(bench.docker.volumes) == 8       # still there, still not trusted
    assert bench.acquire(tree="t0", repo="fleet/r0")[0].fresh


def test_the_runner_keeps_at_most_its_cap_of_slots_whatever_the_repositories_are_called(tmp_path):
    bench = Bench(tmp_path, max_total_slots=5)
    for number in range(9):
        assert bench.run(tree="t", repo=f"client-text-{number}")["kept"] is True
        bench.later(1)
    assert sorted(bench.docker.volumes) == sorted(bench.volume("t", repo=f"client-text-{number}")
                                                  for number in range(4, 9))
    assert len(slot_records(bench)) == 5
    # The least recently used free one goes; one a run holds never does.
    held, _ = bench.acquire(tree="t", repo="client-text-4")
    bench.run(tree="t", repo="one-more")
    assert bench.volume("t", repo="client-text-4") in bench.docker.volumes
    assert bench.volume("t", repo="client-text-5") not in bench.docker.volumes
    bench.slots.release(held, True)


def test_with_every_slot_of_the_runner_held_a_run_for_a_new_tree_is_cold(tmp_path):
    bench = Bench(tmp_path, max_total_slots=2)
    leases = [bench.acquire(tree="t", repo=f"r{number}")[0] for number in range(2)]
    lease, info = bench.acquire(tree="t", repo="r2")
    assert lease is None and info == {"state": "cold", "kept": False, "bytes": None,
                                      "reason": "all 2 warm slots of this runner are in use"}
    assert bench.acquire(tree="t2", repo="r0")[0] is None       # the cap of the runner, not of one repository
    assert len(bench.docker.volumes) == 2 and bench.docker.removed == []
    for held in leases:
        bench.slots.release(held, True)
    assert bench.acquire(tree="t", repo="r2")[0].fresh


def test_far_more_volumes_than_the_cap_are_brought_down_a_few_at_a_time_and_meanwhile_runs_are_cold(tmp_path):
    bench = Bench(tmp_path, max_total_slots=64)
    labels = {"vapula.runner": "1", "vapula.runner.kind": "warm", "vapula.runner.instance": bench.slots.instance}
    for number in range(4200):                  # as after lost records, or a cap that was lowered
        bench.docker.volumes[f"vrun-warm-r{number}-{number:032x}"] = dict(labels)
    lease, info = bench.acquire()
    assert lease is None and info["reason"] == "this runner holds more warm slots than it may keep"
    assert len(bench.docker.removed) == warm.MAX_PRUNED and len(bench.docker.volumes) == 4200 - warm.MAX_PRUNED
    bench.docker.volumes = dict(list(bench.docker.volumes.items())[:70])
    assert bench.acquire()[0].fresh and len(bench.docker.volumes) == 64


def test_a_slot_that_cannot_be_removed_does_not_keep_the_cap_from_the_next_one(tmp_path):
    bench = Bench(tmp_path, max_total_slots=3)
    for number in range(3):
        bench.run(tree="t", repo=f"r{number}")
        bench.later(1)
    bench.docker.stuck.add(bench.volume("t", repo="r0"))
    assert bench.run(tree="t", repo="r3")["kept"] is True
    assert bench.volume("t", repo="r1") not in bench.docker.volumes
    assert slot_records(bench)[bench.volume("t", repo="r0")]["spoiled"] is True


def test_a_slot_that_cannot_be_removed_does_not_keep_the_budget_from_the_next_one(tmp_path):
    bench = Bench(tmp_path, budget_bytes=5 << 20)
    for number in range(2):
        bench.docker.kilobytes[bench.volume("t", repo=f"r{number}")] = 2 << 10
        bench.run(tree="t", repo=f"r{number}")
        bench.later(1)
    bench.docker.stuck.add(bench.volume("t", repo="r0"))
    bench.docker.kilobytes[bench.volume("t", repo="r2")] = 2 << 10
    assert bench.run(tree="t", repo="r2")["kept"] is True      # r0 could not go, so r1 went, and r2 stays
    assert set(bench.docker.volumes) == {bench.volume("t", repo="r0"), bench.volume("t", repo="r2")}


# --- a short disk under Docker's own directory ------------------------------------------

def test_a_warm_run_is_cold_while_the_disk_docker_keeps_its_volumes_on_is_short(tmp_path, docker, monkeypatch):
    from types import SimpleNamespace
    root = tmp_path / "docker-root"
    root.mkdir()
    monkeypatch.setenv("FAKE_DOCKER_ROOT", str(root))
    port = Port(tmp_path, docker.argv, prune_min_free_bytes=1 << 40)
    try:
        assert port.service.docker_root is None
        assert port.service.find_docker_root() == root and port.service.docker_root == root
        assert [call for call in docker.calls() if call[0] == "info"] == [["info", "--format", "{{.DockerRootDir}}"]]
        free = {str(root): 1 << 50, str(port.service.work_root): 1 << 50}
        monkeypatch.setattr(srv.disk.shutil, "disk_usage", lambda path: SimpleNamespace(free=free[str(path)]))
        asked = []
        port.service.disk_short = lambda: asked.append(1)
        assert final_frame(port.run("r1", {"warm": WARM})[1])["warm"]["state"] == "new" and asked == []
        free[str(root)] = (1 << 40) - 1
        status, data = port.run("r2", {"warm": WARM})
        final = final_frame(data)
        assert (status, final["exit_status"], asked) == (200, 0, [1])       # the run itself goes on
        assert final["warm"] == {"state": "cold", "kept": False, "bytes": None,
                                 "reason": "this host is short of disk space for kept build directories"}
        assert not any("volume-subpath" in word for call in docker.calls() if "vrun-r2" in call for word in call)
        assert port.service.slots.held() == {} and len(_slot_volumes(docker)) == 1     # the slot is left as it was
        assert port.run("r3")[0] == 200 and asked == [1, 1]                # a run without warm paths: only asks
        # The work root's disk alone being short asks for a pass and costs the run nothing:
        # slots are not kept there.
        free[str(root)], free[str(port.service.work_root)] = 1 << 50, 0
        assert final_frame(port.run("r4", {"warm": WARM})[1])["warm"]["state"] == "warm" and asked == [1, 1, 1]
    finally:
        port.stop()


def _slot_volumes(docker) -> list:
    return sorted(path.name for path in docker.state.glob("volume-vrun-warm-*"))


@pytest.mark.parametrize("said, mode", [("relative/path", "exit:0"), ("", "exit:0"), ("/no/such/directory/anywhere", "exit:0"),
                                        ("/var/lib/docker", "info-fails"), ("/a\n/b", "exit:0")])
def test_without_a_local_directory_from_docker_the_work_roots_disk_decides(tmp_path, docker, monkeypatch, said, mode):
    from types import SimpleNamespace
    monkeypatch.setenv("FAKE_DOCKER_ROOT", said)
    monkeypatch.setenv("FAKE_DOCKER_MODE", mode)
    port = Port(tmp_path, docker.argv, prune_min_free_bytes=1 << 40)
    try:
        assert port.service.find_docker_root() is None and port.service.docker_root is None
        monkeypatch.setenv("FAKE_DOCKER_MODE", "exit:0")
        monkeypatch.setattr(srv.disk.shutil, "disk_usage", lambda path: SimpleNamespace(free=0))
        final = final_frame(port.run("r1", {"warm": WARM})[1])
        assert final["warm"]["state"] == "cold" and "short of disk space" in final["warm"]["reason"]
    finally:
        port.stop()


def test_a_disk_that_cannot_be_read_never_costs_a_run_its_slot(tmp_path, docker, monkeypatch):
    port = Port(tmp_path, docker.argv, prune_min_free_bytes=1 << 40)
    try:
        monkeypatch.setattr(srv.disk.shutil, "disk_usage", lambda path: (_ for _ in ()).throw(OSError(5, "I/O")))
        assert final_frame(port.run("r1", {"warm": WARM})[1])["warm"]["state"] == "new"
    finally:
        port.stop()


def test_watchdog_stops_a_run_whose_held_slot_passes_max_slot_bytes(tmp_path, docker, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_MODE", "hangs")
    monkeypatch.setenv("FAKE_DOCKER_DU", "2048")     # 2 MiB in KiB
    port = Port(tmp_path, docker.argv, warm_max_slot_bytes=1 << 20)
    port.service.slots.watch_interval = 0.05
    try:
        final = final_frame(port.run("r1", {"warm": WARM})[1])
        assert final["outcome"] == "cancelled"
        assert "passed the 1048576-byte limit" in final["error"]
        assert port.service.slots.reported() == []
    finally:
        port.stop()


@needs_run_image
def test_real_watchdog_stops_a_run_writing_past_max_slot_bytes(tmp_path):
    port = Port(tmp_path, ex.DOCKER, warm_max_slot_bytes=1 << 20, images=["run-python:local"])
    port.service.slots.watch_interval = 0.2
    try:
        # Write 4 MiB into the warm directory `obj`, then sleep until the watchdog stops it.
        data = snapshot(directory("obj"), member("go.sh", b"dd if=/dev/zero of=obj/big.bin bs=1048576 count=4; sleep 30\n", mode=0o755))
        status, body = port.run("r1", {"command": ["sh", "go.sh"], "image": "run-python:local",
                                       "network": "none", "timeout": 30, "warm": WARM}, data=data)
        assert status == 200
        final = final_frame(body)
        assert final["outcome"] == "cancelled"
        assert "passed the 1048576-byte limit" in final["error"]
        assert port.service.slots.reported() == []
    finally:
        port.stop()
