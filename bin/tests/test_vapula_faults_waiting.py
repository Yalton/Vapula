"""vapula-faults-waiting exits 0 with the ids of waiting fault beads, 1 when none wait, 2 on an error (vap-i6ch)."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1] / "vapula-faults-waiting"
NOW = datetime(2026, 12, 28, 20, 0, tzinfo=timezone.utc)


def load():
    loader = importlib.machinery.SourceFileLoader("vapula_faults_waiting", str(BIN))
    spec = importlib.util.spec_from_loader("vapula_faults_waiting", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def stamp(ago: timedelta) -> str:
    return (NOW - ago).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_only_unclaimed_or_long_quiet_claimed_fault_beads_wait():
    fw = load()
    beads = [
        {"id": "f-open", "status": "open", "labels": ["agent-fault", "agent-fault:verify_failed"]},
        {"id": "f-canary", "status": "open", "labels": ["canary-fault"]},
        {"id": "f-claimed", "status": "in_progress", "assignee": "claude", "labels": ["agent-fault"],
         "updated_at": stamp(timedelta(hours=1))},
        {"id": "f-stale", "status": "in_progress", "assignee": "claude", "labels": ["agent-fault"],
         "updated_at": stamp(timedelta(hours=13))},
        {"id": "f-assigned", "status": "open", "assignee": "codex", "labels": ["agent-fault"],
         "updated_at": stamp(timedelta(hours=2))},
        {"id": "f-deferred", "status": "deferred", "labels": ["agent-fault"]},
        {"id": "f-closed", "status": "closed", "labels": ["canary-fault"]},
        {"id": "plain", "status": "open", "labels": ["bug"]},
    ]
    assert fw.waiting(beads, NOW) == ["f-canary", "f-open", "f-stale"]


def fake_bd(tmp_path: Path, stdout: str, code: int = 0) -> dict:
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    script = bindir / "bd"
    script.write_text(f"#!/bin/sh\ncat <<'JSON'\n{stdout}\nJSON\nexit {code}\n")
    script.chmod(0o755)
    return {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"}


def run(tmp_path: Path, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(BIN), "--repo", str(tmp_path)], env=env,
                          capture_output=True, text=True, check=False)


def test_exit_codes(tmp_path):
    some = run(tmp_path / "a", fake_bd(_mk(tmp_path / "a"), '[{"id":"vap-x","status":"open","labels":["agent-fault"]}]'))
    assert (some.returncode, some.stdout) == (0, "vap-x\n")
    none = run(tmp_path / "b", fake_bd(_mk(tmp_path / "b"), "[]"))
    assert (none.returncode, none.stdout) == (1, "")
    failed = run(tmp_path / "c", fake_bd(_mk(tmp_path / "c"), "", code=3))
    assert failed.returncode == 2 and "bd list failed" in failed.stderr
    garbled = run(tmp_path / "d", fake_bd(_mk(tmp_path / "d"), "not json"))
    assert garbled.returncode == 2


def _mk(path: Path) -> Path:
    path.mkdir()
    return path


@pytest.mark.skipif(shutil.which("bd") is None, reason="bd is not installed")
def test_a_real_bead_nobody_claims_waits_until_claimed(tmp_path):
    env = {**os.environ, "BEADS_DIR": ""}
    for args in (["git", "init", "-q"], ["bd", "init", "--prefix", "flt", "--quiet"]):
        if subprocess.run(args, cwd=tmp_path, env=env, capture_output=True, check=False).returncode != 0:
            pytest.skip(f"{' '.join(args)} failed")
    none = run(tmp_path, env)
    assert none.returncode == 1
    made = subprocess.run(["bd", "create", "In tally, the tests do not pass", "-l", "agent-fault", "--silent"],
                          cwd=tmp_path, env=env, capture_output=True, text=True, check=True)
    bead_id = made.stdout.strip().splitlines()[-1]
    some = run(tmp_path, env)
    assert (some.returncode, some.stdout) == (0, bead_id + "\n")
    subprocess.run(["bd", "update", bead_id, "--claim"], cwd=tmp_path, env=env, capture_output=True, check=True)
    assert run(tmp_path, env).returncode == 1
