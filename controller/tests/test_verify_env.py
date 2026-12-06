"""The verifier's per-repository environment (fleet/verify_env.py, vap-4vqk.8)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from fleet import recovery, verify_env

# The real ones: conftest replaces them for every other test.
REPO_KEY, PREPARE_ALLOWANCE = verify_env.repo_key, verify_env.prepare_allowance


@pytest.fixture
def env_root(tmp_path, monkeypatch):
    root = tmp_path / "verify-env"
    monkeypatch.setattr(verify_env, "ENV_ROOT", root)
    monkeypatch.setattr(verify_env, "repo_key", REPO_KEY)
    monkeypatch.setattr(verify_env, "prepare_allowance", PREPARE_ALLOWANCE)
    return root


@pytest.fixture
def docker(monkeypatch):
    """Records each environment container's script; *results* answers them in order."""
    calls = SimpleNamespace(scripts=[], results=[])
    real_run = subprocess.run

    def run(args, **kwargs):
        if args[0] == "docker" and args[1] == "create":
            calls.scripts.append(args[-1])
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[0] == "docker" and args[1] == "start":
            code, output = calls.results.pop(0) if calls.results else (0, "")
            return subprocess.CompletedProcess(args, code, output, "")
        if args[0] == "docker":
            return subprocess.CompletedProcess(args, 0, "sha256:image\n", "")
        if args[:2] == ["sudo", "chown"]:
            return subprocess.CompletedProcess(args, 0, "", "")
        return real_run(args, **kwargs)

    monkeypatch.setattr(verify_env.subprocess, "run", run)
    return calls


def fake_isolation():
    return SimpleNamespace(
        DOCKER="docker", IMAGE="fleet-worker:latest", CREATE_TIMEOUT_SECONDS=60, CREATE_GRACE_SECONDS=0,
        _name=lambda prefix: f"fleet-{prefix}-1",
        _hardening_args=lambda name, workspace, **kwargs: ["create", "--name", name,
                                                           "--mount", f"src={workspace},dst=/workspace"],
        host_mount_path=lambda path: Path(path), _await_container=lambda name, seconds: None,
        stop_worker=lambda name: None, make_worker_writable=lambda path: None,
        chown_cmd=lambda path: ["sudo", "chown", "-R", "1000", str(path)])


def checkout(path: Path, origin="https://forge.example/acme/widgets.git", **files) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", origin], check=True)
    for name, text in files.items():
        target = path / name.replace("__", "/")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return path


PYPROJECT = """
[project]
name = "widgets"
dependencies = ["httpx>=0.27"]
[project.optional-dependencies]
dev = ["pytest", "fastapi", "widgets[extra]"]
[dependency-groups]
test = ["cryptography"]
"""


def test_requirements_come_from_every_declared_group_but_the_project_itself(tmp_path):
    snapshot = checkout(tmp_path / "c", **{"pyproject.toml": PYPROJECT, "requirements-dev.txt": "rich\n"})
    assert verify_env.python_requirements(snapshot) == (
        ["httpx>=0.27", "pytest", "fastapi", "cryptography"], ["requirements-dev.txt"])


