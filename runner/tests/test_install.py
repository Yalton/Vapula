"""runner/install.sh: what can be checked without root and without a pool host.

Every test runs the script with a temporary HOME and a PATH whose first directory holds
stand-ins for docker, systemctl, loginctl, ufw and iptables that only write down how they were
called. Nothing here starts a container, talks to systemd or reads a firewall. The steps that
need root are only ever run with --dry-run, which prints what they would do.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from vapula_runner import bundle, update
from vapula_runner import server as srv

RUNNER = Path(__file__).resolve().parent.parent
SCRIPT = RUNNER / "install.sh"
SECRET = "5ec2e7" * 10 + "abcd"
TOKEN = "vaprun_" + "t0ken" * 8
NEEDS = "Python 3.12 or later, or 3.11.4, 3.10.12, 3.9.17 and later patch releases"

STUB = """#!/bin/sh
# A stand-in: write the call down, answer what the test arranged.
name=$(basename "$0")
printf '%s' "$name" >>"$STUB_LOG"
for argument in "$@"; do printf ' %s' "$argument" >>"$STUB_LOG"; done
printf '\\n' >>"$STUB_LOG"
case "$name $1 $2" in
    "docker network inspect") [ -e "$STUB_DIR/network" ] && cat "$STUB_DIR/network"; exit $? ;;
    "docker ps "*) cat "$STUB_DIR/containers" 2>/dev/null; exit 0 ;;
    "docker volume ls") cat "$STUB_DIR/volumes" 2>/dev/null; exit 0 ;;
    "docker network ls") [ -e "$STUB_DIR/network" ] && echo vapula-run; exit 0 ;;
    "docker image inspect") [ ! -e "$STUB_DIR/no-images" ]; exit $? ;;
    "ufw status "*) cat "$STUB_DIR/ufw" 2>/dev/null || exit 1; exit 0 ;;
    "loginctl show-user "*) echo no; exit 0 ;;
    "systemctl --user restart") [ ! -e "$STUB_DIR/restart-fails" ]; exit $? ;;
