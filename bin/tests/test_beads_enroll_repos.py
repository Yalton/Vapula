"""beads-enroll-repos moves listed clones onto the shared beads server and checks
that nothing was lost (vap-5y5p)."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import subprocess
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1] / "beads-enroll-repos"


def load():
    loader = importlib.machinery.SourceFileLoader("beads_enroll_repos", str(BIN))
    spec = importlib.util.spec_from_loader("beads_enroll_repos", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def clone(tmp_path, remote="ssh://git@forge.example/acme/Loadgate.git"):
    repo = tmp_path / "repo"
    repo.mkdir()
    git("init", "-q", cwd=repo)
    if remote:
        git("remote", "add", "origin", remote, cwd=repo)
    beads = repo / ".beads"
    (beads / "hooks").mkdir(parents=True)
    (beads / "hooks" / "pre-commit").write_text("#!/bin/sh\n")
    (beads / "metadata.json").write_text('{"dolt_mode": "embedded", "dolt_database": "lg"}')
    (repo / ".gitignore").write_text(".beads/\n")
    return repo


def test_the_inventory_takes_a_path_and_an_optional_database(tmp_path):
    er = load()
    listing = tmp_path / "repos.txt"
    listing.write_text("# clones\n\n~/a\n/srv/b  bee_db  # named\n")
    entries = er.read_inventory(listing)
    assert entries == [(Path("~/a").expanduser().resolve(), ""), (Path("/srv/b"), "bee_db")]
    listing.write_text("/srv/b bad-name\n")
    with pytest.raises(SystemExit):
        er.read_inventory(listing)


def test_the_database_is_the_one_vapula_finds_the_repository_by():
    er = load()
    assert er.choose_database("job_ops", "someone/job-ops", "") == "job_ops"
    assert er.choose_database("godotkits", "artifactory/GodotKits", "") == "godotkits"
    assert er.choose_database("lg", "agents/loadgate", "") == "loadgate"
    assert er.choose_database("sfa", "acme/Marketing-Stack", "") == "Marketing_Stack"
    assert er.choose_database("notes", "", "") == "notes"
    assert er.choose_database("lg", "agents/loadgate", "given") == "given"


def test_only_agent_sessions_count_as_busy(tmp_path, monkeypatch):
    er = load()
    assert er.SESSION_COMMANDS >= {"claude", "codex", "bd"}
    assert "python3" not in er.SESSION_COMMANDS


def test_a_read_is_retried_when_a_signal_ends_bd():
    er = load()
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise subprocess.CalledProcessError(-15, ["bd"])
        return "ok"

    assert er.read(flaky) == "ok" and len(calls) == 3

    def refused():
        raise subprocess.CalledProcessError(1, ["bd"])

    with pytest.raises(subprocess.CalledProcessError):
        er.read(refused)


def fake_tools(er, monkeypatch, repo, before, after):
    """Stand in for bd, beads-enroll and beads-migrate; returns the commands run."""
    ran = []
    state = {"enrolled": False}

    def run(cmd, cwd, timeout=600, env=None):
        cmd = [str(c) for c in cmd]
        if cmd[0] == er.BD and "issue_prefix" in cmd:
            return '{"value": "lg"}'
        if cmd[0] == er.ENROLL:
            assert timeout > er.migrate_tool._server_stub_module().init_timeout(0) >= 900
            ran.append("enroll " + " ".join(cmd[1:]))
            kept = repo / ".beads.embedded-1"
            (repo / ".beads").rename(kept)
            (repo / ".beads").mkdir()
            (repo / ".gitignore").write_text("")  # bd init strips its block
            state["enrolled"] = True
            return "kept the embedded database at .beads.embedded-1\nenrolled: lg\n"
        if cmd[0] == er.MIGRATE:
            ran.append("migrate " + " ".join(cmd[1:]))
            return "imported\n"
        return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout

    monkeypatch.setattr(er, "run", run)
    monkeypatch.setattr(er, "contents", lambda w: after if state["enrolled"] else before)
    monkeypatch.setattr(er, "server_has", lambda database, prefix: False)
    monkeypatch.setattr(er, "vapula_status", lambda repo: "200")
    monkeypatch.setattr(er, "live_processes", lambda clone: [])
    return ran


def test_a_clone_is_enrolled_its_beads_imported_and_checked(tmp_path, monkeypatch):
    er = load()
    repo = clone(tmp_path)
    git("config", "core.hooksPath", str(repo / ".beads" / "hooks"), cwd=repo)
    same = ({"lg-1", "lg-2"}, {"key"})
    ran = fake_tools(er, monkeypatch, repo, same, same)
    said = er.enroll(repo, "", dry_run=False)
    assert ran == ["enroll lg --database Loadgate",
                   f"migrate --compare lg --database Loadgate --local {repo}/.beads.embedded-1 --all"]
    assert "2 issues" in said and "Vapula 200" in said and "hooks copied back" in said
    assert (repo / ".beads" / "hooks" / "pre-commit").is_file()
    assert (repo / ".beads.embedded-1" / "metadata.json").is_file()
    assert (repo / ".gitignore").read_text() == ".beads/\n"
    exclude = (repo / ".git" / "info" / "exclude").read_text()
    assert ".beads.embedded-*/" in exclude.splitlines()


def test_a_bead_missing_on_the_server_fails_the_clone(tmp_path, monkeypatch):
    er = load()
    repo = clone(tmp_path)
    fake_tools(er, monkeypatch, repo, ({"lg-1", "lg-2"}, set()), ({"lg-1"}, set()))
    with pytest.raises(RuntimeError, match="lg-2"):
        er.enroll(repo, "", dry_run=False)
    assert (repo / ".beads.embedded-1").is_dir()


def test_a_dry_run_changes_nothing(tmp_path, monkeypatch):
    er = load()
    repo = clone(tmp_path)
    ran = fake_tools(er, monkeypatch, repo, ({"lg-1"}, set()), set())
    said = er.enroll(repo, "", dry_run=True)
    assert ran == [] and said.startswith("would enroll: prefix lg, database Loadgate, 1 issues")
    assert not list(repo.glob(".beads.embedded-*"))


def test_tracked_beads_files_and_busy_clones_are_skipped(tmp_path, monkeypatch):
    er = load()
    repo = clone(tmp_path)
    fake_tools(er, monkeypatch, repo, (set(), set()), (set(), set()))
    monkeypatch.setattr(er, "live_processes", lambda clone: ["claude[42]"])
    with pytest.raises(er.Skip, match="agent session"):
        er.enroll(repo, "", dry_run=False)
    (repo / ".gitignore").write_text("")
    git("add", ".beads/metadata.json", cwd=repo)
    with pytest.raises(er.Skip, match="git tracks 1 file"):
        er.enroll(repo, "", dry_run=False)


def test_a_clone_already_on_the_server_is_only_checked(tmp_path, monkeypatch):
    er = load()
    repo = clone(tmp_path)
    (repo / ".beads" / "metadata.json").write_text('{"dolt_mode": "server", "dolt_database": "lg"}')
    ran = fake_tools(er, monkeypatch, repo, (set(), set()), (set(), set()))
    assert er.enroll(repo, "", dry_run=False) == "already on the server (database lg); Vapula 200"
    assert ran == []


def test_an_empty_server_database_is_enrolled_into_and_a_full_one_refused(tmp_path, monkeypatch):
    """A cut-off enroll leaves an empty server database behind (vap-fnvb):
    the next run enrolls into it; a database with beads in it is refused."""
    er = load()
    repo = clone(tmp_path)
    same = ({"lg-1"}, set())
    fake_tools(er, monkeypatch, repo, same, same)
    monkeypatch.setattr(er, "server_has", lambda database, prefix: "empty")
    said = er.enroll(repo, "", dry_run=True)
    assert "existing empty database" in said
    monkeypatch.setattr(er, "server_has", lambda database, prefix: True)
    with pytest.raises(er.Skip, match="already has a database"):
        er.enroll(repo, "", dry_run=True)
