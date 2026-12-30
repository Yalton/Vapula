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


def test_a_new_workspace_names_the_port_in_its_config(tmp_path):
    load().write(tmp_path, host="beads.example.net", port=3399, user="beads", database="my_db", prefix="my-db")
    beads = tmp_path / ".beads"
    assert (beads / "dolt-server.port").read_text() == "3399\n"
    assert (beads / "config.yaml").read_text() == "dolt.auto-start: false\nissue-prefix: my-db\ndolt.port: 3399\n"


@pytest.mark.parametrize("before, after", [
    (None, "dolt.port: 3399\n"),
    ("# made by bd init\nsync.remote: x", "# made by bd init\nsync.remote: x\ndolt.port: 3399\n"),
    ("dolt.port: 1\nactor: me\n", "dolt.port: 3399\nactor: me\n"),
])
def test_moving_the_port_also_puts_it_in_the_config(tmp_path, before, after):
    (tmp_path / "metadata.json").write_text('{"dolt_server_port": 3399, "dolt_database": "x"}')
    if before is not None:
        (tmp_path / "config.yaml").write_text(before)
    load().move_port_to_port_file(tmp_path)
    assert (tmp_path / "config.yaml").read_text() == after
    assert (tmp_path / "dolt-server.port").read_text() == "3399\n"
    assert "dolt_server_port" not in (tmp_path / "metadata.json").read_text()
