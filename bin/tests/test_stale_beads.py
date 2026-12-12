"""stale-beads lists beads whose paths are all gone or whose project is stopped (vap-yk2y.11)."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import subprocess
from pathlib import Path

BIN = Path(__file__).resolve().parents[1] / "stale-beads"


def load():
    loader = importlib.machinery.SourceFileLoader("stale_beads", str(BIN))
    spec = importlib.util.spec_from_loader("stale_beads", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def bead(bead_id, text, status="open"):
    return {"id": bead_id, "title": bead_id, "description": text, "status": status}


def test_only_beads_whose_named_paths_are_all_gone_are_listed(tmp_path):
    sb = load()
    (tmp_path / "go" / "internal").mkdir(parents=True)
    (tmp_path / "go" / "internal" / "a.go").write_text("")
    (tmp_path / ".vapula").mkdir()
    (tmp_path / ".vapula" / "run.go.toml").write_text("")
    (tmp_path / "controller").mkdir()
    beads = [
        bead("gone", "Fix controller/vapula/server.py and controller/vapula/mcp.py."),
        bead("mixed", "Port controller/vapula/old.py into go/internal/a.go."),
        bead("glob", "Add avoid_hosts in .vapula/run*.toml."),
        bead("brace", "Edit .vapula/run{,.go}.toml."),
        bead("history", "Port it: git show 5deb4b28^:controller/vapula/handoff.py has the code."),
        bead("prose", "See https://example.com/a/b and the owner/repo label and docs/x.md."),
        bead("working", "Fix controller/vapula/server.py.", status="in_progress"),
    ]
    got = {b["id"]: b["reason"] for b in sb.stale(beads, tmp_path)}
    assert set(got) == {"gone"}, got
    assert "controller/vapula/server.py, controller/vapula/mcp.py" in got["gone"]


def test_a_stopped_project_lists_every_open_bead(tmp_path):
    sb = load()
    got = sb.stale([bead("a", "x"), bead("b", "y", status="blocked"), bead("c", "z", status="in_progress")], tmp_path, "abandoned")
    assert [(b["id"], b["reason"]) for b in got] == [("a", "its project is abandoned"), ("b", "its project is abandoned")]


def test_close_refuses_an_id_the_listing_does_not_name(tmp_path):
    """Through the real command, with a stand-in bd: listing changes nothing,
    --close closes a listed bead with its reason, and an unlisted id closes nothing."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "go").mkdir()
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    log = tmp_path / "bd.log"
    beads = [bead("old-1", "Remove go/gone.go."), bead("live-1", "Keep go/.")]
    (bin_dir / "bd").write_text(
        "#!/bin/sh\n"
        f"echo \"$*\" >> {log}\n"
        f"[ \"$1\" = list ] && cat <<'J'\n{json.dumps(beads)}\nJ\n"
        "exit 0\n")
    (bin_dir / "bd").chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    run = lambda *a: subprocess.run([str(BIN), "--repo", str(tmp_path), *a], env=env, capture_output=True, text=True)

    listed = run()
    assert listed.returncode == 0 and listed.stdout.startswith("old-1\tevery path it names is gone: go/gone.go")
    refused = run("--close", "old-1", "live-1")
    assert refused.returncode == 1 and "live-1" in refused.stderr
    assert "close" not in log.read_text()
    closed = run("--close", "old-1")
    assert closed.returncode == 0
    assert "close old-1 --reason stale-beads: every path it names is gone: go/gone.go" in log.read_text()
