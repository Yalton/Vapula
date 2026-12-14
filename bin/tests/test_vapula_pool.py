"""`vapula pool list` shows each host's runs and whether it runs the deployed runner (vap-mqap)."""
from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
from pathlib import Path

BIN = Path(__file__).resolve().parents[1] / "vapula_pool.py"


def load_cli():
    loader = importlib.machinery.SourceFileLoader("vapula_pool", str(BIN))
    spec = importlib.util.spec_from_loader("vapula_pool", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_pool_list_shows_running_runs_and_stale_runners(capsys):
    cli = load_cli()
    pool = {"queue": 0, "hosts": [
        {"name": "alpha", "enabled": True, "live": True, "active_runs": 2, "free_cores": 1, "cores": 4,
         "labels": ["go"], "runner": "current", "images": "current"},
        {"name": "beta", "enabled": True, "live": False, "active_runs": 0, "free_cores": 4, "cores": 4,
         "labels": [], "runner": "stale", "images": "stale", "update_error": "install.sh exited 1"},
        {"name": "gamma", "enabled": True, "live": True, "active_runs": 0, "free_cores": 4, "cores": 4,
         "labels": [], "runner": "current", "images": "stale"},
        {"name": "delta", "enabled": False, "live": True, "active_runs": 0, "free_cores": 4, "cores": 4,
         "labels": [], "disabled_reason": "updating"},
    ]}
    cli.pool_list(argparse.Namespace(json=False), lambda path: pool)
    lines = {line.split()[0]: line.split() for line in capsys.readouterr().out.splitlines()[1:] if line.strip()}
    assert lines["alpha"][1:5] == ["ready", "1/4", "2", "current"]
    assert lines["beta"][1:5] == ["offline", "4/4", "0", "stale"]
    assert " ".join(lines["beta"]).endswith("update failed: install.sh exited 1")
    assert lines["gamma"][1:6] == ["ready", "4/4", "0", "images", "stale"]
    assert lines["delta"][1:5] == ["disabled", "4/4", "0", "unknown"] and lines["delta"][-1] == "updating"
