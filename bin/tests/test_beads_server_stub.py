"""The beads server stub's command runner (vap-prjq, vap-fnvb)."""
from __future__ import annotations

import importlib.util
import subprocess
import sys
import time
from pathlib import Path

import pytest

STUB = Path(__file__).resolve().parents[1] / "beads_server_stub.py"


def load():
    spec = importlib.util.spec_from_file_location("beads_server_stub", STUB)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_timeout_kills_a_descendant_in_its_own_session(tmp_path):
    """A fake bd whose child, in a session of its own as `bd init`'s was,
    sleeps past the timeout and then writes metadata: after the timeout the
    write never happens (vap-fnvb)."""
    stub = load()
    marker = tmp_path / "metadata.json"
    child = (f"import time; time.sleep(1.5); open({str(marker)!r}, 'w').write('server')")
    fake_bd = tmp_path / "bd"
    fake_bd.write_text(
        "#!/usr/bin/env python3\n"
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {child!r}], start_new_session=True)\n"
        "time.sleep(30)\n")
    fake_bd.chmod(0o755)
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        stub.run([str(fake_bd), "init"], cwd=tmp_path, timeout=0.5)
    assert time.monotonic() - started < 10
    time.sleep(2.5)
    assert not marker.exists(), "the orphaned child finished init after the timeout"


def test_a_command_that_finishes_returns_its_output(tmp_path):
    stub = load()
    done = stub.run([sys.executable, "-c", "print('ok')"], cwd=tmp_path, timeout=10)
    assert done.stdout.strip() == "ok"
