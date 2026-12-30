"""controller/scripts/bd-user-port.sh, the port line deploy.sh puts in the host's bd config."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "controller" / "scripts" / "bd-user-port.sh"
BD_WROTE = "metrics:\n    disabled: true\n    notice_shown: true\nno-git-ops: true\n"


def run(home, *args):
    return subprocess.run(["sh", "-s", "--", *args], stdin=SCRIPT.open(), capture_output=True, text=True,
                          env={"PATH": os.environ["PATH"], "HOME": str(home)})


@pytest.mark.parametrize("before, after", [
    (None, "dolt.port: 3307\n"),
    (BD_WROTE, BD_WROTE + "dolt.port: 3307\n"),
    (BD_WROTE.rstrip("\n"), BD_WROTE + "dolt.port: 3307\n"),
    ("dolt.port: 1\nactor: me\n", "dolt.port: 3307\nactor: me\n"),
    ("'dolt.port': 1\n", "dolt.port: 3307\n"),
])
def test_only_the_port_line_changes(tmp_path, before, after):
    config = tmp_path / ".config" / "bd" / "config.yaml"
    if before is not None:
        config.parent.mkdir(parents=True)
        config.write_text(before)
    assert "set dolt.port: 3307" in run(tmp_path, "3307").stdout
    assert config.read_text() == after
    assert config.stat().st_mode & 0o777 == 0o600
    again = run(tmp_path, "3307")
    assert (again.returncode, again.stdout) == (0, "")
    assert config.read_text() == after
    assert [f.name for f in config.parent.iterdir()] == ["config.yaml"]


@pytest.mark.parametrize("port", [[], ["33x7"], ["1; rm"]])
def test_a_bad_port_is_refused(tmp_path, port):
    assert run(tmp_path, *port).returncode == 2
    assert not (tmp_path / ".config").exists()
