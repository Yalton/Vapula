"""Direct publication with a pre-existing verification failure or no test suite."""

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from fleet import isolation, project, recovery
from vapula import config, engine
from vapula.store import Store


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def publication(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    root = tmp_path
    remote = root / "source"
    remote.mkdir()
    git(remote, "init", "-b", "integration")
    git(remote, "config", "user.email", "test@example.com")
    git(remote, "config", "user.name", "Test")
    store = Store(root / "vapula.db")
    cfg = config.Config(
        (config.Contact("local", "Local", "local", None, ("direct",)),),
        ("yalt/*",), config.hash_password("pw"),
    )
    forge = MagicMock()
    forge.clone_url.return_value = str(remote)
    forge.open_pull.return_value = {"number": 15, "html_url": "https://gitea.test/yalt/demo/pulls/15"}
    eng = engine.Engine(store, cfg, forge, MagicMock(), workspace_root=root, token="fixture-token")
    commands, base_paths = [], []
    base_unavailable = False
    launches = {}
    run = subprocess.run
    verify_base = eng._verify_base

    def run_base(*args):
        try:
            return verify_base(*args)
        finally:
            assert all(not path.exists() for path in base_paths)

    def docker(args, **kwargs):
        if args[0] == isolation.DOCKER:
            if args[1] == "create":
                launches[args[args.index("--name") + 1]] = args
            elif args[1] == "inspect":
                return subprocess.CompletedProcess(args, 1, "", "No such container")
            elif args[1] == "rm":
                launches.pop(args[-1])
            else:
                raise AssertionError(args)
            return subprocess.CompletedProcess(args, 0, "", "")
        if Path(args[0]).name == "limited-docker":
            launch = launches[args[-1]]
            mount = next(arg for arg in launch if arg.endswith(",dst=/workspace"))
            snapshot = Path(mount.removeprefix("type=bind,src=").removesuffix(",dst=/workspace"))
            commands.append((launch[-1], launch[-3], launch[launch.index("--network") + 1],
                             launch[launch.index("--workdir") + 1], kwargs["timeout"]))
            result = run(["/bin/sh", "-c", launch[-1]], cwd=snapshot, capture_output=True, text=True)
            return subprocess.CompletedProcess(args, result.returncode, result.stdout, result.stderr)
        if args[:2] == ["sudo", "chown"]:
            return subprocess.CompletedProcess(args, 0, "", "")
        return run(args, **kwargs)

    launch_verify = isolation.verify_with_status

    def capture_base(path, *args, **kwargs):
        if Path(path).parent.name.startswith("vapula-base-verify-"):
            base_paths.append(Path(path).parent)
            if base_unavailable:
                raise OSError("base verifier unavailable")
        return launch_verify(path, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", docker)
    monkeypatch.setattr(isolation, "verify_with_status", capture_base)
    monkeypatch.setattr(eng, "_verify_base", run_base)

    def publish(*, base_script=None, branch_script=None, command=project.DEFAULT_VERIFY_COMMAND,
                base_tests=False, delete_tests=False, created=False, base_error=False,
                fleet_json=None, **settings):
        nonlocal base_unavailable
        base_unavailable = base_error
        (remote / "README.md").write_text("# demo\n")
        if base_script is not None:
            (remote / "verify.sh").write_text(base_script)
        if fleet_json is not None:
            (remote / ".fleet.json").write_text(fleet_json)
        if base_tests:
            (remote / "tests").mkdir()
            (remote / "tests/test_ok.py").write_text(
                "import unittest\nclass Example(unittest.TestCase):\n    def test_ok(self): pass\n")
        git(remote, "add", ".")
        git(remote, "commit", "-m", "starting commit")
        base = git(remote, "rev-parse", "HEAD")
        worker = root / "worker"
        git(root, "clone", str(remote), str(worker))
        # The original SHA, rather than the current head of the integration branch, is the baseline.
        (remote / "README.md").write_text("# later\n")
        git(remote, "commit", "-am", "advance integration")
        if branch_script is not None:
            (worker / "verify.sh").write_text(branch_script)
        if delete_tests:
            (worker / "tests/test_ok.py").unlink()
            (worker / "tests").rmdir()
        (worker / "architecture").mkdir()
        (worker / "architecture/demo.c4").write_text("model {}\n")
        (worker / recovery.TOOL_CACHE).mkdir()
        (worker / recovery.TOOL_CACHE / "marker").touch()
        repo = "yalt/demo"
        forge.settings.return_value = dict(project.DEFAULTS, verify_command=command,
                                          publication_review=False, **settings)
        tid = store.create_direct("local", repo, "Add architecture map")
        store.set_repo(tid, repo, created=created)
        store.set_state(tid, "publishing", retries_used=1)
        attempt = store.new_attempt(tid, "fleet/arch-map", str(worker), "local", model="m")
        store.update_attempt(attempt, starting_sha=base, stage="launched", status="FINISHED",
                             finished_at="2026-11-24T00:00:00Z")
        eng.step(store.thread(tid))
        thread = store.thread(tid)
        body = ""
        if forge.open_pull.called:
            assert git(remote, "show", "fleet/arch-map:architecture/demo.c4") == "model {}"
            body = forge.open_pull.call_args.kwargs["body"]
        assert not launches
        return thread, body, commands, base_paths

    return publish


def test_verify_base_failure_publishes_with_note_and_same_verifier_environment(publication):
    script = """set -e
git rev-parse --is-inside-work-tree >/dev/null
git rev-parse refs/remotes/origin/integration >/dev/null
test -f .fleet-cache/marker
grep -qx '# demo' README.md
echo "ModuleNotFoundError: No module named 'ancilla_lib'"
elapsed=0.3
if test -f architecture/demo.c4; then elapsed=0.7; fi
echo "===== 78 errors in ${elapsed}s ====="
exit 1
"""
    thread, body, commands, base_paths = publication(
        base_script=script, command="sh verify.sh", verify_timeout_seconds=120,
    )
    assert thread["state"] == "awaiting-ci", thread["reason"]
    assert "verification fails on base too: ModuleNotFoundError" in body
    assert len(base_paths) == 1
    assert commands == [("umask 0007; sh verify.sh", isolation.IMAGE, "none", "/workspace", 120)] * 2


@pytest.mark.parametrize("base_script", [
    "exit 0",
    "echo 'assertion failed in another test'; exit 1",
    "echo 'assertion failed'; exit 2",
])
def test_verify_branch_failure_stalls_when_base_passes_or_fails_differently(publication, base_script):
    thread, body, commands, base_paths = publication(
        base_script=base_script, branch_script="echo 'assertion failed'; exit 1", command="sh verify.sh",
    )
    assert thread["state"] == "stalled", thread["reason"]
    assert "assertion failed" in thread["reason"]
    assert not body
    assert len(commands) == 2 and len(base_paths) == 1


def test_verify_success_does_not_run_base(publication):
    thread, body, commands, base_paths = publication(
        base_script="exit 1", branch_script="exit 0", command="sh verify.sh",
    )
    assert thread["state"] == "awaiting-ci", thread["reason"]
    assert "Verification note" not in body
    assert len(commands) == 1 and not base_paths


def test_verify_base_error_cleans_up_and_keeps_the_branch_failure(publication):
    thread, body, commands, base_paths = publication(
        base_script="echo 'branch failure'; exit 1", command="sh verify.sh", base_error=True,
    )
    assert thread["state"] == "stalled", thread["reason"]
    assert "branch failure" in thread["reason"]
    assert not body
    assert len(commands) == 1 and len(base_paths) == 1


def test_verify_default_with_no_tests_directory_publishes_with_note(publication):
    thread, body, commands, base_paths = publication()
    assert thread["state"] == "awaiting-ci", thread["reason"]
    assert "nothing to verify: repository has no `tests/` directory" in body
    assert not commands and not base_paths


@pytest.mark.parametrize("created", [False, True])
def test_verify_default_requires_tests_when_deleted_or_creating_repo(publication, created):
    thread, body, commands, base_paths = publication(
        created=created, base_tests=not created, delete_tests=not created,
    )
    assert thread["state"] == "stalled", thread["reason"]
    assert "no tests found" in thread["reason"]
    assert not body
    assert len(commands) == 1 and not base_paths


@pytest.mark.parametrize("base_script", [None, "echo 'missing dependency'; exit 1"])
def test_verify_waiver_still_requires_configured_e2e(publication, base_script):
    command = project.DEFAULT_VERIFY_COMMAND if base_script is None else "sh verify.sh"
    thread, body, commands, _ = publication(base_script=base_script, command=command,
                                             e2e_command="echo 'product check failed'; exit 1")
    assert thread["state"] == "stalled", thread["reason"]
    assert "product check failed" in thread["reason"]
    assert not body
    assert commands[-1][0] == "umask 0007; echo 'product check failed'; exit 1"


def test_verify_silent_failure_on_both_sides_still_stalls(publication):
    # An exit status alone does not say which check failed (review of #473).
    thread, body, commands, base_paths = publication(base_script="exit 1", command="sh verify.sh")
    assert thread["state"] == "stalled", thread["reason"]
    assert not body
    assert len(commands) == 2 and len(base_paths) == 1


def test_verify_compares_whole_output_not_only_the_kept_tail(publication):
    # Detail keeps only the last 12000 characters; a different failure before that must still count.
    tail = "x" * 13000
    thread, body, _, base_paths = publication(
        base_script=f"echo 'FAIL test_a'; echo '{tail}'; exit 1",
        branch_script=f"echo 'FAIL test_b'; echo '{tail}'; exit 1",
        command="sh verify.sh",
    )
    assert thread["state"] == "stalled", thread["reason"]
    assert not body
    assert len(base_paths) == 1


@pytest.mark.parametrize("fleet_json", ["{not json", "[]", '{"verify_command": "python -m unittest discover -s tests -v"}'])
def test_verify_no_tests_waiver_needs_a_deliberate_default(publication, fleet_json):
    # A .fleet.json project.config could not read falls back to the default command; that must not waive.
    thread, body, _, _ = publication(fleet_json=fleet_json)
    assert thread["state"] == "stalled", thread["reason"]
    assert not body


def test_verify_no_tests_waiver_with_fleet_json_that_sets_no_command(publication):
    thread, body, _, _ = publication(fleet_json='{"types": ["web-service"]}')
    assert thread["state"] == "awaiting-ci", thread["reason"]
    assert "nothing to verify" in body


def test_stale_base_checkouts_are_reaped(publication, tmp_path):
    import os, time
    stale = tmp_path / (engine.BASE_VERIFY_PREFIX + "old")
    (stale / "repo").mkdir(parents=True)
    old = time.time() - engine.BASE_VERIFY_MAX_AGE_SECONDS - 60
    os.utime(stale, (old, old))
    fresh = tmp_path / (engine.BASE_VERIFY_PREFIX + "new")
    fresh.mkdir()
    publication(base_script="echo 'missing dependency'; exit 1", command="sh verify.sh")
    assert not stale.exists() and fresh.exists()


def test_beaded_job_waives_pre_existing_base_verification_failure_and_notes_pr(tmp_path, monkeypatch):
    """vap-o7ih: beaded direct jobs (all Forge/local jobs) use the same base-failure waiver as single-session jobs."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    root = tmp_path
    remote = root / "source"
    remote.mkdir()
    git(remote, "init", "-b", "integration")
    git(remote, "config", "user.email", "test@example.com")
    git(remote, "config", "user.name", "Test")
    (remote / "README.md").write_text("# demo\n")
    (remote / "verify.sh").write_text("echo \"ModuleNotFoundError: No module named 'vikman'\"; exit 1\n")
    git(remote, "add", ".")
    git(remote, "commit", "-m", "starting commit")
    base = git(remote, "rev-parse", "HEAD")

    store = Store(root / "vapula.db")
    cfg = config.Config(
        (config.Contact("local", "Local", "local", None, ("direct",)),),
        ("yalt/*",), config.hash_password("pw"),
    )
    forge = MagicMock()
    forge.clone_url.return_value = str(remote)
    forge.open_pull.return_value = {"number": 22, "html_url": "https://gitea.test/yalt/vikman/pulls/22"}
    forge.settings.return_value = dict(project.DEFAULTS, verify_command="sh verify.sh",
                                       publication_review=False)
    eng = engine.Engine(store, cfg, forge, MagicMock(), workspace_root=root, token="fixture-token", beads=True)

    launches = {}
    run = subprocess.run

    def docker(args, **kwargs):
        if args[0] == isolation.DOCKER:
            if args[1] == "create":
                launches[args[args.index("--name") + 1]] = args
            elif args[1] == "inspect":
                return subprocess.CompletedProcess(args, 1, "", "No such container")
            elif args[1] == "rm":
                launches.pop(args[-1])
            else:
                raise AssertionError(args)
            return subprocess.CompletedProcess(args, 0, "", "")
        if Path(args[0]).name == "limited-docker":
            launch = launches[args[-1]]
            mount = next(arg for arg in launch if arg.endswith(",dst=/workspace"))
            snapshot = Path(mount.removeprefix("type=bind,src=").removesuffix(",dst=/workspace"))
            result = run(["/bin/sh", "-c", launch[-1]], cwd=snapshot, capture_output=True, text=True)
            return subprocess.CompletedProcess(args, result.returncode, result.stdout, result.stderr)
        if args[:2] == ["sudo", "chown"]:
            return subprocess.CompletedProcess(args, 0, "", "")
        return run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", docker)

    tid = store.create_direct("local", "yalt/vikman", "Delete unused helpers")
    store.set_plan(tid, 0, [{"title": "Delete unused helpers", "description": "Delete dead code",
                             "acceptance": "Helpers removed"}], "planner")
    thread_repo = root / f"{tid}-1-thread"
    git(root, "clone", str(remote), str(thread_repo))
    worker = root / f"{tid}-1-bead1-1"
    git(root, "clone", str(thread_repo), str(worker))
    (worker / "README.md").write_text("# demo updated\n")

    store.set_state(tid, "publishing", bead_seq=1, retries_used=1)
    attempt = store.new_attempt(tid, f"direct/{tid}", str(worker), "local", bead_seq=1, model="m")
    store.update_attempt(attempt, starting_sha=base, stage="launched", status="FINISHED",
                         finished_at="2026-11-25T00:00:00Z")

    # Step 1: _publish_bead verifies, compares with base, waives pre-existing ModuleNotFoundError, lands series.
    eng.step(store.thread(tid))
    assert store.thread(tid)["state"] == "publishing"
    assert store.thread(tid)["bead_seq"] == 2
    # Step 2: push and open PR with Verification note.
    eng.step(store.thread(tid))
    thread = store.thread(tid)
    assert thread["state"] == "awaiting-ci", thread["reason"]
    body = forge.open_pull.call_args.kwargs["body"]
    assert "Verification note" in body
    assert "verification fails on base too: ModuleNotFoundError" in body