esac
exit 0
"""


class Host:
    """A temporary home and the stand-ins, and what they were asked to do."""

    def __init__(self, tmp_path: Path):
        self.home = tmp_path / "home"
        self.bin = tmp_path / "bin"
        self.dir = tmp_path / "stub"
        self.log = tmp_path / "calls.log"
        for made in (self.home, self.bin, self.dir):
            made.mkdir()
        self.log.write_text("")
        for name in ("docker", "systemctl", "loginctl", "ufw", "iptables", "iptables-restore"):
            self.stub(name, STUB)
        if os.geteuid() == 0:
            # CI runs the tests as root, and install and uninstall refuse root. The script asks
            # `id` who it is, so here an ordinary account answers; the root steps are --dry-run.
            self.stub("id", '#!/bin/sh\ncase "$*" in -u) echo 1000 ;; -un) echo tester ;; *) exec /usr/bin/id "$@" ;; esac\n')
        self.secrets = tmp_path / "secrets"
        self.secrets.write_text(f"# for this host only\nticket_secret={SECRET}\nrunner_token={TOKEN}\n")
        self.secrets.chmod(0o600)
        self.config = self.home / ".config/vapula-runner/config.json"
        self.unit = self.home / ".config/systemd/user/vapula-runner.service"
        self.code = self.home / "vapula-runner"
        self.work = self.home / ".local/share/vapula-runner/work"

    def stub(self, name: str, text: str) -> Path:
        path = self.bin / name
        path.write_text(text)
        path.chmod(0o755)
        return path

    def python3(self):
        """Put the python3 running the tests first on the script's PATH. Uninstall reads the
        configuration with any python3, and an image may keep it outside /usr/bin (vap-8ob7)."""
        (self.bin / "python3").symlink_to(sys.executable)

    def run(self, *arguments, stdin: str = "", path: str | None = None):
        env = {"HOME": str(self.home), "PATH": path or f"{self.bin}:/usr/bin:/bin", "STUB_LOG": str(self.log),
               "STUB_DIR": str(self.dir), "LC_ALL": "C"}
        return subprocess.run(["bash", str(SCRIPT), *arguments], input=stdin, capture_output=True, text=True,
                              env=env, timeout=120, cwd=str(self.home))

    def calls(self, program: str = "") -> list[str]:
        return [line for line in self.log.read_text().splitlines() if line.startswith(program)]

    def install(self, *more, stdin: str = "", secrets: bool = True):
        base = ["install", "--python", sys.executable, "--host", "127.0.0.1", "--image", "run-python:local",
                "--image", "run-dotnet8:local", "--default-image", "run-python:local", "--label", "linux",
                "--label", "python", "--controller-url", "http://127.0.0.1:8800", "--set", "max_runs=1",
                "--set", "default_memory=4g", "--set", "max_memory=4g"]
        if secrets:
            base += ["--secrets-file", str(self.secrets)]
        return self.run(*base, *more, stdin=stdin)


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


def said(done) -> str:
    return done.stdout + done.stderr


def test_the_script_parses():
    assert subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True).returncode == 0
    assert os.access(SCRIPT, os.X_OK)


def test_help_names_every_command(host):
    done = host.run("--help")
    assert done.returncode == 0
    for command in ("install", "uninstall", "check-python", "check-clean", "root-install", "root-uninstall",
                    "root-check", "--dry-run", "--secrets-file", "--secrets-stdin"):
        assert command in done.stdout
    assert host.run().returncode == 2
    assert host.run("launch").returncode == 2
    assert host.run("install", "--frobnicate").returncode == 2


# --- install ------------------------------------------------------------------

def test_install_writes_code_configuration_work_root_and_unit(host):
    done = host.install()
    assert done.returncode == 0, said(done)
    # The configuration: what was asked for, only its owner may read it, and the runner takes it.
    assert stat.S_IMODE(host.config.stat().st_mode) == 0o600
    assert stat.S_IMODE(host.config.parent.stat().st_mode) == 0o700
    raw = json.loads(host.config.read_text())
    assert raw == {"host": "127.0.0.1", "port": 8787, "work_root": str(host.work), "ticket_secret": SECRET,
                   "images": ["run-python:local", "run-dotnet8:local"], "default_image": "run-python:local",
                   "docker_network": "vapula-run", "labels": ["linux", "python"],
                   "controller_url": "http://127.0.0.1:8800", "runner_token": TOKEN, "max_runs": 1,
                   "default_memory": "4g", "max_memory": "4g"}
    found = srv.load_config(host.config)
    assert (found.docker_network, found.max_runs, found.work_root) == ("vapula-run", 1, str(host.work))
    assert host.work.is_dir() and stat.S_IMODE(host.work.stat().st_mode) == 0o700
    # The code, without the tests and without compiled files.
    assert (host.code / "vapula_runner/__main__.py").is_file()
    assert (host.code / "images/run-python/Dockerfile").is_file()
    assert (host.code / "install.sh").is_file() and (host.code / "systemd/vapula-runner.service").is_file()
    assert not (host.code / "tests").exists()
    assert not list(host.code.rglob("__pycache__"))
    # The unit: the interpreter that was checked, the paths of the hand install, and the wait for the fence.
    unit = host.unit.read_text()
    assert f"ExecStart={sys.executable} -u -m vapula_runner --config %h/.config/vapula-runner/config.json\n" in unit
    for line in ("WorkingDirectory=%h/vapula-runner", "Restart=on-failure", "RestartSec=5", "TimeoutStopSec=120",
                 "WantedBy=default.target"):
        assert line + "\n" in unit
    assert "ExecStartPre=/bin/sh -c 'test -e /run/vapula-runner/fence-vaprun0 ||" in unit
    assert "@" not in unit
    # The run network, with the bridge name the fence names, and the unit started last.
    assert host.calls("docker network create") == [
        "docker network create --driver bridge --ipv6=false --opt com.docker.network.bridge.name=vaprun0 "
        "--opt com.docker.network.bridge.enable_icc=false --label vapula.runner=1 vapula-run"]
    assert host.calls("systemctl") == ["systemctl --user daemon-reload", "systemctl --user enable vapula-runner.service",
                                       "systemctl --user restart vapula-runner.service"]
    # The root steps are named, not taken.
    assert "root-install --user" in done.stdout and "--allow-from" in done.stdout
    assert not host.calls("ufw") and not host.calls("iptables") and not host.calls("loginctl enable-linger")


def test_a_runner_that_waits_for_the_fence_is_not_a_failed_install(host):
    (host.dir / "restart-fails").write_text("")     # what systemctl says while ExecStartPre fails
    done = host.install()
    assert done.returncode == 0, said(done)
    assert "waits for the fence" in done.stdout and "root-install --user" in done.stdout
    done = host.install("--no-fence")
    assert done.returncode == 0 and "did not start" in done.stderr


def test_no_secret_is_printed_or_passed_to_a_program(host):
    done = host.install()
    assert done.returncode == 0
    dry = host.install("--dry-run")
    for text in (said(done), said(dry), host.log.read_text()):
        assert SECRET not in text and TOKEN not in text
    assert '"ticket_secret": "<hidden>"' in dry.stdout and '"runner_token": "<hidden>"' in dry.stdout


def test_secrets_come_from_standard_input_as_the_controller_prints_them(host):
    printed = ("updated compute runner hostb in /x/config.json; restart vapula.service to apply\n"
               "ticket secret (shown once; the runner on that host checks tickets with it):\n" + SECRET + "\n"
               "runner token (shown once; for the runner on that host only):\n" + TOKEN + "\n")
    done = host.install("--secrets-stdin", stdin=printed, secrets=False)
    assert done.returncode == 0, said(done)
    raw = json.loads(host.config.read_text())
    assert (raw["ticket_secret"], raw["runner_token"]) == (SECRET, TOKEN)
    assert SECRET not in said(done) and TOKEN not in said(done)


@pytest.mark.parametrize("arguments", [
    ("--ticket-secret", SECRET), ("--runner-token", TOKEN), ("--set", f"ticket_secret={SECRET}"),
    ("--set", f"runner_token={TOKEN}")])
def test_a_secret_on_the_command_line_is_refused(host, arguments):
    done = host.install(*arguments)
    assert done.returncode == 2
    assert "never given on the command line" in done.stderr
    assert SECRET not in said(done) and TOKEN not in said(done)
    assert not host.config.exists() and not host.unit.exists() and not host.calls("systemctl")


def test_a_secrets_file_others_can_read_is_refused(host):
    host.secrets.chmod(0o644)
    done = host.install()
    assert done.returncode == 2 and "chmod 600" in done.stderr
    assert not host.config.exists() and not host.unit.exists() and not host.calls("systemctl")


def test_secrets_are_required_and_complete(host):
    done = host.install(secrets=False)
    assert done.returncode == 2 and "--secrets-file" in done.stderr
    host.secrets.write_text(f"runner_token={TOKEN}\n")
    done = host.install()
    assert done.returncode == 2 and "no ticket secret" in done.stderr
    host.secrets.write_text(f"ticket_secret={SECRET}\n")
    done = host.install()
    assert done.returncode == 2 and "runner token" in done.stderr
    assert not host.config.exists() and not host.calls("systemctl")


def test_set_takes_a_list_so_the_lock_files_of_other_work_can_be_named(host):
    """vap-oq6f.54: busy_locks needs no flag of its own."""
    done = host.install("--set", 'busy_locks=["/home/bench/example-eval/lock", "/run/lock/other"]')
    assert done.returncode == 0, said(done)
    assert json.loads(host.config.read_text())["busy_locks"] == ["/home/bench/example-eval/lock", "/run/lock/other"]
    done = host.install("--set", "busy_locks=~/example-eval/lock")
    assert done.returncode == 2 and "busy_locks" in done.stderr


def test_a_configuration_the_runner_would_refuse_is_not_written(host):
    done = host.install("--set", "max_runs=0")
    assert done.returncode == 2 and "max_runs" in done.stderr
    done = host.install("--set", "no_such_key=1")
    assert done.returncode == 2 and "does not know" in done.stderr
    host.secrets.write_text("ticket_secret=short\n")
    done = host.run("install", "--python", sys.executable, "--host", "127.0.0.1", "--image", "run-python:local",
                    "--secrets-file", str(host.secrets))
    assert done.returncode == 2 and "short" not in said(done)
    assert not host.config.exists() and not host.unit.exists() and not host.calls("systemctl")


def test_missing_host_or_image_is_said(host):
    done = host.run("install", "--python", sys.executable, "--image", "run-python:local", "--secrets-file", str(host.secrets))
    assert done.returncode == 2 and "--host" in done.stderr
    done = host.run("install", "--python", sys.executable, "--host", "127.0.0.1", "--secrets-file", str(host.secrets))
    assert done.returncode == 2 and "--image" in done.stderr
    done = host.run("install", "--python", sys.executable, "--host", "hosta", "--image", "x", "--secrets-file", str(host.secrets))
    assert done.returncode == 2 and "IP address" in done.stderr


def test_dry_run_changes_nothing(host):
    done = host.install("--dry-run", "--build-images")
    assert done.returncode == 0, said(done)
    assert list(host.home.iterdir()) == []
    # Only questions were asked of Docker and systemd.
    assert all(call.startswith(("docker version", "docker network inspect", "docker image inspect", "loginctl show-user"))
               for call in host.calls())
    for expected in ("+ docker network create", "+ systemctl --user enable vapula-runner.service",
                     f"+ write {host.config} (mode 600):", f"+ write {host.unit} (mode 644):",
                     "+ docker build -t run-python:local", "ExecStart=" + sys.executable):
        assert expected in done.stdout


def test_without_the_fence_the_unit_does_not_wait_and_runs_stay_on_the_default_bridge(host):
    done = host.install("--no-fence")
    assert done.returncode == 0, said(done)
    unit = host.unit.read_text()
    assert "\nExecStartPre" not in unit and "/run/vapula-runner" not in unit and "ExecStart=" + sys.executable in unit
    assert "docker_network" not in json.loads(host.config.read_text())
    assert not host.calls("docker network create")
    assert "can reach private addresses" in done.stderr


def test_an_existing_run_network_is_kept_and_a_foreign_one_refused(host):
    (host.dir / "network").write_text("vaprun0\n")
    done = host.install()
    assert done.returncode == 0 and not host.calls("docker network create")
    (host.dir / "network").write_text("br-1234\n")
    done = host.install()
    assert done.returncode == 2 and "docker network rm vapula-run" in done.stderr


def test_build_images_builds_the_local_ones_from_their_directories(host):
    done = host.install("--build-images", "--no-start", "--image", "registry.example/fleet/other:latest")
    assert done.returncode == 0, said(done)
    assert host.calls("docker build") == [f"docker build -t run-python:local {RUNNER}/images/run-python",
                                          f"docker build -t run-dotnet8:local {RUNNER}/images/run-dotnet8"]
    assert "not built: registry.example/fleet/other:latest" in done.stdout
    assert host.calls("systemctl") == ["systemctl --user daemon-reload"]
    # What was built is recorded, so the controller can tell when a host's images are older.
    assert (host.code / "images.sha256").read_text().strip() == bundle.images_hash(RUNNER)


def test_a_self_update_builds_the_images_of_the_configuration_it_keeps(host):
    # A runner updating itself (update.py) runs install --build-images with no secrets and no
    # --image: the images built are the configuration's, and the configuration stays as it is.
    assert host.install().returncode == 0
    before = host.config.read_bytes()
    host.log.write_text("")
    done = host.run("install", "--python", sys.executable, "--no-start", "--build-images")
    assert done.returncode == 0, said(done)
    assert host.config.read_bytes() == before
    images = json.loads(before)["images"]
    built = [f"docker build -t {image} {RUNNER}/images/{image[:-len(':local')]}"
             for image in images if image.endswith(":local")]
    assert built and host.calls("docker build") == built
    assert (host.code / "images.sha256").read_text().strip() == bundle.images_hash(RUNNER)


def test_a_self_update_installs_the_deployed_bundle_with_this_script(host, tmp_path):
    # End to end: the bundle controller/deploy.sh packs, fetched and installed the way a
    # runner updates itself, with the real install.sh from inside the bundle.
    assert host.install().returncode == 0
    before = host.config.read_bytes()
    want = bundle.pack(RUNNER, tmp_path / "runner.tar.gz")
    data = (tmp_path / "runner.tar.gz").read_bytes()
    (host.code / "vapula_runner/__init__.py").write_text("__version__ = 'old'\n")
    assert bundle.code_hash(host.code) != want
    host.log.write_text("")
    env = {"HOME": str(host.home), "PATH": f"{host.bin}:/usr/bin:/bin", "STUB_LOG": str(host.log),
           "STUB_DIR": str(host.dir), "LC_ALL": "C"}
    work = tmp_path / "work"
    work.mkdir()
    update.apply(lambda path, limit: data, want, bundle.images_hash(RUNNER), True, work_root=str(work), fence=True,
                 run=lambda command, **options: subprocess.run(command, env=env, **options))
    assert bundle.code_hash(host.code) == want
    assert host.config.read_bytes() == before
    assert host.calls("docker build") and host.calls("systemctl") == ["systemctl --user daemon-reload"]
    assert (host.code / "images.sha256").read_text().strip() == bundle.images_hash(RUNNER)
    assert list(work.iterdir()) == []


def test_a_second_install_without_secrets_keeps_the_configuration(host):
    assert host.install().returncode == 0
    before = host.config.read_bytes()
    host.log.write_text("")
    done = host.run("install", "--python", sys.executable)
    assert done.returncode == 0, said(done)
    assert host.config.read_bytes() == before and "kept as it is" in done.stdout
    assert "systemctl --user restart vapula-runner.service" in host.calls("systemctl")
    # Options that would change it need the secrets named, so that nothing is dropped unnoticed.
    done = host.run("install", "--python", sys.executable, "--label", "gpu")
    assert done.returncode == 2 and "--secrets-from-config" in done.stderr


def test_a_hand_made_configuration_is_moved_behind_the_fence_with_its_own_secrets(host):
    host.config.parent.mkdir(parents=True)
    host.config.write_text(json.dumps({"host": "127.0.0.1", "port": 8787, "work_root": str(host.work),
                                       "ticket_secret": SECRET, "images": ["run-python:local"],
                                       "controller_url": "http://127.0.0.1:8800", "runner_token": TOKEN}))
    host.config.chmod(0o600)
    done = host.run("install", "--python", sys.executable)
    assert done.returncode == 2 and "the fence does not cover" in done.stderr and not host.unit.exists()
    done = host.install("--secrets-from-config", secrets=False)
    assert done.returncode == 0, said(done)
    raw = json.loads(host.config.read_text())
    assert (raw["ticket_secret"], raw["runner_token"], raw["docker_network"]) == (SECRET, TOKEN, "vapula-run")
    assert SECRET not in said(done) and TOKEN not in said(done)


def test_install_refuses_a_broken_kept_configuration(host):
    host.config.parent.mkdir(parents=True)
    host.config.write_text(json.dumps({"host": "127.0.0.1", "port": 8787, "work_root": "relative",
                                       "ticket_secret": SECRET, "images": [], "docker_network": "vapula-run"}))
    host.config.chmod(0o600)
    done = host.run("install", "--python", sys.executable)
    assert done.returncode == 2 and "work_root" in done.stderr
    assert not host.unit.exists() and not host.calls("systemctl")


# --- the interpreter ----------------------------------------------------------

OLD_PYTHON = """#!/bin/sh
# Debian 12's python3: no tarfile extraction filters.
case "$2" in
    *version_info*) echo 3.11.2; exit 0 ;;
