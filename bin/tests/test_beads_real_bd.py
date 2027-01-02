"""The Python bead tools against a real bd and a real server that bd does not
trust on its own (vap-ojw7f).

bd 1.4 sends no password to a server address that only a folder's
metadata.json names, and it trusts every loopback address, so the scratch
server listens on another address of this host. Skips where bd 1.4 or later,
dolt or such an address is missing.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]


def load(name):
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), str(BIN / name))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def host_address():
    """An IPv4 address of this host that is not loopback. Connecting a UDP
    socket sends nothing; it only picks the source address."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))
        except OSError:
            pytest.skip("no address but loopback")
        host = probe.getsockname()[0]
    if host.startswith("127."):
        pytest.skip("no address but loopback")
    return host


def sh(*args, cwd, check=True):
    done = subprocess.run([str(a) for a in args], cwd=cwd, capture_output=True, text=True, timeout=600)
    if check:
        assert done.returncode == 0, f"{args}: {done.stdout}\n{done.stderr}"
    return done


@pytest.fixture
def server(tmp_path, monkeypatch):
    bd, dolt = shutil.which("bd"), shutil.which("dolt")
    if not bd or not dolt:
        pytest.skip("needs bd and dolt on PATH")
    version = subprocess.run([bd, "version"], capture_output=True, text=True).stdout
    if not re.search(r"version (1\.([4-9]|\d\d)|[2-9])\.", version):
        pytest.skip(f"needs bd 1.4 or later: {version.strip()}")
    host = host_address()
    for name in list(os.environ):
        if name.startswith(("BEADS_", "BD_", "DOLT_", "VAPULA_", "XDG_")):
            monkeypatch.delenv(name)
    home, data = tmp_path / "home", tmp_path / "data"
    home.mkdir()
    data.mkdir()
    with socket.socket() as probe:
        probe.bind((host, 0))
        port = probe.getsockname()[1]
    password = uuid.uuid4().hex
    for name, value in {"HOME": str(home), "DOLT_ROOT_PATH": str(home), "BD_DISABLE_METRICS": "1",
                        "DOLT_DISABLE_EVENT_FLUSH": "1", "BEADS_SERVER_PORT": str(port)}.items():
        monkeypatch.setenv(name, value)
    sh("git", "config", "--global", "user.name", "t", cwd=home)
    sh("git", "config", "--global", "user.email", "t@example.invalid", cwd=home)
    sh(dolt, "config", "--global", "--add", "user.name", "t", cwd=data)
    sh(dolt, "config", "--global", "--add", "user.email", "t@example.invalid", cwd=data)
    sh(dolt, "--data-dir", data, "sql", "-q",
       f"create user 'beads'@'%' identified by '{password}'; grant all on *.* to 'beads'@'%' with grant option",
       cwd=data)
    (home / ".config" / "beads").mkdir(parents=True)
    (home / ".config" / "beads" / "credentials").write_text(f"[{host}:{port}]\npassword = {password}\n")
    (home / ".config" / "vapula").mkdir()
    (home / ".config" / "vapula" / "client.env").write_text(f"BEADS_SERVER_HOST={host}\n")
    process = subprocess.Popen([dolt, "sql-server", "-H", host, "-P", str(port), "--data-dir", str(data)],
                               cwd=data, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 60
        while True:
            try:
                socket.create_connection((host, port), timeout=1).close()
                break
            except OSError:
                assert time.monotonic() < deadline, "the scratch server did not start"
                time.sleep(0.2)
        yield tmp_path
    finally:
        process.kill()
        process.wait()


def repository(path, name):
    path.mkdir()
    sh("git", "init", "-q", cwd=path)
    sh("git", "remote", "add", "origin", f"git@forge.invalid:acme/{name}.git", cwd=path)
    return path


def enrolled(root, name="tool"):
    clone = repository(root / name, name)
    sh(BIN / "beads-enroll", name, cwd=clone)
    return clone


def unconfirmed(clone, name="copy"):
    """The same workspace at a path bd has never been told about."""
    copy = clone.with_name(name)
    shutil.copytree(clone, copy)
    refused = sh("bd", "count", cwd=copy, check=False)
    assert "no private source has confirmed" in refused.stdout + refused.stderr, \
        "the scratch address is trusted without any configuration, so this test shows nothing"
    return copy


def test_enroll_attaches_a_database_and_leaves_plain_bd_working(server):
    first = enrolled(server)  # creates the database
    sh("bd", "create", "one", cwd=first)
    second = repository(server / "second", "tool")
    sh(BIN / "beads-enroll", "tool", cwd=second)  # attaches to it
    assert "one" in sh("bd", "list", cwd=second).stdout


def test_enroll_on_an_enrolled_clone_confirms_it(server):
    """What the refusal tells the owner to do."""
    copy = unconfirmed(enrolled(server))
    assert "already enrolled" in sh(BIN / "beads-enroll", "tool", cwd=copy).stdout
    sh("bd", "count", cwd=copy)


def test_enroll_repos_moves_an_embedded_clone(server):
    clone = repository(server / "gem", "gem")
    sh("bd", "init", "--prefix", "gem", "--stealth", "--skip-hooks", "--skip-agents", "--non-interactive", cwd=clone)
    sh("bd", "create", "one", cwd=clone)
    sh("bd", "remember", "kept", "--key", "k1", cwd=clone)
    (server / "list").write_text(f"{clone}\n")
    said = sh(sys.executable, BIN / "beads-enroll-repos", server / "list", cwd=server).stdout
    assert "enrolled:" in said and "server now 1 issues" in said, said
    assert json.loads((clone / ".beads" / "metadata.json").read_text())["dolt_mode"] == "server"
    assert "one" in sh("bd", "list", cwd=clone).stdout


def test_migrate_stale_beads_and_handoff_open_unconfirmed_folders(server, monkeypatch):
    clone = enrolled(server)
    sh("bd", "create", "fix bin/gone.py", cwd=clone)
    (clone / "bin").mkdir()

    local = repository(server / "local", "tool")
    sh("bd", "init", "--prefix", "tool", "--stealth", "--skip-hooks", "--skip-agents", "--non-interactive", cwd=local)
    sh("bd", "create", "only here", cwd=local)
    said = sh(sys.executable, BIN / "beads-migrate", "--compare", "tool", "--local", local, "--server-dir",
              unconfirmed(clone, "for-migrate"), "--dry-run", cwd=server).stdout
    assert "only here" in said, said

    said = sh(sys.executable, BIN / "stale-beads", "--repo", unconfirmed(clone, "for-stale"), cwd=server).stdout
    assert "bin/gone.py" in said, said

    handoff = load("fleet-handoff")
    monkeypatch.chdir(unconfirmed(clone, "for-handoff"))
    assert "fix bin/gone.py" in handoff.bd("list")


def test_init_enrolls_an_owner_clone_and_keeps_another_local(server, monkeypatch):
    monkeypatch.setenv("VAPULA_GITEA_HOST", "forge.invalid")
    monkeypatch.setenv("BEADS_OWNER", "acme")
    owned = repository(server / "owned", "owned")
    sh(BIN / "beads-init", "owned", cwd=owned)
    sh("bd", "create", "on the server", cwd=owned)
    assert json.loads((owned / ".beads" / "metadata.json").read_text())["dolt_mode"] == "server"

    monkeypatch.setenv("BEADS_OWNER", "someone-else")
    other = repository(server / "other", "other")
    sh(BIN / "beads-init", "other", "--stealth", "--skip-hooks", "--skip-agents", "--non-interactive", cwd=other)
    sh("bd", "create", "local", cwd=other)
    assert json.loads((other / ".beads" / "metadata.json").read_text())["dolt_mode"] == "embedded"
    assert "reachable" in sh(BIN / "beads-doctor", cwd=owned).stdout
