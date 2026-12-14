"""The runner updates itself from the controller when idle (vapula_runner/update.py, vap-mqap.2)."""

from __future__ import annotations

import io
import tarfile
import threading
from pathlib import Path

import pytest

from test_control import Clock, Runs, Script, TOKEN, URL
from test_server import config
from vapula_runner import bundle, control, update

# A stand-in install.sh: it records its arguments, so the test sees what the update ran.
INSTALL = """#!/usr/bin/env bash
printf '%s\\n' "$@" > "$RECORD"
[ -z "$FAIL" ] || { echo "the fence is not in place" >&2; exit 3; }
"""


def runner_tree(root: Path, version="0.2") -> Path:
    (root / "vapula_runner").mkdir(parents=True)
    (root / "vapula_runner/__init__.py").write_text(f"__version__ = {version!r}\n")
    (root / "images/run-python").mkdir(parents=True)
    (root / "images/run-python/Dockerfile").write_text("FROM python\n")
    (root / "install.sh").write_text(INSTALL)
    return root


def packed(tmp_path, version="0.2"):
    root = runner_tree(tmp_path / f"src-{version}", version)
    out = tmp_path / f"bundle-{version}.tar.gz"
    return bundle.pack(root, out), out.read_bytes()


@pytest.fixture
def record(tmp_path, monkeypatch):
    path = tmp_path / "install-args"
    monkeypatch.setenv("RECORD", str(path))
    monkeypatch.delenv("FAIL", raising=False)
    return path


def test_a_checked_bundle_is_installed_with_its_own_install_script(tmp_path, record):
    want, data = packed(tmp_path)
    asked = []
    work = tmp_path / "work"
    work.mkdir()

    def fetch(path, limit):
        asked.append((path, limit))
        return data

    update.apply(fetch, want, True, work_root=str(work), fence=False, python="/usr/bin/python3")
    assert asked == [("/runner/bundle", update.MAX_BUNDLE_BYTES)]
    assert record.read_text().split() == ["install", "--python", "/usr/bin/python3", "--no-start",
                                          "--build-images", "--no-fence"]
    assert list(work.iterdir()) == []       # the staging directory is gone


def test_a_bundle_whose_hash_is_not_the_one_named_is_not_installed(tmp_path, record):
    _, data = packed(tmp_path)
    with pytest.raises(update.UpdateError, match="not installed"):
        update.apply(lambda p, n: data, "f" * 64, False, work_root=str(tmp_path), fence=True)
    assert not record.exists()


def test_a_bundle_that_climbs_out_is_refused(tmp_path, record):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo("../escaped")
        info.size = 1
        tar.addfile(info, io.BytesIO(b"x"))
    with pytest.raises(update.UpdateError, match="unpacked"):
        update.apply(lambda p, n: buf.getvalue(), "a" * 64, False, work_root=str(tmp_path), fence=True)
    assert not (tmp_path.parent / "escaped").exists() and not record.exists()


def test_a_failed_download_or_install_says_why(tmp_path, record, monkeypatch):
    def down(path, limit):
        raise control.ControllerError("the controller answered 404")
    with pytest.raises(update.UpdateError, match="could not be downloaded: the controller answered 404"):
        update.apply(down, "a" * 64, False, work_root=str(tmp_path), fence=True)
    want, data = packed(tmp_path)
    monkeypatch.setenv("FAIL", "1")
    with pytest.raises(update.UpdateError, match="status 3: the fence is not in place"):
        update.apply(lambda p, n: data, want, False, work_root=str(tmp_path), fence=True)


def test_an_update_is_due_only_for_other_hashes_and_not_again_after_it_failed():
    u = update.Updates(True, "old", "img")
    assert not u.due()                      # the controller has named nothing yet
    u.wanted({"code_hash": "old", "images_hash": "img"})
    assert not u.due()
    u.wanted({"code_hash": "old", "images_hash": "img2"})
    assert u.due() and u.build_images()
    u.wanted({"code_hash": "new", "images_hash": "img"})
    assert u.due() and not u.build_images()
    u.failed("install.sh failed")
    assert not u.due() and u.error == "install.sh failed"
    u.wanted({"code_hash": "newer", "images_hash": "img"})
    assert u.due()
    off = update.Updates(False, "old", "img")
    off.wanted({"code_hash": "new"})
    assert not off.due()


def made(tmp_path, *, self_update=True):
    settings = config(tmp_path, controller_url=URL, runner_token=TOKEN, labels=["python"], self_update=self_update)
    script, runs, clock = Script(), Runs(), Clock()
    script.fetch = lambda path, limit: b""      # update.apply is replaced in these tests
    runs.updating = ""
    loop = control.Control(settings, runs, "http://127.0.0.1:8787", controller=script, clock=clock,
                           pressure=lambda: 1.0, cores=lambda: None)
    script.answers["/hosts/heartbeat"] = (200, {"stop": [], "runner": {"code_hash": "c" * 64, "images_hash": ""}})
    return loop, script, runs


def test_an_idle_runner_updates_and_stops_and_a_busy_one_waits(tmp_path, monkeypatch):
    applied, stopped = [], threading.Event()
    monkeypatch.setattr(update, "apply", lambda fetch, want, build, **kw: applied.append((want, build, kw["fence"])))
    loop, script, runs = made(tmp_path)
    loop.on_updated = stopped.set
    runs.live = ["r1"]
    loop.step()                         # registers, hears of the new runner, but a run is going
    loop.step()
    assert not applied and runs.updating == ""
    runs.live = []
    loop._next_beat = 0
    loop.step()
    assert stopped.wait(5)
    assert applied == [("c" * 64, False, False)]
    assert runs.updating                # no run is taken from here until the restart


def test_a_failed_update_takes_runs_again_reports_why_and_is_not_retried(tmp_path, monkeypatch):
    calls = []

    def failing(fetch, want, build, **kw):
        calls.append(want)
        raise update.UpdateError("install.sh failed with status 3: no fence")
    monkeypatch.setattr(update, "apply", failing)
    loop, script, runs = made(tmp_path)
    loop.on_updated = lambda: pytest.fail("a failed update must not stop the runner")
    loop.step()
    for _ in range(50):
        if loop.updates.error:
            break
        threading.Event().wait(0.02)
    assert runs.updating == "" and loop.updates.error.endswith("no fence")
    loop._next_beat = 0
    loop.step()
    assert script.of("/hosts/heartbeat")[-1]["update_error"] == "install.sh failed with status 3: no fence"
    assert calls == ["c" * 64]


def test_without_self_update_the_runner_never_updates(tmp_path, monkeypatch):
    monkeypatch.setattr(update, "apply", lambda *a, **k: pytest.fail("updated without self_update"))
    loop, script, runs = made(tmp_path, self_update=False)
    loop.on_updated = lambda: pytest.fail("stopped without self_update")
    loop.step()
    loop._next_beat = 0
    loop.step()
    assert runs.updating == ""
