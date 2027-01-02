"""The runner's execution core: the docker command lines, and clean-up on every way out.

The unit tests drive a stand-in `docker` program, so they need no Docker. The
container tests at the end start real containers from a run image
(runner/images) and skip when it is not present locally; they never pull.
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

from vapula_runner import execute as ex

# Records every call and plays a container: `start --attach` prints, then
# exits or waits to be killed, as FAKE_DOCKER_MODE says.
FAKE_DOCKER = r'''
import json, os, subprocess, sys, time
from pathlib import Path

state = Path(os.environ["FAKE_DOCKER_STATE"])
mode = os.environ.get("FAKE_DOCKER_MODE", "exit:0")
args = sys.argv[1:]
with open(state / "log", "a") as log:
    log.write(json.dumps(args) + "\n")

def named():
    return args[args.index("--name") + 1]

def given(flag):
    return [args[index + 1] for index, word in enumerate(args[:-1]) if word == flag]

if args[:2] == ["volume", "inspect"]:
    if mode == "inspect-fails":
        sys.exit("Error response from daemon: the daemon is busy")
    if not (state / ("volume-" + args[-1])).exists():
        sys.exit("Error response from daemon: get " + args[-1] + ": no such volume")
    if "json" in given("--format")[0]:      # the labels, as warm.py asks for them
        labels = state / ("labels-" + args[-1])
        print(labels.read_text() if labels.exists() else "null")
    else:
        print((state / ("volume-" + args[-1])).read_text())
elif args[:2] == ["volume", "create"]:
    (state / ("volume-" + args[-1])).write_text("1" if "vapula.runner=1" in args else "")
    (state / ("labels-" + args[-1])).write_text(json.dumps(dict(label.split("=", 1) for label in given("--label"))))
elif args[:2] == ["volume", "rm"]:
    if mode == "volume-in-use":
        sys.exit("Error response from daemon: remove " + args[-1] + ": volume is in use")
    (state / ("volume-" + args[-1])).unlink()
    (state / ("labels-" + args[-1])).unlink(missing_ok=True)
elif args[:2] == ["volume", "ls"]:
    wanted = [item[len("label="):].split("=", 1) for item in given("--filter")]
    for path in sorted(state.glob("labels-*")):
        labels = json.loads(path.read_text())
        if all(labels.get(key) == value for key, value in wanted):
            print(path.name[len("labels-"):])
elif args[:1] == ["info"]:
    if mode == "info-fails":
        sys.exit("Cannot connect to the Docker daemon")
    print(os.environ.get("FAKE_DOCKER_ROOT", "/var/lib/docker"))
elif args[:1] == ["version"]:
    print(os.environ.get("FAKE_DOCKER_VERSION", "29.9.1"))
elif args[:2] == ["image", "inspect"]:
    print(os.environ.get("FAKE_DOCKER_IMAGE_ID", "sha256:" + "ab" * 32))
elif args[0] == "create":
    if mode == "create-fails":
        sys.exit("Error response from daemon: no such image")
    (state / ("container-" + named())).touch()
    print(os.environ.get("FAKE_DOCKER_CONTAINER_ID", ""))    # the new container's id, as docker prints it
elif args[0] == "start":
    name = args[-1]
    sys.stdout.write("out\n"); sys.stdout.flush()
    sys.stderr.write("err\n"); sys.stderr.flush()
    status = 137
    if mode == "detach:0":
        # Simulates `docker start --attach` exiting 0 while the container stays alive (vap-k4ax).
        sys.exit(0)
    if mode.startswith("exit:"):
        time.sleep(float(os.environ.get("FAKE_DOCKER_SECONDS", "0")))     # how long the command takes
        status = int(mode[5:])
    else:
        while not (state / ("killed-" + name)).exists():
            time.sleep(0.02)
    (state / ("container-" + name)).unlink(missing_ok=True)   # --rm
    sys.exit(status)
elif args[0] == "kill":
    (state / ("killed-" + args[-1])).touch()
elif args[0] == "rm":
    (state / ("killed-" + args[-1])).touch()
    (state / ("container-" + args[-1])).unlink(missing_ok=True)
elif args[0] == "ps":
    name = args[-1].removeprefix("name=^").removesuffix("$")
    if (state / ("container-" + name)).exists():
        print(name)
elif args[0] == "run":
    if mode == "init-fails" and "chown" in args:
        sys.exit("chown: not permitted")
    if mode == "init-fails-foreign" and "chown" in args:
        # The helper fails, and by now the volume of that name is somebody else's.
        volume = next(word for word in args if word.startswith("type=volume")).split("src=")[1].split(",")[0]
        (state / ("volume-" + volume)).write_text("")
        sys.exit("chown: not permitted")
    if mode == "prepare-hangs" and "du" not in args and "--name" in args:
        # A helper container that does not end (its image is being pulled, Docker is slow): it
        # is there until it is removed by name, whatever becomes of this client.
        (state / ("container-" + named())).touch()
        while not (state / ("killed-" + named())).exists():
            time.sleep(0.02)
    if any(a.endswith(",dst=/workspace,readonly") for a in args) and "-c" in args:
        src = next(a for a in args if a.endswith(",dst=/workspace,readonly")).split("src=", 1)[1].split(",", 1)[0]
        script = args[args.index("-c") + 1].replace("/workspace", src)
        sys.exit(subprocess.run(["sh", "-c", script], stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr).returncode)
    if "du" in args:                        # the helper that measures a warm slot, in kilobytes
        print(os.environ.get("FAKE_DOCKER_DU", "8") + "\t/warm")
'''


class Fake:
    """A stand-in docker and the run directory of one run."""

    def __init__(self, tmp_path: Path, monkeypatch, mode: str = "exit:0"):
        self.state = tmp_path / "docker-state"
        self.state.mkdir()
        script = tmp_path / "fake_docker.py"
        script.write_text(FAKE_DOCKER)
        monkeypatch.setenv("FAKE_DOCKER_STATE", str(self.state))
        monkeypatch.setenv("FAKE_DOCKER_MODE", mode)
        self.docker = [sys.executable, str(script)]
        self.work_root = tmp_path / "work"
        self.workspace = ex.create_run_dir(self.work_root, "r1")
        (self.workspace / "src").mkdir()
        (self.workspace / "src" / "a.txt").write_text("a\n")

    def spec(self, **changes) -> ex.RunSpec:
        fields = dict(run_id="r1", workspace=self.workspace, image="run-python:local",
                      command=["pytest", "-q"], gid=1000)
        fields.update(changes)
        return ex.RunSpec(**fields)

    def calls(self) -> list[list[str]]:
        log = self.state / "log"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def verbs(self) -> list[str]:
        return [" ".join(call[:2]) if call[0] == "volume" else call[0] for call in self.calls()]

    def left_behind(self) -> list[str]:
        return sorted(path.name for path in self.state.glob("container-*")) + \
            sorted(path.name for path in self.work_root.iterdir())


@pytest.fixture
def fake(tmp_path, monkeypatch):
    return Fake(tmp_path, monkeypatch)


HOME_TMPFS = "rw,exec,nosuid,nodev,size=1g,uid=10001,gid=10001,mode=700"
LABELS = ["--label", "vapula.runner=1", "--label", "vapula.runner.kind={}", "--label", "vapula.runner.run=r1"]


def labels(kind, fake=None):
    """The labels of a container; with *fake*, also the instance of its work root."""
    instance = ["--label", f"vapula.runner.instance={ex.instance_id(fake.work_root)}"] if fake else []
    return [word.format(kind) for word in LABELS] + instance


def test_the_instance_is_a_short_hash_of_the_resolved_work_root(tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    (tmp_path / "link").symlink_to(first)
    assert ex.instance_id(first) == ex.instance_id(tmp_path / "link") == ex.instance_id(str(first) + "/")
    assert ex.instance_id(first) != ex.instance_id(second)
    assert len(ex.instance_id(first)) == 16 and set(ex.instance_id(first)) <= set("0123456789abcdef")
    # A cache volume belongs to the host and carries no instance.
    assert ex.labels(None, "cache") == ["--label", "vapula.runner=1", "--label", "vapula.runner.kind=cache"]


# --- the docker command lines ------------------------------------------------

def test_create_argv_is_the_whole_boundary(fake):
    spec = fake.spec(command=["sh", "-c", "echo $HOME; rm -rf /"], workdir="src", cpus=8, memory="12g",
                     timeout=60, network="none")
    assert ex.create_argv(spec) == [
        "create", "--rm", "--name", "vrun-r1", *labels("run", fake),
        "--network", "none",
        "--user", "10001:1000",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--pids-limit", "1024", "--memory", "12g", "--shm-size", "12g", "--cpus", "8",
        "--ulimit", "core=0",
        "--log-driver", "none",
        "--tmpfs", f"/home/worker:{HOME_TMPFS}",
        "--mount", f"type=bind,src={fake.workspace},dst=/workspace",
        "--workdir", "/workspace/src",
        "run-python:local", "sh", "-c", "echo $HOME; rm -rf /",
    ]


def test_create_argv_gives_a_gpu_only_when_the_spec_names_one(fake):
    # vap-xm42: --gpus comes right before the working directory; nothing else changes.
    plain = ex.create_argv(fake.spec())
    with_gpu = ex.create_argv(fake.spec(gpus="all"))
    at = with_gpu.index("--gpus")
    assert with_gpu[at:at + 2] == ["--gpus", "all"] and with_gpu[at + 2] == "--workdir"
    assert with_gpu[:at] + with_gpu[at + 2:] == plain and "--gpus" not in plain


def test_a_gpus_value_that_is_not_a_device_list_is_refused(fake):
    for value in ("all --privileged", "device=0;rm", "--device=/dev/mem"):
        with pytest.raises(ex.SpecError, match="gpus"):
            ex.validate(fake.spec(gpus=value))


def test_create_argv_marks_the_unpacked_git_worktree_safe_for_the_container_user(fake):
    (fake.workspace / ".git").mkdir()
    argv = ex.create_argv(fake.spec())
    assert [argv[index + 1] for index, flag in enumerate(argv) if flag == "--env"] == [
        "GIT_CONFIG_COUNT=1", "GIT_CONFIG_KEY_0=safe.directory", "GIT_CONFIG_VALUE_0=/workspace",
    ]


def test_create_argv_mounts_caches_and_owns_the_directories_above_them(fake):
    spec = fake.spec(cpus=0.5, caches=[
        ex.CacheVolume("vrun-cache-nuget", "/home/worker/.nuget/packages"),
        ex.CacheVolume("vrun-cache-pip", "/home/worker/.cache/pip"),
        ex.CacheVolume("vrun-cache-all", "/home/worker/.cache"),
        ex.CacheVolume("vrun-cache-deep", "/home/worker/.local/share/tool/cache"),
    ])
    argv = ex.create_argv(spec)
    start = argv.index("--tmpfs")
    assert argv[start:argv.index("--workdir")] == [
        "--tmpfs", f"/home/worker:{HOME_TMPFS}",
        # ~/.cache is itself a volume, so it gets no tmpfs.
        "--tmpfs", f"/home/worker/.local:{HOME_TMPFS}",
        "--tmpfs", f"/home/worker/.local/share:{HOME_TMPFS}",
        "--tmpfs", f"/home/worker/.local/share/tool:{HOME_TMPFS}",
        "--tmpfs", f"/home/worker/.nuget:{HOME_TMPFS}",
        "--mount", "type=volume,src=vrun-cache-nuget,dst=/home/worker/.nuget/packages",
        "--mount", "type=volume,src=vrun-cache-pip,dst=/home/worker/.cache/pip",
        "--mount", "type=volume,src=vrun-cache-all,dst=/home/worker/.cache",
        "--mount", "type=volume,src=vrun-cache-deep,dst=/home/worker/.local/share/tool/cache",
        "--mount", f"type=bind,src={fake.workspace},dst=/workspace",
    ]
    assert argv[argv.index("--cpus") + 1] == "0.5"
    assert argv[argv.index("--workdir") + 1] == "/workspace"


def test_the_container_group_defaults_to_the_runners_own(fake):
    argv = ex.create_argv(fake.spec(gid=None))
    assert argv[argv.index("--user") + 1] == f"10001:{os.getgid()}"


def test_helper_argvs(fake):
    spec = fake.spec()
    assert ex.volume_init_argv(spec, "vrun-cache-pip", "vrun-r1_init0") == [
        "run", "--rm", "--name", "vrun-r1_init0", *labels("helper", fake),
        "--network", "none", "--user", "0:0",
        "--cap-drop", "ALL", "--cap-add", "CHOWN", "--security-opt", "no-new-privileges",
        "--pids-limit", "64", "--memory", "256m", "--cpus", "1",
        "--mount", "type=volume,src=vrun-cache-pip,dst=/cache",
        "--entrypoint", "chown", "run-python:local", "10001:10001", "/cache",
    ]
    assert ex.workspace_clean_argv(spec, "vrun-r1_clean") == [
        "run", "--rm", "--name", "vrun-r1_clean", *labels("helper", fake),
        "--network", "none", "--user", "10001:1000",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--pids-limit", "64", "--memory", "256m", "--cpus", "1",
        "--mount", f"type=bind,src={fake.workspace},dst=/workspace",
        "--entrypoint", "sh", "run-python:local", "-c", ex._EMPTY_WORKSPACE,
    ]


# --- what is refused ---------------------------------------------------------

@pytest.mark.parametrize("workdir", ["/etc", "..", "src/../..", "../r1", "src/../../x", "a\nb", "a\0b"])
def test_a_working_directory_that_leaves_the_tree_is_refused(fake, workdir):
    with pytest.raises(ex.SpecError):
        ex.workdir_in_container(fake.workspace, workdir)


def test_a_working_directory_through_a_link_or_missing_is_refused(fake, tmp_path):
    (fake.workspace / "out").symlink_to(tmp_path)
    (fake.workspace / "in").symlink_to("src")
    with pytest.raises(ex.SpecError, match="link"):
        ex.workdir_in_container(fake.workspace, "out")
    with pytest.raises(ex.SpecError, match="not a directory"):
        ex.workdir_in_container(fake.workspace, "nowhere")
    with pytest.raises(ex.SpecError, match="not a directory"):
        ex.workdir_in_container(fake.workspace, "src/a.txt")
    assert ex.workdir_in_container(fake.workspace, "in") == "/workspace/src"
    assert ex.workdir_in_container(fake.workspace, "") == "/workspace"
    assert ex.workdir_in_container(fake.workspace, "./src/") == "/workspace/src"


@pytest.mark.parametrize("changes", [
    {"command": "pytest -q"}, {"command": []}, {"command": [""]}, {"command": ["a", 1]},
    {"image": "--privileged"}, {"image": ""}, {"image": "a b"},
    {"network": "host"}, {"network": "container:other"}, {"network": ""},
    {"cpus": 0}, {"cpus": "4"}, {"cpus": True}, {"memory": "lots"}, {"memory": "-1"}, {"memory": 8},
    {"timeout": 0}, {"timeout": None}, {"pids_limit": 0}, {"gid": -1},
    {"run_id": "R1"}, {"run_id": "../r1"}, {"workdir": ".."},
    {"caches": [ex.CacheVolume("/etc", "/home/worker/.cache/pip")]},
    {"caches": [ex.CacheVolume("pip", "/home/worker/.cache/pip")]},
    {"caches": [ex.CacheVolume("vrun-cache-pip", "/etc")]},
    {"caches": [ex.CacheVolume("vrun-cache-pip", "/home/worker")]},
    {"caches": [ex.CacheVolume("vrun-cache-pip", "/home/worker/../../etc")]},
    {"caches": [ex.CacheVolume("vrun-cache-pip", "/home/worker/a,readonly")]},
    {"caches": [ex.CacheVolume("vrun-cache-pip", "/home/worker/a"),
                ex.CacheVolume("vrun-cache-pip", "/home/worker/b")]},
])
def test_an_unusable_request_starts_nothing_and_is_still_cleaned_up(fake, changes):
    with pytest.raises(ex.SpecError):
        list(ex.execute(fake.spec(**changes), docker=fake.docker))
    assert [verb for verb in fake.verbs() if verb in ("create", "start", "run", "volume create")] == []
    # A wrong run id means the directory is not provably this run's; it is left.
    assert fake.left_behind() == (["vrun-r1"] if "run_id" in changes else [])


def test_a_directory_that_is_not_a_run_directory_is_never_deleted(fake, tmp_path):
    precious = tmp_path / "precious" / "workspace"
    precious.mkdir(parents=True)
    (precious / "keep").write_text("keep\n")
    run = ex.Run(fake.spec(workspace=precious), docker=fake.docker)
    with pytest.raises(ex.SpecError):
        list(run.output())
    assert (precious / "keep").read_text() == "keep\n"
    assert "left in place" in run.cleanup_errors[0]


# --- one run, and every way out of it ---------------------------------------

def test_the_containers_id_is_known_while_it_runs_and_no_longer(fake, monkeypatch):
    """What `docker create` prints: by it the runner finds the container's cgroup, to tell what
    its own runs use from the other work on the host (cores.py)."""
    monkeypatch.setenv("FAKE_DOCKER_CONTAINER_ID", "5c" * 32)
    with ex.Run(fake.spec(), docker=fake.docker) as run:
        assert run.container_id is None
        output = run.output()
        next(output)
        assert run.container_id == "5c" * 32
        list(output)
        assert run.container_id is None             # the command is over: nothing of it uses a core
    for printed in ("", "not an id", "5c" * 31, "Warning: something\n" + "5C" * 32):
        fake.workspace = ex.create_run_dir(fake.work_root, "r2")
        monkeypatch.setenv("FAKE_DOCKER_CONTAINER_ID", printed)
        with ex.Run(fake.spec(run_id="r2"), docker=fake.docker) as run:
            output = run.output()
            next(output)
            assert run.container_id is None, printed
            list(output)


def test_a_run_yields_output_returns_the_status_and_removes_everything(fake, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_MODE", "exit:3")
    spec = fake.spec(caches=[ex.CacheVolume("vrun-cache-pip", "/home/worker/.cache/pip")])
    expected_create, seen = ex.create_argv(spec), []
    with ex.Run(spec, docker=fake.docker) as run:
        chunks = list(run.output())
        seen.append((run.exit_status, run.outcome, fake.workspace.is_dir()))
    assert sorted(b"".join(chunks).split()) == [b"err", b"out"]
    # The workspace outlives the command, for the caller to pack outputs from.
    assert seen == [(3, ex.EXITED, True)]
    calls = fake.calls()
    assert fake.verbs() == ["volume inspect", "volume create", "run", "create", "start", "rm", "ps", "rm", "ps"]
    assert calls[1] == ["volume", "create", "--label", "vapula.runner=1",
                        "--label", "vapula.runner.kind=cache", "vrun-cache-pip"]
    assert calls[2] == ex.volume_init_argv(spec, "vrun-cache-pip", "vrun-r1_init0")
    assert calls[3] == expected_create
    assert calls[4] == ["start", "--attach", "vrun-r1"]
    assert ["rm", "--force", "vrun-r1"] in calls and ["rm", "--force", "vrun-r1_init0"] in calls
    assert fake.left_behind() == []
    assert run.cleanup_errors == []
    run.close()     # a second close does nothing
    run.cancel()    # nor does a late cancel
    assert len(fake.calls()) == len(calls)


def test_execute_returns_the_status_as_the_generator_value(fake, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_MODE", "exit:5")
    generator = ex.execute(fake.spec(), docker=fake.docker)
    with pytest.raises(StopIteration) as stop:
        while True:
            next(generator)
    assert stop.value.value == 5
    assert fake.left_behind() == []


def test_an_existing_cache_volume_is_reused_without_preparing_it_again(fake):
    (fake.state / "volume-vrun-cache-pip").write_text("1")
    spec = fake.spec(caches=[ex.CacheVolume("vrun-cache-pip", "/home/worker/.cache/pip")])
    assert b"out" in b"".join(ex.execute(spec, docker=fake.docker))
    assert fake.verbs()[:3] == ["volume inspect", "create", "start"]
    assert (fake.state / "volume-vrun-cache-pip").exists()


def test_a_volume_that_is_not_the_runners_is_refused(fake):
    (fake.state / "volume-vrun-cache-pip").write_text("")
    spec = fake.spec(caches=[ex.CacheVolume("vrun-cache-pip", "/home/worker/.cache/pip")])
    with pytest.raises(ex.RunnerError, match="not the runner's"):
        list(ex.execute(spec, docker=fake.docker))
    assert "create" not in fake.verbs()
    assert fake.left_behind() == []


def test_a_volume_that_cannot_be_prepared_is_removed_again(fake, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_MODE", "init-fails")
    spec = fake.spec(caches=[ex.CacheVolume("vrun-cache-pip", "/home/worker/.cache/pip")])
    with pytest.raises(ex.RunnerError, match="cannot prepare volume"):
        list(ex.execute(spec, docker=fake.docker))
    assert not (fake.state / "volume-vrun-cache-pip").exists()
    assert fake.left_behind() == []


def test_a_timeout_kills_the_container_by_name_and_cleans_up(fake, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_MODE", "hang")
    began = time.monotonic()
    with ex.Run(fake.spec(timeout=0.4), docker=fake.docker) as run:
        chunks = list(run.output())
        assert (run.exit_status, run.outcome) == (124, ex.TIMED_OUT)
    assert time.monotonic() - began < 8
    assert b"out" in b"".join(chunks)
    calls = fake.calls()
    assert calls.index(["kill", "vrun-r1"]) > calls.index(["start", "--attach", "vrun-r1"])
    assert ["rm", "--force", "vrun-r1"] in calls
    assert run._process.poll() is not None
    assert fake.left_behind() == []


def test_a_cancel_from_another_thread_kills_the_container_and_cleans_up(fake, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_MODE", "hang")
    began = time.monotonic()
    with ex.Run(fake.spec(timeout=60), docker=fake.docker) as run:
        def cancel_once_started():
            # The container must be running when the cancel comes: on a loaded host a fixed
            # delay could land between create and start, where no kill is needed.
            deadline = time.monotonic() + 5
            while "start" not in fake.verbs() and time.monotonic() < deadline:
                time.sleep(0.02)
            run.cancel()
        canceller = threading.Thread(target=cancel_once_started)
        canceller.start()
        list(run.output())
        canceller.join()
        assert (run.exit_status, run.outcome) == (137, ex.CANCELLED)
    assert time.monotonic() - began < 8
    calls = fake.calls()
    assert ["kill", "vrun-r1"] in calls and ["rm", "--force", "vrun-r1"] in calls
    assert run._process.poll() is not None
    assert fake.left_behind() == []


def test_a_cancel_before_the_start_creates_no_container(fake):
    with ex.Run(fake.spec(), docker=fake.docker) as run:
        run.cancel()
        assert list(run.output()) == []
        assert (run.exit_status, run.outcome) == (137, ex.CANCELLED)
    assert fake.calls() == []
    assert fake.left_behind() == []


def test_a_consumer_that_stops_reading_still_gets_the_cleanup(fake, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_MODE", "hang")
    generator = ex.execute(fake.spec(timeout=60), docker=fake.docker)
    assert next(generator)
    generator.close()
    assert ["rm", "--force", "vrun-r1"] in fake.calls()
    assert fake.left_behind() == []


def test_an_abandoned_output_iterator_closes_the_run_without_a_with_block(fake, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_MODE", "hang")
    run = ex.Run(fake.spec(timeout=60), docker=fake.docker)
    output = run.output()
    assert next(output)
    output.close()
    assert run._process.poll() is not None
    assert fake.left_behind() == []


def test_an_exception_in_the_consumer_still_gets_the_cleanup(fake, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_MODE", "hang")
    with pytest.raises(ConnectionError):
        with ex.Run(fake.spec(timeout=60), docker=fake.docker) as run:
            for _ in run.output():
                raise ConnectionError("client went away")
    assert ["rm", "--force", "vrun-r1"] in fake.calls()
    assert run._process.poll() is not None
    assert fake.left_behind() == []


def test_a_container_that_cannot_be_created_is_a_runner_error_and_cleans_up(fake, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_MODE", "create-fails")
    with pytest.raises(ex.RunnerError, match="no such image"):
        list(ex.execute(fake.spec(), docker=fake.docker))
    assert "start" not in fake.verbs()
    assert ["rm", "--force", "vrun-r1"] in fake.calls()
    assert fake.left_behind() == []


def test_a_missing_docker_is_a_runner_error_and_cleans_up(fake):
    with pytest.raises(ex.RunnerError, match="cannot run docker"):
        list(ex.execute(fake.spec(), docker=[str(fake.state / "no-such-docker")]))
    assert not (fake.work_root / "vrun-r1").exists()


def test_the_run_directory_is_labelled_and_the_workspace_is_made_group_writable(fake):
    run_dir = fake.work_root / "vrun-r1"
    marker = json.loads((run_dir / ex.RUN_DIR_MARKER).read_text())
    assert marker["vapula.runner"] == 1 and marker["vapula.runner.run"] == "r1" and "image" not in marker
    assert ex.read_marker(run_dir) == marker
    noted = ex.create_run_dir(fake.work_root, "r2", "run-python:local").parent
    assert ex.read_marker(noted)["image"] == "run-python:local"
    # A marker is read only from a regular file of the run directory itself.
    (noted / ex.RUN_DIR_MARKER).unlink()
    assert ex.read_marker(noted) is None
    (noted / ex.RUN_DIR_MARKER).symlink_to(run_dir / ex.RUN_DIR_MARKER)
    assert ex.read_marker(noted) is None
    (noted / ex.RUN_DIR_MARKER).unlink()
    (noted / ex.RUN_DIR_MARKER).write_text("[1]")
    assert ex.read_marker(noted) is None and ex.read_marker(fake.work_root / "nothing") is None
    (noted / ex.RUN_DIR_MARKER).unlink()
    (noted / "workspace").rmdir()
    noted.rmdir()
    assert fake.workspace == run_dir.resolve() / "workspace"
    with pytest.raises(FileExistsError):
        ex.create_run_dir(fake.work_root, "r1")
    with pytest.raises(ex.SpecError):
        ex.create_run_dir(fake.work_root, "../x")

    script, data, link = fake.workspace / "run.sh", fake.workspace / "src" / "a.txt", fake.workspace / "link"
    script.write_text("#!/bin/sh\n")
    script.chmod(0o700)
    data.chmod(0o600)
    (fake.workspace / "src").chmod(0o700)
    link.symlink_to("/etc/hostname")
    os.utime(data, (1_000_000_000, 1_000_000_000))
    ex.make_run_writable(fake.workspace)
    assert script.stat().st_mode & 0o777 == 0o770
    assert data.stat().st_mode & 0o777 == 0o660
    assert (fake.workspace / "src").stat().st_mode & 0o777 == 0o770
    assert fake.workspace.stat().st_mode & 0o070 == 0o070
    assert data.stat().st_mtime == 1_000_000_000


# --- real containers ---------------------------------------------------------

def test_a_helper_never_has_the_name_of_another_runs_container(fake, monkeypatch):
    """Run "r1" must not remove the container of run "r1-init0" or "r1-clean"."""
    others = [ex.container_name("r1-init0"), ex.container_name("r1-clean")]
    for name in others:
        (fake.state / f"container-{name}").touch()      # two other runs, running
    cache = ex.CacheVolume("vrun-cache-pip", "/home/worker/.cache/pip")
    with ex.Run(fake.spec(caches=[cache]), docker=fake.docker) as run:
        assert b"".join(run.output()) == b"out\nerr\n"
        cleaner = run._helper("clean")
    named = [call[-1] for call in fake.calls() if call[0] == "rm"]
    assert cleaner in named and "vrun-r1_init0" in named
    assert not set(named) & set(others)
    for name in named:
        assert name == "vrun-r1" or not ex._RUN_ID.fullmatch(name[len(ex.NAME_PREFIX):]), name
    assert sorted(path.name for path in fake.state.glob("container-*")) == sorted(f"container-{name}" for name in others)
    for name in others:
        (fake.state / f"container-{name}").unlink()


def _deep_tree(top: Path, depth: int) -> None:
    handle = os.open(top, os.O_RDONLY)
    for _ in range(depth):
        os.mkdir("d", dir_fd=handle)
        below = os.open("d", os.O_RDONLY, dir_fd=handle)
        os.close(handle)
        handle = below
    os.close(handle)


def _remove_deep_tree(top: Path, depth: int) -> None:
    for level in range(depth, 0, -1):
        os.rmdir(str(top) + "/d" * level)


def test_reopening_a_very_deep_tree_does_not_recurse(tmp_path):
    _deep_tree(tmp_path, 1500)
    os.chmod(str(tmp_path) + "/d" * 3, 0o500)
    try:
        ex._own_tree(tmp_path)
        assert os.stat(str(tmp_path) + "/d" * 3).st_mode & 0o700 == 0o700
    finally:
        _remove_deep_tree(tmp_path, 1500)


def test_a_very_deep_tree_never_ends_the_cleanup_with_anything_but_a_cleanup_error(fake, monkeypatch):
    _deep_tree(fake.workspace, 1500)
    run = ex.Run(fake.spec(), docker=fake.docker)
    try:
        run.close()
    except ex.CleanupError as error:        # where rmtree cannot go that deep; said, not hidden
        assert "could not be removed" in str(error)
        _remove_deep_tree(fake.workspace, 1500)
        ex._remove_tree(fake.work_root / "vrun-r1")
    assert not (fake.work_root / "vrun-r1").exists()


def test_nothing_is_changed_by_path_while_a_container_could_not_be_removed(fake, monkeypatch):
    walked = []
    monkeypatch.setattr(ex, "_own_tree", lambda path: walked.append(path))
    monkeypatch.setattr(ex.Run, "_remove_container", lambda run, name: f"container {name} could not be removed")
    monkeypatch.setenv("FAKE_DOCKER_MODE", "exit:0")
    run = ex.Run(fake.spec(), docker=fake.docker)
    assert b"".join(run.output()) == b"out\nerr\n"
    with pytest.raises(ex.CleanupError, match="could not be removed"):
        run.close()
    assert walked == []
    monkeypatch.undo()
    assert ex.Run(fake.spec(), docker=fake.docker).close() is None      # and with it gone, the walk happens


IMAGE = os.environ.get("RUNNER_TEST_IMAGE", "run-python:local")
TEST_LABEL = "vapula.runner.run"


def _image_present() -> bool:
    """Whether the run image exists locally; these tests never pull it."""
    try:
        return subprocess.run(["docker", "image", "inspect", IMAGE],
                              capture_output=True, timeout=20, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


# Real runs need a run image: build runner/images/run-python as
# run-python:local, or point RUNNER_TEST_IMAGE at another run image.
needs_run_image = pytest.mark.skipif(not _image_present(), reason=f"run image {IMAGE} is not present locally")


def _docker(*args: str) -> str:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=60, check=True).stdout


class Real:
    def __init__(self, tmp_path: Path):
        self.run_id = "t-" + uuid.uuid4().hex[:10]
        self.work_root = tmp_path / "work"
        self.workspace = ex.create_run_dir(self.work_root, self.run_id)
        self.volumes: list[str] = []

    def spec(self, command, **changes) -> ex.RunSpec:
        fields = dict(run_id=self.run_id, workspace=self.workspace, image=IMAGE, command=command,
                      cpus=1, memory="512m", timeout=60, network="none")
        fields.update(changes)
        return ex.RunSpec(**fields)

    def volume(self, kind: str) -> str:
        self.volumes.append(f"vrun-cache-{self.run_id}-{kind}")
        return self.volumes[-1]

    def again(self) -> None:
        """A second run needs its directory again; the first run removed it."""
        self.workspace = ex.create_run_dir(self.work_root, self.run_id)

    def containers(self) -> str:
        return _docker("ps", "--all", "--quiet", "--filter", f"label={TEST_LABEL}={self.run_id}").strip()


@pytest.fixture
def real(tmp_path):
    run = Real(tmp_path)
    yield run
    for volume in run.volumes:
        subprocess.run(["docker", "volume", "rm", "--force", volume], capture_output=True, timeout=60)
    leftovers = (run.containers(), sorted(path.name for path in run.work_root.iterdir()))
    assert leftovers == ("", []), leftovers


@needs_run_image
def test_real_run_is_hardened_streams_both_streams_and_returns_the_status(real):
    (real.workspace / "sub").mkdir()
    script = ("echo uid=$(id -u) gid=$(id -g); grep CapEff /proc/self/status; pwd; "
              "touch /etc/x 2>/dev/null || echo rootfs-not-mine; echo to-stderr >&2; exit 7")
    seen = []
    with ex.Run(real.spec(["sh", "-c", script], workdir="sub")) as run:
        text = b"".join(run.output()).decode()
        seen.append(_docker("ps", "--all", "--quiet", "--filter", f"name=^vrun-{real.run_id}$").strip())
        assert (run.exit_status, run.outcome) == (7, ex.EXITED)
    assert f"uid=10001 gid={os.getgid()}" in text
    assert "CapEff:\t0000000000000000" in text
    assert "/workspace/sub" in text and "rootfs-not-mine" in text and "to-stderr" in text
    assert seen == [""]     # --rm had already removed it
    assert run.cleanup_errors == []


@needs_run_image
def test_real_command_words_reach_the_program_unchanged(real):
    words = ["a b", "$HOME", "`id`", "; echo injected", "*", "--rm", ""]
    text = b"".join(ex.execute(real.spec(["printf", "[%s]\\n", *words]))).decode()
    assert text.splitlines() == [f"[{word}]" for word in words]


@needs_run_image
def test_real_workspace_is_readable_and_writable_and_removed_whatever_the_run_wrote(real):
    private = real.workspace / "private.txt"
    private.write_text("from the host\n")
    private.chmod(0o600)
    (real.workspace / "pkg").mkdir(mode=0o700)
    (real.workspace / "pkg" / "mod.py").write_text("x = 1\n")
    script = ("cat private.txt && echo appended >> private.txt && echo new > pkg/new.txt && "
              "mkdir -p out/deep locked && echo result > out/deep/result.txt && chmod 600 out/deep/result.txt && "
              "touch locked/inside && chmod 000 locked && rm pkg/mod.py && echo done")
    with ex.Run(real.spec(["sh", "-c", script])) as run:
        text = b"".join(run.output()).decode()
        assert run.exit_status == 0, text
        # Before the clean-up the caller can see what the run did.
        assert private.read_text() == "from the host\nappended\n"
        assert (real.workspace / "out" / "deep").stat().st_uid == ex.RUN_UID
        assert not (real.workspace / "pkg" / "mod.py").exists()
    assert "from the host" in text and "done" in text
    assert run.cleanup_errors == []
    assert not (real.work_root / f"vrun-{real.run_id}").exists()


@needs_run_image
def test_real_cache_volumes_are_writable_labelled_and_kept_between_runs(real):
    known, new = real.volume("pip"), real.volume("gradle")
    caches = [ex.CacheVolume(known, "/home/worker/.cache/pip"),      # the image has this directory
              ex.CacheVolume(new, "/home/worker/.gradle/caches")]    # and not this one
    first = ("touch ~/.cache/pip/kept ~/.gradle/caches/kept && touch ~/.cache/beside ~/.gradle/beside ~/home-file "
             "&& stat -c '%u %n' ~/.cache ~/.gradle ~/.cache/pip ~/.gradle/caches && echo wrote")
    text = b"".join(ex.execute(real.spec(["sh", "-c", first], caches=caches))).decode()
    assert "wrote" in text, text
    assert [line.split()[0] for line in text.splitlines()[:4]] == ["10001"] * 4
    for volume in (known, new):
        found = json.loads(_docker("volume", "inspect", volume))[0]["Labels"]
        assert found == {"vapula.runner": "1", "vapula.runner.kind": "cache"}
    real.again()
    second = "ls ~/.cache/pip/kept ~/.gradle/caches/kept && ! ls ~/home-file 2>/dev/null && echo kept"
    text = b"".join(ex.execute(real.spec(["sh", "-c", second], caches=caches))).decode()
    assert "kept" in text.splitlines(), text


@needs_run_image
def test_real_timeout_kills_the_container(real):
    began = time.monotonic()
    with ex.Run(real.spec(["sh", "-c", "echo started; sleep 120"], timeout=2)) as run:
        text = b"".join(run.output())
        assert (run.exit_status, run.outcome) == (124, ex.TIMED_OUT)
        assert real.containers() == ""
    assert b"started" in text
    assert time.monotonic() - began < 30


@needs_run_image
def test_real_cancel_kills_the_container(real):
    began = time.monotonic()
    with ex.Run(real.spec(["sh", "-c", "echo started; sleep 120"])) as run:
        for chunk in run.output():
            if b"started" in chunk:
                threading.Thread(target=run.cancel).start()
        assert (run.exit_status, run.outcome) == (137, ex.CANCELLED)
    assert time.monotonic() - began < 30


@needs_run_image
def test_real_consumer_that_stops_reading_leaves_no_container(real):
    generator = ex.execute(real.spec(["sh", "-c", "echo started; sleep 120"]))
    assert b"started" in next(generator)
    assert real.containers() != ""
    generator.close()
    assert real.containers() == ""


@needs_run_image
def test_real_missing_image_is_a_runner_error(real):
    with pytest.raises(ex.RunnerError, match="cannot create the container"):
        list(ex.execute(real.spec(["true"], image="vapula-runner-test/no-such-image:none", create_timeout=60)))


# --- a cache volume is removed only by the call that made it (review of warm slots) ----------

def test_a_cache_volume_docker_would_not_describe_is_neither_made_nor_removed(fake, monkeypatch):
    (fake.state / "volume-vrun-cache-pip").write_text("")       # there, and not the runner's
    monkeypatch.setenv("FAKE_DOCKER_MODE", "inspect-fails")
    spec = fake.spec(caches=[ex.CacheVolume("vrun-cache-pip", "/home/worker/.cache/pip")])
    with pytest.raises(ex.RunnerError, match="cannot inspect volume vrun-cache-pip"):
        list(ex.execute(spec, docker=fake.docker))
    assert fake.verbs()[:1] == ["volume inspect"]
    assert not {"volume create", "volume rm", "run", "create"} & set(fake.verbs())
    assert (fake.state / "volume-vrun-cache-pip").exists()


def test_a_cache_volume_that_is_no_longer_the_runners_is_not_removed_after_a_failed_helper(fake, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_MODE", "init-fails-foreign")
    spec = fake.spec(caches=[ex.CacheVolume("vrun-cache-pip", "/home/worker/.cache/pip")])
    with pytest.raises(ex.RunnerError, match="cannot prepare volume vrun-cache-pip"):
        list(ex.execute(spec, docker=fake.docker))
    assert "volume rm" not in fake.verbs() and (fake.state / "volume-vrun-cache-pip").exists()
    # The labels were read again just before the removal that did not happen.
    assert fake.verbs()[:4] == ["volume inspect", "volume create", "run", "volume inspect"]


def test_cancel_interrupts_the_cache_volume_init_helper_and_removes_volume(fake, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_MODE", "prepare-hangs")
    spec = fake.spec(caches=[ex.CacheVolume("vrun-cache-pip", "/home/worker/.cache/pip")])
    with ex.Run(spec, docker=fake.docker) as run:
        helper_file = fake.state / f"container-{ex.container_name(spec.run_id)}_init0"
        def cancel_once_preparing():
            deadline = time.monotonic() + 5
            while not helper_file.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            run.cancel()
        t = threading.Thread(target=cancel_once_preparing)
        t.start()
        list(run.output())
        t.join(timeout=5)
        assert run.outcome == ex.CANCELLED and run.exit_status == ex.CANCELLED_STATUS
    assert not helper_file.exists()
    assert not (fake.state / "volume-vrun-cache-pip").exists()


def test_outputs_pack_argv_mounts_warm_directories_readonly(tmp_path):
    ws = tmp_path / "ws"
    (ws / "obj").mkdir(parents=True)
    spec = ex.RunSpec(run_id="r1", image="run-python:local", workspace=str(ws), command=["true"],
                      warm=[ex.WarmMount("vrun-warm-0123456789abcdef0123456789abcdef", "p0", "obj")])
    argv = ex.outputs_pack_argv(spec, "vrun-r1_out", "true", interactive=True)
    assert "-i" in argv
    assert f"type=bind,src={ws},dst=/workspace,readonly" in argv
    assert "type=volume,src=vrun-warm-0123456789abcdef0123456789abcdef,dst=/workspace/obj,volume-subpath=p0,volume-nocopy,readonly" in argv


def test_attach_detaching_with_exit_zero_while_container_runs_raises_runner_error(fake, monkeypatch):
    """vap-k4ax: if `docker start --attach` exits 0 while the container is still running, never report exit=0."""
    monkeypatch.setenv("FAKE_DOCKER_MODE", "detach:0")
    spec = fake.spec()
    with pytest.raises(ex.RunnerError, match="still running"):
        list(ex.execute(spec, docker=fake.docker))
    assert not (fake.state / f"container-{ex.container_name(spec.run_id)}").exists()


def test_cancel_racing_with_attach_eof_never_reports_exit_zero(fake, monkeypatch):
    """vap-k4ax: cancel() set as attach closes with status 0 must still report CANCELLED, not EXITED 0."""
    monkeypatch.setenv("FAKE_DOCKER_MODE", "exit:0")
    monkeypatch.setenv("FAKE_DOCKER_SECONDS", "0.05")
    spec = fake.spec()
    with ex.Run(spec, docker=fake.docker) as run:
        for chunk in run.output():
            if b"out" in chunk:
                # Simulate cancel firing right as the stream hits EOF.
                run._cancel.set()
        assert run.outcome == ex.CANCELLED
        assert run.exit_status == ex.CANCELLED_STATUS


def test_systemd_unit_uses_kill_mode_process():
    """vap-k4ax: systemd must signal only the Python runner, not child `docker start --attach` processes."""
    unit = (Path(__file__).resolve().parents[1] / "systemd" / "vapula-runner.service").read_text()
    assert "KillMode=process" in unit


def _cached_run(fake, run_id, **changes):
    ex.create_run_dir(fake.work_root, run_id)
    return ex.Run(fake.spec(run_id=run_id, workspace=fake.work_root / f"vrun-{run_id}" / "workspace",
                            caches=[ex.CacheVolume("vrun-cache-nuget", f"{ex.RUN_HOME}/.nuget")], **changes),
                  docker=fake.docker)


def _in_background(run):
    thread = threading.Thread(target=lambda: list(run.output()), daemon=True)
    thread.start()
    thread.join(timeout=1.5)
    return thread


def test_a_run_waits_for_the_run_that_made_its_cache_even_one_that_fails(fake, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_MODE", "exit:3")
    with _cached_run(fake, "first") as first, _cached_run(fake, "second", timeout=1) as second:
        list(first.output())
        waiting = _in_background(second)        # longer than its time limit, which has not begun
        assert waiting.is_alive() and second.outcome is None
        first.close()
        waiting.join(timeout=5)
        assert second.outcome == ex.EXITED
        with _cached_run(fake, "third") as third:   # the cache is filled: the open second holds nobody up
            list(third.output())
            assert third.outcome == ex.EXITED


def test_a_waiting_run_ends_when_the_runner_stops_and_a_restarted_runner_waits_for_nothing(fake):
    with _cached_run(fake, "first") as first, _cached_run(fake, "second") as second:
        first._ensure_caches()
        waiting = _in_background(second)
        assert waiting.is_alive()
        second.cancel()                         # what Service.stop() does to every run
        waiting.join(timeout=5)
        assert second.outcome == ex.CANCELLED
        # A restarted runner is a new process: the same volume, and the old claim means nothing to it.
        code = ("import sys; from vapula_runner import execute as ex; list(ex.execute(ex.RunSpec('r1', sys.argv[1], "
                "'run-python:local', ['true'], gid=1000, caches=[ex.CacheVolume('vrun-cache-nuget', "
                "ex.RUN_HOME + '/.nuget')]), docker=sys.argv[2:]))")
        subprocess.run([sys.executable, "-c", code, str(fake.workspace), *fake.docker], check=True,
                       timeout=20, cwd=Path(__file__).resolve().parents[1])
