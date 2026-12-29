"""controller/scripts/prune-releases.sh, run against a fake home."""

import os
import subprocess
import time
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "controller" / "scripts" / "prune-releases.sh"


def run(home: Path, *args: str) -> subprocess.CompletedProcess:
    env = {"PATH": os.environ["PATH"], "HOME": str(home)}
    return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True)


def fake_releases(home: Path, count: int, live: int) -> list[str]:
    """count releases, oldest first, with current pointing at index live."""
    rel = home / "agent-fleet" / "releases"
    rel.mkdir(parents=True)
    names = [f"{i:012x}" for i in range(count)]
    now = time.time()
    for i, name in enumerate(names):
        (rel / name / "bin").mkdir(parents=True)
        os.utime(rel / name, (now - 1000 + i, now - 1000 + i))
    (home / "agent-fleet" / "current").symlink_to(rel / names[live])
    return names


def left(home: Path) -> set[str]:
    return {p.name for p in (home / "agent-fleet" / "releases").iterdir()}


def test_the_newest_releases_and_the_live_one_are_kept(tmp_path):
    names = fake_releases(tmp_path, 8, live=1)
    out = run(tmp_path, "3")
    assert out.returncode == 0, out.stderr
    assert left(tmp_path) == {names[7], names[6], names[5], names[1]}
    assert "removed 4 old release(s); 4 kept" in out.stdout


def test_other_files_in_the_releases_folder_are_left_alone(tmp_path):
    fake_releases(tmp_path, 4, live=3)
    (tmp_path / "agent-fleet" / "releases" / "notes").mkdir()
    assert run(tmp_path, "1").returncode == 0
    assert "notes" in left(tmp_path)
    assert len(left(tmp_path)) == 2


def test_nothing_is_removed_when_there_are_few_releases(tmp_path):
    names = fake_releases(tmp_path, 2, live=1)
    out = run(tmp_path, "5")
    assert out.returncode == 0 and out.stdout == ""
    assert left(tmp_path) == set(names)


def test_a_bad_keep_count_is_refused(tmp_path):
    names = fake_releases(tmp_path, 3, live=2)
    for bad in ("0", "x", ""):
        assert run(tmp_path, bad).returncode == 2
    assert left(tmp_path) == set(names)
