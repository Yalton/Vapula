"""Unit tests for declarative side-service containers and run env vars (vap-apiq)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest import mock

import pytest

from vapula_runner import execute as ex
from vapula_runner import server as srv


def _make_config(tmp_path: Path, **overrides) -> srv.Config:
    base = dict(
        host="127.0.0.1",
        port=0,
        work_root=str(tmp_path / "work"),
        ticket_secret="a" * 32,
        images=["run-python:local"],
        service_images=["postgres:16-alpine", "redis:7-alpine"],
        default_image="run-python:local",
    )
    base.update(overrides)
    return srv.Config(**base)


def test_check_request_accepts_env_and_services(tmp_path: Path):
    cfg = _make_config(tmp_path)
    req = srv.check_request(
        cfg,
        {
            "image": "run-python:local",
            "command": ["pytest"],
            "env": {"DATABASE_URL": "postgresql://test:test@postgres:5432/test"},
            "services": {
                "postgres": {
                    "image": "postgres:16-alpine",
                    "env": {"POSTGRES_PASSWORD": "test"},
                    "ready": ["pg_isready", "-U", "postgres"],
                    "ready_timeout": 20,
                    "memory": "512m",
                    "cpus": 1,
                }
            },
        },
    )
    assert req.env == (("DATABASE_URL", "postgresql://test:test@postgres:5432/test"),)
    assert len(req.services) == 1
    svc = req.services[0]
    assert svc.name == "postgres"
    assert svc.image == "postgres:16-alpine"
    assert svc.env == (("POSTGRES_PASSWORD", "test"),)
    assert svc.ready == ("pg_isready", "-U", "postgres")
    assert svc.ready_timeout == 20.0


def test_check_request_rejects_unlisted_service_image(tmp_path: Path):
    cfg = _make_config(tmp_path)
    with pytest.raises(srv.Refused) as info:
        srv.check_request(
            cfg,
            {
                "command": ["pytest"],
                "services": {"db": {"image": "evil/image:latest"}},
            },
        )
    assert info.value.status == 403
    assert "allowlist" in info.value.message


def test_check_request_rejects_invalid_service_name_and_env(tmp_path: Path):
    cfg = _make_config(tmp_path)
    with pytest.raises(srv.Refused) as info:
        srv.check_request(
            cfg,
            {
                "command": ["pytest"],
                "services": {"Bad_Name": {"image": "postgres:16-alpine"}},
            },
        )
    assert info.value.status == 400

    with pytest.raises(srv.Refused) as info:
        srv.check_request(
            cfg,
            {"command": ["pytest"], "env": {"1BAD": "x"}},
        )
    assert info.value.status == 400


def test_create_argv_passes_env_and_handles_none_network_with_services(tmp_path: Path):
    ws = ex.create_run_dir(tmp_path, "run-svc-1")
    spec = ex.RunSpec(
        run_id="run-svc-1",
        workspace=ws,
        image="run-python:local",
        command=["pytest"],
        network="none",
        env=(("DATABASE_URL", "postgresql://postgres:5432/db"),),
        services=(ex.ServiceSpec(name="postgres", image="postgres:16-alpine"),),
    )
    ex.validate(spec)
    argv = ex.create_argv(spec)
    assert "--network" in argv
    net_idx = argv.index("--network")
    assert argv[net_idx + 1] == "vrun-svc-run-svc-1"
    assert "DATABASE_URL=postgresql://postgres:5432/db" in argv


def test_run_starts_polls_connects_and_cleans_up_services(tmp_path: Path):
    ws = ex.create_run_dir(tmp_path, "run-svc-2")
    spec = ex.RunSpec(
        run_id="run-svc-2",
        workspace=ws,
        image="run-python:local",
        command=["pytest"],
        network="bridge",
        services=(
            ex.ServiceSpec(
                name="postgres",
                image="postgres:16-alpine",
                env=(("POSTGRES_PASSWORD", "test"),),
                ready=("pg_isready",),
                ready_timeout=5.0,
            ),
        ),
    )
    calls: list[list[str]] = []
    removed: list[str] = []
    probe_count = 0

    def fake_call(args, timeout):
        nonlocal probe_count
        calls.append(list(args))
        if args[:2] == ["exec", "vrun-run-svc-2_svc_postgres"]:
            probe_count += 1
            return subprocess.CompletedProcess(args, 0 if probe_count >= 2 else 1, "", "")
        if args[0] == "create":
            return subprocess.CompletedProcess(args, 0, "a" * 64 + "\n", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    run = ex.Run(spec)
    run._call = fake_call
    run._remove_container = lambda name: (removed.append(name), "")[1]
    run._stream = lambda name: iter([b"ok\n"])

    with run:
        chunks = list(run.output())

    assert chunks == [b"ok\n"]
    # Network created with --internal, service started, readiness polled twice,
    # run container created & connected to service network, then everything torn down.
    assert any(c[:4] == ["network", "create", "--driver", "bridge"] and "--internal" in c for c in calls)
    assert any(c[:3] == ["run", "-d", "--rm"] and "postgres:16-alpine" in c and "--network-alias" in c for c in calls)
    assert probe_count == 2
    assert any(c == ["network", "connect", "vrun-svc-run-svc-2", "vrun-run-svc-2"] for c in calls)
    assert "vrun-run-svc-2_svc_postgres" in removed
    assert "vrun-run-svc-2" in removed
    assert any(c == ["network", "rm", "vrun-svc-run-svc-2"] for c in calls)


def test_run_cleans_up_service_when_ready_times_out(tmp_path: Path):
    ws = ex.create_run_dir(tmp_path, "run-svc-3")
    spec = ex.RunSpec(
        run_id="run-svc-3",
        workspace=ws,
        image="run-python:local",
        command=["pytest"],
        services=(
            ex.ServiceSpec(
                name="postgres",
                image="postgres:16-alpine",
                ready=("pg_isready",),
                ready_timeout=0.05,
            ),
        ),
    )
    calls: list[list[str]] = []
    removed: list[str] = []

    def fake_call(args, timeout):
        calls.append(list(args))
        if args[0] == "exec":
            return subprocess.CompletedProcess(args, 1, "", "not ready")
        return subprocess.CompletedProcess(args, 0, "", "")

    run = ex.Run(spec)
    run._call = fake_call
    run._remove_container = lambda name: (removed.append(name), "")[1]

    with pytest.raises(ex.RunnerError, match="did not become ready"):
        with run:
            list(run.output())

    assert "vrun-run-svc-3_svc_postgres" in removed
    assert any(c == ["network", "rm", "vrun-svc-run-svc-3"] for c in calls)