esac
exit 3
"""


def test_an_interpreter_without_extraction_filters_stops_the_install(host):
    old = host.stub("python3", OLD_PYTHON)
    for arguments in (("--python", str(old)), ()):
        done = host.run("install", *arguments, "--host", "127.0.0.1", "--image", "run-python:local",
                        "--secrets-file", str(host.secrets))
        assert done.returncode == 2
        assert f"{old} is Python 3.11.2, which cannot run the runner" in done.stderr
        assert NEEDS in done.stderr and "uv python install 3.12" in done.stderr
    assert list(host.home.iterdir()) == [] and not host.calls("systemctl") and not host.calls("docker network create")
    done = host.run("check-python")
    assert done.returncode == 1 and NEEDS in done.stderr


def test_the_interpreter_uv_installed_is_found_when_the_system_one_is_too_old(host):
    host.stub("python3", OLD_PYTHON)
    host.stub("uv", f'#!/bin/sh\n[ "$1 $2 $3" = "python find 3.12" ] && echo {sys.executable}\n')
    done = host.run("check-python")
    assert done.returncode == 0 and done.stdout.startswith(f"{sys.executable} is Python ")
    done = host.run("install", "--host", "127.0.0.1", "--image", "run-python:local", "--controller-url",
                    "http://127.0.0.1:8800", "--secrets-file", str(host.secrets))
    assert done.returncode == 0, said(done)
    assert f"ExecStart={sys.executable} -u -m vapula_runner" in host.unit.read_text()


def test_check_python_accepts_this_interpreter(host):
    done = host.run("check-python", "--python", sys.executable)
    assert done.returncode == 0 and "can run the runner" in done.stdout
    assert host.run("check-python", "--python", "/no/such/python").returncode != 0


def test_the_message_is_the_daemons_own():
    text = (RUNNER / "vapula_runner/server.py").read_text()
    assert "the runner needs tarfile extraction filters: Python 3.12 or later, " in text
    assert "3.11.4, 3.10.12, 3.9.17 and later patch releases" in text
    assert "the runner needs tarfile extraction filters: " + NEEDS in SCRIPT.read_text()


# --- uninstall and check-clean -------------------------------------------------

def test_uninstall_removes_everything_the_install_made(host):
    host.python3()
    assert host.install().returncode == 0
    (host.dir / "network").write_text("vaprun0\n")
    (host.dir / "containers").write_text("c0ffee\nbeef\n")
    (host.dir / "volumes").write_text("vrun-warm-a\nvrun-cache-b\n")
    assert host.run("check-clean").returncode == 1
    host.log.write_text("")
    done = host.run("uninstall")
    assert done.returncode == 0, said(done)
    assert list(host.home.rglob("*vapula-runner*")) == []
    calls = host.calls()
    assert any(c.startswith("docker ps --all --quiet --filter label=vapula.runner=1 --filter label=vapula.runner.instance=")
               for c in calls)
    assert "docker rm --force --volumes c0ffee beef" in calls
    assert any(c.startswith("docker volume ls --quiet --filter label=vapula.runner=1 --filter label=vapula.runner.instance=")
               for c in calls)
    assert "docker volume ls --quiet --filter label=vapula.runner=1 --filter label=vapula.runner.kind=cache" in calls
    assert "docker volume rm --force vrun-warm-a vrun-cache-b" in calls
    assert "docker network rm vapula-run" in calls
    assert "docker image rm run-python:local" in calls and "docker image rm run-dotnet8:local" in calls
    # The daemon is stopped before its containers are taken from under it.
    assert calls.index("systemctl --user disable --now vapula-runner.service") < calls.index("docker rm --force --volumes c0ffee beef")
    assert not host.calls("ufw") and not host.calls("iptables")


def test_uninstall_can_keep_the_images_and_dry_run_removes_nothing(host):
    host.python3()
    assert host.install().returncode == 0
    host.log.write_text("")
    done = host.run("uninstall", "--dry-run")
    assert done.returncode == 0, said(done)
    assert host.config.exists() and host.unit.exists() and host.code.is_dir() and host.work.is_dir()
    assert "+ docker image rm run-python:local" in done.stdout and f"+ rm -rf {host.code}" in done.stdout
    assert not [call for call in host.calls() if " rm" in call or "disable" in call]
    done = host.run("uninstall", "--keep-images")
    assert done.returncode == 0 and not host.calls("docker image rm") and not host.code.exists()


def test_check_clean_says_what_is_left(host):
    done = host.run("check-clean")
    assert done.returncode == 0 and "Nothing of the runner is left" in done.stdout
    (host.dir / "volumes").write_text("vrun-warm-a\n")
    host.work.mkdir(parents=True)
    done = host.run("check-clean")
    assert done.returncode == 1
    assert "volume: vrun-warm-a" in done.stdout and f"file: {host.work.parent}" in done.stdout


# --- the root steps, as --dry-run prints them ----------------------------------

def rules(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip().startswith(("-A ", ":", "*filter", "COMMIT"))]


def test_root_steps_refuse_to_run_without_root(host):
    if os.geteuid() == 0:
        pytest.skip("runs as root")
    for command in (("root-install", "--user", "nobody"), ("root-uninstall",), ("root-check",), ("fence-apply",),
                    ("fence-remove",)):
        done = host.run(*command)
        assert done.returncode == 2 and "needs root" in done.stderr
    assert not host.calls("iptables") and not host.calls("systemctl") and not host.calls("ufw allow")


def test_the_fence_blocks_private_ranges_and_lets_the_named_cache_through(host, tmp_path):
    resolv = tmp_path / "resolv.conf"
    resolv.write_text("search lan\nnameserver 192.168.1.1\nnameserver 1.1.1.1\nnameserver fe80::1\n")
    done = host.run("root-install", "--dry-run", "--user", "nobody", "--port", "8787", "--allow", "192.168.1.10:3142",
                    "--resolv-conf", str(resolv), "--no-data-port-rule")
    assert done.returncode == 0, said(done)
    assert rules(done.stdout) == [
        "*filter", ":VAPULA-RUN-FWD - [0:0]", ":VAPULA-RUN-IN - [0:0]",
        "-A VAPULA-RUN-FWD -d 192.168.1.10 -p tcp -m tcp --dport 3142 -j RETURN",
        "-A VAPULA-RUN-FWD -d 192.168.1.1 -p udp -m udp --dport 53 -j RETURN",
        "-A VAPULA-RUN-FWD -d 192.168.1.1 -p tcp -m tcp --dport 53 -j RETURN",
        "-A VAPULA-RUN-IN -d 192.168.1.10 -p tcp -m tcp --dport 3142 -j RETURN",
        "-A VAPULA-RUN-IN -d 192.168.1.1 -p udp -m udp --dport 53 -j RETURN",
        "-A VAPULA-RUN-IN -d 192.168.1.1 -p tcp -m tcp --dport 53 -j RETURN",
        "-A VAPULA-RUN-FWD -d 10.0.0.0/8 -j REJECT --reject-with icmp-port-unreachable",
        "-A VAPULA-RUN-FWD -d 172.16.0.0/12 -j REJECT --reject-with icmp-port-unreachable",
        "-A VAPULA-RUN-FWD -d 192.168.0.0/16 -j REJECT --reject-with icmp-port-unreachable",
        "-A VAPULA-RUN-FWD -d 100.64.0.0/10 -j REJECT --reject-with icmp-port-unreachable",
        "-A VAPULA-RUN-FWD -d 169.254.0.0/16 -j REJECT --reject-with icmp-port-unreachable",
        "-A VAPULA-RUN-IN -j REJECT --reject-with icmp-port-unreachable",
        "COMMIT"]
    # Only packets from the run network are sent there, and nothing accepts: the internet is
    # left to Docker's own rules.
    assert "+ iptables -w -C DOCKER-USER -i vaprun0 -j VAPULA-RUN-FWD || iptables -w -I DOCKER-USER 1 -i vaprun0 -j VAPULA-RUN-FWD" in done.stdout
    assert "+ iptables -w -C INPUT -i vaprun0 -j VAPULA-RUN-IN || iptables -w -I INPUT 1 -i vaprun0 -j VAPULA-RUN-IN" in done.stdout
    assert "ACCEPT" not in "\n".join(rules(done.stdout))
    # Persistence: a root-owned copy of the script, run by a unit at boot and with Docker.
    for expected in ("+ write /etc/vapula-runner/fence.conf (mode 644):", "allow=192.168.1.10:3142", "dns=192.168.1.1",
                     "/usr/local/lib/vapula-runner/install.sh", "+ write /etc/systemd/system/vapula-runner-fence.service",
                     "ExecStart=/usr/local/lib/vapula-runner/install.sh fence-apply", "PartOf=docker.service",
                     "WantedBy=multi-user.target docker.service", "+ systemctl enable vapula-runner-fence.service",
                     "+ loginctl enable-linger nobody", "/run/vapula-runner/fence-vaprun0"):
        assert expected in done.stdout, expected
    assert "dns=1.1.1.1" not in done.stdout
    assert not [call for call in host.calls() if not call.startswith("ufw status")]


def test_name_servers_can_be_named_or_left_out(host, tmp_path):
    resolv = tmp_path / "resolv.conf"
    resolv.write_text("nameserver 10.0.0.2\n")
    done = host.run("root-install", "--dry-run", "--user", "nobody", "--resolv-conf", str(resolv), "--allow-dns", "none")
    assert done.returncode == 0 and "--dport 53" not in done.stdout
    done = host.run("root-install", "--dry-run", "--user", "nobody", "--allow-dns", "192.168.1.1,192.168.1.2")
    assert done.returncode == 0
    assert "-A VAPULA-RUN-FWD -d 192.168.1.2 -p udp -m udp --dport 53 -j RETURN" in done.stdout
    assert "-d 10.0.0.2" not in done.stdout
    assert host.run("root-install", "--dry-run", "--user", "nobody", "--allow-dns", "router.example.lan").returncode == 2


def test_the_data_port_is_opened_in_ufw_when_ufw_is_active(host):
    (host.dir / "ufw").write_text("Status: active\n\nTo  Action  From\n")
    done = host.run("root-install", "--dry-run", "--user", "nobody", "--port", "8799", "--allow-from", "192.168.1.0/24",
                    "--allow-from", "192.168.60.7", "--allow-dns", "none")
    assert done.returncode == 0, said(done)
    assert "+ ufw allow from 192.168.1.0/24 to any port 8799 proto tcp comment vapula-runner\\ data\\ port" in done.stdout
    assert "+ ufw allow from 192.168.60.7 to any port 8799 proto tcp" in done.stdout
    assert "ufw_from=192.168.1.0/24" in done.stdout and "ufw_from=192.168.60.7" in done.stdout
    # Active and no range named: said before anything is done, since the port would be dropped.
    done = host.run("root-install", "--dry-run", "--user", "nobody", "--allow-dns", "none")
    assert done.returncode == 2 and "--allow-from" in done.stderr and "+ " not in done.stdout
    done = host.run("root-install", "--dry-run", "--user", "nobody", "--allow-dns", "none", "--no-data-port-rule")
    assert done.returncode == 0 and "ufw allow" not in done.stdout


def test_an_inactive_ufw_is_left_alone_and_other_firewalls_are_described(host):
    (host.dir / "ufw").write_text("Status: inactive\n")
    done = host.run("root-install", "--dry-run", "--user", "nobody", "--allow-from", "192.168.1.0/24", "--allow-dns", "none")
    assert done.returncode == 0, said(done)
    assert "ufw allow" not in done.stdout and "ufw_from" not in done.stdout
    assert "ufw is inactive here" in done.stdout and "firewall-cmd" in done.stdout and "8787" in done.stdout


def test_root_install_without_the_fence_only_opens_the_port_and_lingers(host):
    (host.dir / "ufw").write_text("Status: active\n")
    done = host.run("root-install", "--dry-run", "--no-fence", "--user", "nobody", "--allow-from", "192.168.1.0/24")
    assert done.returncode == 0, said(done)
    assert "fence=0" in done.stdout and "VAPULA-RUN" not in done.stdout and "vapula-runner-fence.service" not in done.stdout
    assert "+ ufw allow from 192.168.1.0/24" in done.stdout and "+ loginctl enable-linger nobody" in done.stdout


@pytest.mark.parametrize("arguments", [
    ("--user", "root"), ("--user", "no such user"), ("--user", "nobody", "--port", "0"),
    ("--user", "nobody", "--port", "70000"), ("--user", "nobody", "--allow-from", "192.168.1.0/33"),
    ("--user", "nobody", "--allow-from", "lan"), ("--user", "nobody", "--allow", "192.168.1.10"),
    ("--user", "nobody", "--allow", "cache.example.lan:3142"), ("--user", "nobody", "--allow", "192.168.1.300:80"),
    ("--user", "nobody", "--allow", "192.168.1.10:80; reboot"), ("--user", "nobody", "--frobnicate")])
def test_root_install_refuses_what_it_cannot_read(host, arguments):
    done = host.run("root-install", "--dry-run", "--allow-dns", "none", *arguments)
    assert done.returncode == 2, said(done)
    assert "+ " not in done.stdout


def test_fence_apply_runs_with_no_home_as_a_system_unit_starts_it(host, tmp_path):
    # Found on the first real install (hostb, 2026-11-15): systemd starts a system unit with no
    # HOME, the script named its paths from $HOME under `set -u`, and the fence never came up.
    conf = tmp_path / "fence.conf"
    conf.write_text("user=nobody\nport=8787\nfence=1\n")
    env = {"PATH": f"{host.bin}:/usr/bin:/bin", "STUB_LOG": str(host.log), "STUB_DIR": str(host.dir), "LC_ALL": "C"}
    done = subprocess.run(["bash", str(SCRIPT), "fence-apply", "--dry-run", "--conf", str(conf)],
                          capture_output=True, text=True, env=env, timeout=120, cwd="/")
    assert done.returncode == 0, said(done)
    assert "unbound variable" not in done.stderr and "VAPULA-RUN-FWD" in done.stdout


def test_fence_apply_reads_its_settings_and_refuses_a_bad_file(host, tmp_path):
    conf = tmp_path / "fence.conf"
    conf.write_text("# a comment\nuser=nobody\nport=8787\nfence=1\nallow=10.1.2.3:8081\ndns=10.0.0.2\nufw_from=10.0.0.0/8\n")
    done = host.run("fence-apply", "--dry-run", "--conf", str(conf))
    assert done.returncode == 0, said(done)
    found = rules(done.stdout)
    assert found[3] == "-A VAPULA-RUN-FWD -d 10.1.2.3 -p tcp -m tcp --dport 8081 -j RETURN"
    assert found.index("-A VAPULA-RUN-FWD -d 10.1.2.3 -p tcp -m tcp --dport 8081 -j RETURN") < found.index(
        "-A VAPULA-RUN-FWD -d 10.0.0.0/8 -j REJECT --reject-with icmp-port-unreachable")
    assert "+ touch /run/vapula-runner/fence-vaprun0" in done.stdout
    for bad in ("allow=10.1.2.3:8081 -j ACCEPT\n", "dns=$(reboot)\n", "surprise=1\n", "port=x\n"):
        conf.write_text("user=nobody\nport=8787\n" + bad)
        done = host.run("fence-apply", "--dry-run", "--conf", str(conf))
        assert done.returncode == 2 and "+ " not in done.stdout, bad
    conf.write_text("user=nobody\nport=8787\nfence=0\n")
    done = host.run("fence-apply", "--dry-run", "--conf", str(conf))
    assert done.returncode == 0 and "VAPULA-RUN" not in done.stdout
    assert host.run("fence-apply", "--dry-run", "--conf", str(tmp_path / "none")).returncode == 2
    assert not host.calls("iptables")


def test_root_uninstall_takes_the_fence_and_its_files_away(host):
    done = host.run("root-uninstall", "--dry-run")
    assert done.returncode == 0, said(done)
    for expected in ("+ systemctl disable --now vapula-runner-fence.service",
                     "+ systemctl disable --now vapula-runner-fence.timer",
                     "+ iptables -w -D DOCKER-USER -i vaprun0 -j VAPULA-RUN-FWD",
                     "+ iptables -w -D INPUT -i vaprun0 -j VAPULA-RUN-IN", "iptables -w -X VAPULA-RUN-IN",
                     "+ rm -f /run/vapula-runner/fence-vaprun0",
                     "+ rm -f /etc/systemd/system/vapula-runner-fence.service /etc/systemd/system/vapula-runner-fence.timer",
                     "+ rm -rf /etc/vapula-runner /usr/local/lib/vapula-runner"):
        assert expected in done.stdout, expected
    assert not host.calls("iptables") and not host.calls("systemctl")


def test_root_install_installs_fence_timer(host):
    done = host.run("root-install", "--dry-run", "--user", "nobody", "--no-data-port-rule")
    assert done.returncode == 0, said(done)
    assert "+ write /etc/systemd/system/vapula-runner-fence.timer" in done.stdout
    assert "OnUnitActiveSec=1min" in done.stdout
    assert "+ systemctl enable vapula-runner-fence.service vapula-runner-fence.timer" in done.stdout


def test_uninstall_leaves_shared_caches_when_another_runner_is_present(host, tmp_path):
    assert host.install().returncode == 0
    other_home = host.home.parent / "other_runner_home"
    (other_home / ".local/share/vapula-runner/work").mkdir(parents=True)
    host.log.write_text("")
    done = host.run("uninstall", "--dry-run")
    assert done.returncode == 0, said(done)
    assert "leaving shared cache volumes" in done.stdout
    assert "docker volume ls --quiet --filter label=vapula.runner=1 --filter label=vapula.runner.kind=cache" not in host.calls()
    host.log.write_text("")
    done_caches = host.run("uninstall", "--dry-run", "--remove-caches")
    assert done_caches.returncode == 0, said(done_caches)
    assert "leaving shared cache volumes" not in done_caches.stdout
    assert "docker volume ls --quiet --filter label=vapula.runner=1 --filter label=vapula.runner.kind=cache" in host.calls()


def test_the_unit_file_in_the_repository_is_the_hand_install_plus_the_wait(host):
    unit = (RUNNER / "systemd/vapula-runner.service").read_text()
    assert "ExecStart=@PYTHON@ -u -m vapula_runner --config %h/.config/vapula-runner/config.json\n" in unit
    assert unit.count("@PYTHON@") == 1
    assert "[Unit]" in unit and "[Service]" in unit and unit.rstrip().endswith("WantedBy=default.target")


def test_fence_apply_falls_back_to_nftables_when_docker_user_is_absent(host, tmp_path):
    conf = tmp_path / "fence.conf"
    conf.write_text("user=nobody\nport=8787\nfence=1\nallow=10.1.2.3:8081\ndns=10.0.0.2\n")
    # Put a fake nft on PATH and hide iptables-restore so --dry-run selects nftables without invoking iptables.
    bin_dir = tmp_path / "nftbin"
    bin_dir.mkdir()
    for name in ("bash", "cat", "chmod", "cp", "dirname", "grep", "head", "mkdir", "mv", "rm", "rmdir", "sed", "touch"):
        src = Path("/usr/bin") / name
        if not src.exists():
            src = Path("/bin") / name
        if src.exists():
            (bin_dir / name).symlink_to(src)
    (bin_dir / "id").write_text("#!/bin/sh\necho 0\n")
    (bin_dir / "id").chmod(0o755)
    nft = bin_dir / "nft"
    nft.write_text("#!/bin/sh\nexit 0\n")
    nft.chmod(0o755)
    env = {"PATH": str(bin_dir), "HOME": str(host.home)}
    done = subprocess.run(["bash", str(RUNNER / "install.sh"), "fence-apply", "--dry-run", "--conf", str(conf)],
                          env=env, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, said(done)
    assert "+ nft -f -, with:" in done.stdout
    assert "table inet vapula_run_fence {" in done.stdout
    assert 'iifname "vaprun0" ip daddr 10.1.2.3 tcp dport 8081 accept' in done.stdout
    assert 'iifname "vaprun0" ip daddr 10.0.0.2 udp dport 53 accept' in done.stdout
    assert 'iifname "vaprun0" ip daddr 10.0.0.0/8 reject with icmpx type port-unreachable' in done.stdout
    assert 'iifname "vaprun0" meta nfproto ipv6 reject with icmpx type port-unreachable' in done.stdout
    assert "the fence is in place for the run network (vaprun0, nftables)" in done.stdout
