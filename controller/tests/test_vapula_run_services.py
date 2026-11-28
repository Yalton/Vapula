"""Unit tests for [env] and [services.<name>] parsing in bin/vapula (vap-apiq)."""

from __future__ import annotations

import importlib.machinery
import importlib.util
from pathlib import Path

import pytest


def _load_cli():
    cli_path = Path(__file__).resolve().parents[2] / "bin" / "vapula"
    loader = importlib.machinery.SourceFileLoader("vapula_cli_services", str(cli_path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def test_load_run_file_parses_env_and_services(tmp_path: Path):
    cli = _load_cli()
    run_file = tmp_path / ".vapula" / "run.toml"
    run_file.parent.mkdir(parents=True)
    run_file.write_text(
        """
image = "run-python:local"
requires = ["python"]

[env]
DATABASE_URL = "postgresql://test:test@postgres:5432/test"

[services.postgres]
image = "postgres:16-alpine"
ready = ["pg_isready", "-U", "test"]
ready_timeout = 25
memory = "512m"
cpus = 1

[services.postgres.env]
POSTGRES_USER = "test"
POSTGRES_PASSWORD = "test"
POSTGRES_DB = "test"
""".strip()
        + "\n"
    )
    parsed = cli.load_run_file(tmp_path)
    assert parsed["env"] == {"DATABASE_URL": "postgresql://test:test@postgres:5432/test"}
    assert parsed["services"] == {
        "postgres": {
            "image": "postgres:16-alpine",
            "env": {
                "POSTGRES_USER": "test",
                "POSTGRES_PASSWORD": "test",
                "POSTGRES_DB": "test",
            },
            "ready": ["pg_isready", "-U", "test"],
            "ready_timeout": 25,
            "memory": "512m",
            "cpus": 1,
        }
    }


def test_load_run_file_rejects_bad_service_config(tmp_path: Path):
    cli = _load_cli()
    run_file = tmp_path / ".vapula" / "run.toml"
    run_file.parent.mkdir(parents=True)
    run_file.write_text(
        """
image = "run-python:local"

[services.postgres]
ready = ["pg_isready"]
""".strip()
        + "\n"
    )
    with pytest.raises(cli.RunError) as info:
        cli.load_run_file(tmp_path)
    assert info.value.code == 78
    assert "image" in str(info.value)
