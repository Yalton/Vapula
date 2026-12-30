"""Tests for bin/install-presence-hook; every target is a temp directory."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "bin" / "install-presence-hook"
NAMES = ["agy_capture.py", "bead_commands.py", "bridge.py", "early_exit.py", "hook.py", "hook_quick.py",
         "mail_mcp.py", "mail_signing.py"]


def run(tmp_path, *extra, check=None):
    target = tmp_path / "bridge"
    r = subprocess.run(
        [sys.executable, str(SCRIPT), "--target", str(target),
         "--opencode-target", str(tmp_path / "oc"), *extra],
        capture_output=True, text=True, cwd=tmp_path,
    )
    return r, target


def backups(tmp_path):
    return sorted(p.name for p in tmp_path.glob("bridge.bak-*"))


def test_first_install(tmp_path):
    r, target = run(tmp_path)
    assert r.returncode == 0, r.stderr
    for n in NAMES:
        f = target / n
        assert f.read_bytes() == (REPO / "adapters/coordination-bridge" / n).read_bytes()
        assert f.stat().st_mode & 0o777 == 0o644
    assert sorted(os.listdir(target)) == NAMES  # no temp files left
    assert backups(tmp_path) == []
    assert not (tmp_path / "oc").exists()  # opencode target absent: skipped


def test_update_makes_backup_and_reports_unchanged(tmp_path):
    run(tmp_path)
    target = tmp_path / "bridge"
    (target / "hook.py").write_text("# old\n")
    r, _ = run(tmp_path)
    assert r.returncode == 0, r.stderr
    assert f"updated: {target / 'hook.py'}" in r.stdout
    assert f"unchanged: {target / 'bridge.py'}" in r.stdout
    (bak,) = backups(tmp_path)
    assert (tmp_path / bak / "hook.py").read_text() == "# old\n"
    assert (target / "hook.py").read_bytes() == (REPO / "adapters/coordination-bridge/hook.py").read_bytes()
    # a second run changes nothing and makes no backup
    r, _ = run(tmp_path)
    assert "updated" not in r.stdout and backups(tmp_path) == [bak]


def fake_repo(tmp_path, hook=b"x = 1\n"):
    """Point the script at a copy of the repo layout with a modified hook.py."""
    root = tmp_path / "repo"
    (root / "bin").mkdir(parents=True)
    shutil.copy(SCRIPT, root / "bin" / "install-presence-hook")
    src = root / "adapters/coordination-bridge"
    src.mkdir(parents=True)
    for n in NAMES:
        (src / n).write_bytes(b"y = 2\n")
    (src / "hook.py").write_bytes(hook)
    return root


def run_fake(root, tmp_path, *extra):
    return subprocess.run(
        [sys.executable, str(root / "bin/install-presence-hook"), "--target",
         str(tmp_path / "bridge"), "--opencode-target", str(tmp_path / "oc"), *extra],
        capture_output=True, text=True,
    )


@pytest.mark.parametrize("bad,msg", [(b"", "empty"), (b"def (:\n", "compile")])
def test_refuses_bad_source_and_leaves_target_untouched(tmp_path, bad, msg):
    root = fake_repo(tmp_path, hook=bad)
    target = tmp_path / "bridge"
    target.mkdir()
    (target / "hook.py").write_text("# live\n")
    r = run_fake(root, tmp_path)
    assert r.returncode == 1 and msg in r.stderr
    assert os.listdir(target) == ["hook.py"]
    assert (target / "hook.py").read_text() == "# live\n"
    assert backups(tmp_path) == []


def test_refusal_on_first_install_creates_nothing(tmp_path):
    root = fake_repo(tmp_path, hook=b"")
    assert run_fake(root, tmp_path).returncode == 1
    assert not (tmp_path / "bridge").exists()


def test_from_rev_uses_git_show(tmp_path):
    root = fake_repo(tmp_path, hook=b"v = 1\n")
    g = lambda *a: subprocess.run(["git", "-C", str(root), "-c", "user.name=t",
                                   "-c", "user.email=t@t", *a], check=True, capture_output=True)
    g("init", "-q")
    g("add", ".")
    g("commit", "-qm", "one")
    (root / "adapters/coordination-bridge/hook.py").write_bytes(b"v = 2\n")  # uncommitted
    r = run_fake(root, tmp_path, "--from", "HEAD")
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "bridge/hook.py").read_bytes() == b"v = 1\n"
    assert run_fake(root, tmp_path, "--from", "nonexistent").returncode == 1


@pytest.mark.parametrize("missing", [["mail_signing.py"], ["bead_commands.py", "early_exit.py", "hook_quick.py"],
                                     ["bead_commands.py", "early_exit.py", "mail_signing.py", "hook_quick.py"]])
def test_from_rev_can_install_a_revision_before_later_files(tmp_path, missing):
    root = fake_repo(tmp_path)
    for name in missing:
        (root / "adapters/coordination-bridge" / name).unlink()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "--no-gpg-sign", "-qm", "Before the later files"], cwd=root, check=True)

    r = run_fake(root, tmp_path, "--from", "HEAD")
    assert r.returncode == 0, r.stderr
    assert sorted(os.listdir(tmp_path / "bridge")) == [n for n in NAMES if n not in missing]


def test_dry_run_changes_nothing(tmp_path):
    r, target = run(tmp_path, "--dry-run")
    assert r.returncode == 0 and "would be new" in r.stdout
    assert not target.exists()
    run(tmp_path)
    (target / "hook.py").write_text("# old\n")
    r, _ = run(tmp_path, "--dry-run")
    assert "would be updated" in r.stdout
    assert (target / "hook.py").read_text() == "# old\n"
    assert backups(tmp_path) == [] and sorted(os.listdir(target)) == NAMES


def test_prunes_to_newest_five_backups(tmp_path):
    run(tmp_path)
    target = tmp_path / "bridge"
    for i in range(7):
        (tmp_path / f"bridge.bak-2020010100000{i}").mkdir()
    (target / "hook.py").write_text("# old\n")
    r, _ = run(tmp_path)
    assert r.returncode == 0, r.stderr
    left = backups(tmp_path)
    assert len(left) == 5
    assert "bridge.bak-20200101000000" not in left and "bridge.bak-20200101000001" not in left
    assert any(not n.startswith("bridge.bak-2020") for n in left)  # newest kept


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_opencode_installed_only_when_target_exists(tmp_path):
    (tmp_path / "oc").mkdir()
    r, _ = run(tmp_path)
    assert r.returncode == 0, r.stderr
    got = set(os.listdir(tmp_path / "oc"))
    assert "package.json" in got and "index.js" in got
    assert not any(n.endswith(".test.js") for n in got)