def test_repo_key_reads_the_origin_of_a_checkout_and_of_a_linked_worktree(tmp_path):
    main = checkout(tmp_path / "main", origin="git@forge.example:acme/gadget-tool.git", **{"a": "x"})
    assert REPO_KEY(main) == "acme--gadget-tool"
    subprocess.run(["git", "-C", str(main), "add", "a"], check=True)
    subprocess.run(["git", "-C", str(main), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"],
                   check=True)
    subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", str(tmp_path / "linked")], check=True)
    assert REPO_KEY(tmp_path / "linked") == "acme--gadget-tool"
    assert REPO_KEY(tmp_path) is None


def test_prepare_installs_python_once_and_again_only_when_requirements_change(tmp_path, env_root, docker):
    source = checkout(tmp_path / "c", **{"pyproject.toml": PYPROJECT})
    env = verify_env.prepare(fake_isolation(), source, source, "python -m pytest", 300)
    assert env.python and env.steps == ["python"]
    assert len(docker.scripts) == 1 and "--target /fleet-env/py.new" in docker.scripts[0]
    assert "fastapi" in docker.scripts[0] and "widgets" not in docker.scripts[0]
    record = json.loads((env_root / "acme--widgets" / "record.json").read_text())
    assert record["python"] == ["httpx>=0.27", "pytest", "fastapi", "cryptography"]
    (env_root / "acme--widgets" / "py").mkdir()

    verify_env.prepare(fake_isolation(), source, source, "python -m pytest", 300)
    assert len(docker.scripts) == 1  # unchanged: nothing installed
    (source / "pyproject.toml").write_text(PYPROJECT.replace("pytest\"", "pytest>=8\""))
    verify_env.prepare(fake_isolation(), source, source, "python -m pytest", 300)
    assert len(docker.scripts) == 2
    assert "PYTHONPATH=/fleet-env/py" in env.prefix()


def test_the_verifier_gets_the_environment_read_only_until_it_is_warm(tmp_path):
    cold = " ".join(verify_env.Environment(tmp_path).docker_args(Path))
    assert f"dst={verify_env.MOUNT},readonly" in cold and "dst=/tmp" not in cold and "HOME=" not in cold
    warm = " ".join(verify_env.Environment(tmp_path, warm=True).docker_args(Path))
    assert f"src={tmp_path / 'user'},dst={verify_env.MOUNT}/user " in warm + " "
    assert f"src={tmp_path / 'tmp'},dst=/tmp" in warm and f"HOME={verify_env.MOUNT}/user" in warm
    setup = " ".join(verify_env.Environment(tmp_path).docker_args(Path, setup=True))
    assert "readonly" not in setup and "dst=/tmp" in setup


def test_prepare_runs_npm_and_a_failed_install_lets_the_verify_go_ahead(tmp_path, env_root, docker):
    source = checkout(tmp_path / "c", **{"package.json": "{}", "package-lock.json": "{}"})
    env = verify_env.prepare(fake_isolation(), source, source, "npm test", 300)
    assert env.steps == ["npm install"] and "npm ci" in docker.scripts[0] and not env.failure
    docker.results = [(1, "npm ERR! network")]
    env = verify_env.prepare(fake_isolation(), source, source, "npm test", 300)
    assert env.failure == "npm install failed: npm ERR! network"


def test_a_python_project_installs_its_package_json_only_for_a_node_command(tmp_path, env_root, docker):
    source = checkout(tmp_path / "c", **{"pyproject.toml": PYPROJECT, "package.json": "{}"})
    assert verify_env.prepare(fake_isolation(), source, source, "pytest -q", 300).steps == ["python"]
    assert verify_env.prepare(fake_isolation(), source, source, "pytest && npx jest", 300).steps == [
        "python", "npm install"]


def test_a_checkout_without_origin_gets_no_environment(tmp_path, env_root, docker):
    source = tmp_path / "plain"
    source.mkdir()
    (source / "package.json").write_text("{}")
    assert verify_env.prepare(fake_isolation(), source, source, "npm test", 300) is None
    assert docker.scripts == [] and verify_env.heal(fake_isolation(), source, "npm test", "", 300) is None


def test_heal_installs_a_missing_third_party_module_once(tmp_path, env_root, docker):
    source = checkout(tmp_path / "c", **{"tests__test_a.py": "import yaml\n"})
    detail = "E   ModuleNotFoundError: No module named 'yaml'"
    done = verify_env.heal(fake_isolation(), source, "python -m pytest", detail, 300)
    assert done == "installed the missing Python package pyyaml"
    assert docker.scripts[-1].endswith("--target /fleet-env/py pyyaml")
    assert verify_env.record(env_root / "acme--widgets")["python_extra"] == ["pyyaml"]
    assert verify_env.heal(fake_isolation(), source, "python -m pytest", detail, 300) is None


def test_heal_blames_the_candidate_for_its_own_or_unknown_modules(tmp_path, env_root, docker):
    source = checkout(tmp_path / "c", **{"widgets__core.py": "", "tools__ci__cibot__x.py": ""})
    (source / "tools/ci/cibot/__init__.py").write_text("")
    own = "ModuleNotFoundError: No module named 'widgets.missing'"
    assert verify_env.heal(fake_isolation(), source, "pytest", own, 300) == ""
    assert verify_env.heal(fake_isolation(), source, "pytest", "No module named 'cibot'", 300) == ""
    assert docker.scripts == []
    docker.results = [(1, "ERROR: No matching distribution found for cibot_lib")]
    assert verify_env.heal(fake_isolation(), source, "pytest", "No module named 'cibot_lib'", 300) == ""


def test_heal_that_cannot_reach_pypi_or_the_network_blames_nobody(tmp_path, env_root, docker):
    source = checkout(tmp_path / "c", **{"run.sh": ""})
    docker.results = [(1, "Failed to establish a new connection: [Errno -3] EAI_AGAIN")]
    assert verify_env.heal(fake_isolation(), source, "pytest", "No module named 'yaml'", 300) is None
    docker.results = [(None, "")]
    assert verify_env.heal(fake_isolation(), source, "pytest", "No module named 'yaml'", 300) is None
    docker.results = [(1, "npm error getaddrinfo EAI_AGAIN registry.npmjs.org")]
    assert verify_env.heal(fake_isolation(), source, "sh run.sh", "getaddrinfo EAI_AGAIN", 300) is None
    assert "warmups" not in verify_env.record(env_root / "acme--widgets")


def test_a_deferred_fix_is_made_by_the_next_prepare(tmp_path, env_root, docker):
    source = checkout(tmp_path / "c", **{"widgets.py": ""})
    assert verify_env.defer_heal(source, "No module named 'widgets'") == ""
    assert verify_env.defer_heal(source, "ModuleNotFoundError: No module named 'yaml'") is None
    assert docker.scripts == []
    assert verify_env.prepare_allowance("acme/widgets") == verify_env.PREPARE_SECONDS
    env = verify_env.prepare(fake_isolation(), source, source, "pytest", 300)
    assert docker.scripts[0].endswith("--target /fleet-env/py pyyaml")
    assert env.python and "pending_fault" not in verify_env.record(env_root / "acme--widgets")
    assert verify_env.prepare_allowance("acme/widgets") == 0


def test_heal_warms_up_with_network_for_anything_else(tmp_path, env_root, docker):
    source = checkout(tmp_path / "c", **{"run.sh": "npx likec4\n"})
    detail = "npm error getaddrinfo EAI_AGAIN registry.npmjs.org"
    done = verify_env.heal(fake_isolation(), source, "sh run.sh", detail, 300)
    assert done.startswith("ran the tests once with network")
    assert docker.scripts[-1].endswith("sh run.sh")
    assert verify_env.record(env_root / "acme--widgets")["warmups"] == 1


def test_prepare_allowance_is_spent_once_per_repository(env_root):
    assert verify_env.prepare_allowance("acme/widgets") == verify_env.PREPARE_SECONDS
    (env_root / "acme--widgets").mkdir(parents=True)
    (env_root / "acme--widgets" / "record.json").write_text('{"steps": []}')
    assert verify_env.prepare_allowance("acme/widgets") == 0
    assert verify_env.prepare_allowance(None) == 0


def test_a_network_error_is_an_environment_fault():
    assert recovery.detect_environment_fault("getaddrinfo EAI_AGAIN registry.npmjs.org").startswith(
        "the offline verifier has no network")


def candidate(tmp_path):
    workspace = tmp_path / "w"
    workspace.mkdir()
    return recovery.Candidate(workspace=workspace, head="abc", changed=True, detail="")


@pytest.mark.parametrize("healed, second, passed, fault", [
    ("installed the missing Python package pyyaml", (True, "ok", 0, None), True, ""),
    ("", None, False, ""),  # the candidate's own module: repaired, not retried
    (None, None, False, "missing Python package 'yaml'"),  # nothing to try: infrastructure
    ("ran the tests once with network", (False, "getaddrinfo EAI_AGAIN x", 1, None), False, ""),
])
def test_verify_heals_the_environment_and_verifies_again(tmp_path, healed, second, passed, fault):
    first = (False, "E   ModuleNotFoundError: No module named 'yaml'", 1, None)
    results = [first] + ([second] if second else [])
    with patch.object(recovery.isolation, "verify_with_status", side_effect=results) as verify, \
            patch.object(verify_env, "heal", return_value=healed):
        result = recovery.verify(candidate(tmp_path), "pytest", timeout_seconds=60, capture_exit_code=True)
    assert verify.call_count == len(results)
    assert result.passed is passed and result.environment_fault == fault
    if healed and passed:
        assert result.detail.startswith(f"environment: {healed}")


def test_no_heal_when_the_scan_has_no_time_for_a_second_verify(tmp_path):
    first = (False, "ModuleNotFoundError: No module named 'yaml'", 1, None)
    with patch.object(recovery.isolation, "verify_with_status", return_value=first), \
            patch.object(verify_env, "heal") as heal, \
            patch.object(verify_env, "defer_heal", return_value=None) as defer:
        result = recovery.verify(candidate(tmp_path), "pytest", timeout_seconds=60, capture_exit_code=True,
                                 rerun_seconds=lambda: 90)
    heal.assert_not_called()
    defer.assert_called_once()
    assert result.environment_fault == "missing Python package 'yaml'"


def test_the_verifier_runs_with_the_prepared_environment(tmp_path, env_root, monkeypatch):
    """Through the real isolation.verify_with_status and its hardening arguments."""
    from fleet import isolation
    source = checkout(tmp_path / "c", **{"pyproject.toml": PYPROJECT})
    created = []

    def run(args, **kwargs):
        if Path(args[0]).name == "limited-docker":
            return subprocess.CompletedProcess(args, 0, "1 passed", "")
        if args[:2] == [isolation.DOCKER, "create"] or args[:1] == ["create"]:
            created.append(args)
        if args[:2] == ["sudo", "chown"] or args[0] == isolation.DOCKER:
            return subprocess.CompletedProcess(args, 0, "", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(isolation, "_POOL_VERIFIER", None)
    monkeypatch.setattr(isolation, "stop_worker", lambda name: None)
    passed, _detail, _code, _digest = isolation.verify_with_status(source, "pytest -q", timeout_seconds=60)
    assert passed
    setup, verifier = created[0], created[-1]
    assert "--network" in setup and setup[setup.index("--network") + 1] != "none"
    assert verifier[verifier.index("--network") + 1] == "none"
    assert f"dst={verify_env.MOUNT},readonly" in " ".join(verifier)
    assert verifier[-1].startswith("umask 0007; export PATH=/fleet-env/py/bin:$PATH")


def test_setup_containers_never_see_a_remote_credential(tmp_path, env_root, docker):
    source = checkout(tmp_path / "c", origin="https://bot:secret@forge.example/acme/widgets.git",
                      **{"package.json": "{}"})
    assert verify_env.prepare(fake_isolation(), source, source, "npm test", 300).steps == ["npm install"]
    assert "secret" not in (source / ".git" / "config").read_text()
    assert "https://forge.example/acme/widgets.git" in (source / ".git" / "config").read_text()


def test_a_repository_learns_a_longer_verify_limit_from_each_timeout(tmp_path, env_root):
    source = checkout(tmp_path / "c")
    assert verify_env.learned_timeout(source=source) == 0
    assert verify_env.note_timeout(source, 300) == 600
    assert verify_env.note_timeout(source, 600) == 1200
    assert verify_env.learned_timeout(repo="acme/widgets") == 1200 == verify_env.learned_timeout(source=source)
    assert verify_env.note_timeout(source, 2400) == 3600
    assert verify_env.note_timeout(source, 3600) == 0  # the cap: no more to learn
    assert verify_env.learned_timeout(repo="other/repo") == 0


def test_verify_uses_the_learned_limit_and_reports_raising_it(tmp_path, env_root):
    source = checkout(tmp_path / "c")
    verify_env.note_timeout(source, 300)
    slow = (False, "....\nverification timed out after 600s", None, None)
    with patch.object(recovery.isolation, "verify_with_status", return_value=slow) as verify:
        result = recovery.verify(recovery.Candidate(source, "abc", True, ""), "pytest",
                                 timeout_seconds=300, capture_exit_code=True)
    assert verify.call_args.kwargs["timeout_seconds"] == 600
    assert result.timed_out and result.raised_timeout == 1200
