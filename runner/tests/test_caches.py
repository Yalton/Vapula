"""Cache volume tracking, measurement, and pruning tests."""

from __future__ import annotations

import subprocess
import time
import uuid
from pathlib import Path
from typing import Dict, List

import pytest

from test_execute import IMAGE, needs_run_image
from test_warm import FakeDocker, make_port  # noqa: F401
from vapula_runner import caches as caching
from vapula_runner import execute as ex
from vapula_runner import prune as pruner
from vapula_runner import server as srv
from vapula_runner import warm


class Clock:
    def __init__(self, wall: float = 1_700_000_000.0, mono: float = 100.0):
        self.wall = wall
        self.mono = mono

    def time(self) -> float:
        return self.wall

    def monotonic(self) -> float:
        return self.mono

    def advance(self, seconds: float) -> None:
        self.wall += seconds
        self.mono += seconds


class FakeCacheDocker:
    def __init__(self):
        self.volumes: Dict[str, dict] = {}
        self.sizes: Dict[str, int] = {}
        self.calls: List[List[str]] = []
        self.list_fails = False
        self.rm_fails: set = set()

    def add(self, name: str, labels: dict, size: int = 1000) -> None:
        self.volumes[name] = dict(labels)
        self.sizes[name] = size

    def __call__(self, args, timeout: float) -> subprocess.CompletedProcess:
        cmd = list(args)
        self.calls.append(cmd)
        if cmd[:2] == ["volume", "ls"]:
            if self.list_fails:
                return subprocess.CompletedProcess(cmd, 1, "", "docker down")
            wanted = {}
            i = 2
            while i < len(cmd):
                if cmd[i] == "--filter" and i + 1 < len(cmd):
                    key, _, val = cmd[i + 1].partition("=")
                    if key == "label":
                        lk, _, lv = val.partition("=")
                        wanted[lk] = lv
                    i += 2
                else:
                    i += 1
            matched = [
                name for name, lbls in sorted(self.volumes.items())
                if all(lbls.get(k) == v for k, v in wanted.items())
            ]
            return subprocess.CompletedProcess(cmd, 0, "\n".join(matched) + ("\n" if matched else ""), "")
        if cmd[:2] == ["volume", "inspect"]:
            vol = cmd[-1]
            if vol not in self.volumes:
                return subprocess.CompletedProcess(cmd, 1, "", f"Error: No such volume: {vol}")
            import json
            return subprocess.CompletedProcess(cmd, 0, json.dumps(self.volumes[vol]), "")
        if cmd[:2] == ["volume", "rm"]:
            vol = cmd[-1]
            if vol in self.rm_fails:
                return subprocess.CompletedProcess(cmd, 1, "", "volume is in use")
            if vol not in self.volumes:
                return subprocess.CompletedProcess(cmd, 1, "", f"Error: No such volume: {vol}")
            del self.volumes[vol]
            return subprocess.CompletedProcess(cmd, 0, vol, "")
        if cmd[0] == "run":
            # du -sxk helper: find --mount ...src=<vol>,... and return KiB
            for arg in cmd:
                if "src=" in arg:
                    src = arg.split("src=", 1)[1].split(",", 1)[0]
                    return subprocess.CompletedProcess(cmd, 0, f"{self.sizes.get(src, 0) // 1024}\n", "")
            return subprocess.CompletedProcess(cmd, 0, "0\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")


def _make_caches(tmp_path: Path, docker: FakeCacheDocker, clock: Clock, **kw) -> caching.Caches:
    c = caching.Caches(
        tmp_path,
        allowed_images=kw.pop("allowed_images", (IMAGE,)),
        clock=clock.time,
        monotonic=clock.monotonic,
        call=docker,
        remove_container=lambda name: "",
        **kw,
    )
    c.unrecorded_age = 60.0
    return c


def test_hold_release_measures_on_prune_and_tracks_total_bytes(tmp_path):
    clock = Clock()
    docker = FakeCacheDocker()
    docker.add("vrun-cache-pip", {ex.LABEL: "1", ex.KIND_LABEL: "cache"}, size=4096)
    c = _make_caches(tmp_path, docker, clock)

    # Concurrent hold refcounting: two runs hold the same cache.
    c.hold(["vrun-cache-pip"])
    c.hold(["vrun-cache-pip"])
    c.release(["vrun-cache-pip"], IMAGE)
    # Still held by second run -> prune must not measure or remove it.
    clock.advance(warm.CLOCK_SETTLE + 100)
    c.prune(max_age=10)
    assert c.total_bytes() == 0
    assert "vrun-cache-pip" in docker.volumes

    c.release(["vrun-cache-pip"], IMAGE)
    c.prune(max_age=3600)
    assert c.total_bytes() == 4096
    # Reload from disk in a fresh Caches instance preserves bytes.
    c2 = _make_caches(tmp_path, docker, clock)
    assert c2.total_bytes() == 4096


def test_prune_skips_measurement_if_image_not_on_allowlist(tmp_path):
    clock = Clock()
    docker = FakeCacheDocker()
    docker.add("vrun-cache-pip", {ex.LABEL: "1", ex.KIND_LABEL: "cache"}, size=9999)
    c = _make_caches(tmp_path, docker, clock, allowed_images=("other:latest",))
    c.hold(["vrun-cache-pip"])
    c.release(["vrun-cache-pip"], IMAGE)
    clock.advance(warm.CLOCK_SETTLE + 1)
    c.prune(max_age=3600)
    assert c.total_bytes() == 0
    assert not any(call[0] == "run" for call in docker.calls)


def test_prune_removes_expired_and_unrecorded_caches_and_ignores_docker_failure(tmp_path):
    clock = Clock()
    docker = FakeCacheDocker()
    docker.add("vrun-cache-old", {ex.LABEL: "1", ex.KIND_LABEL: "cache"}, size=100)
    docker.add("vrun-cache-fresh", {ex.LABEL: "1", ex.KIND_LABEL: "cache"}, size=100)
    docker.add("vrun-cache-orphan", {ex.LABEL: "1", ex.KIND_LABEL: "cache"}, size=100)
    docker.add("unrelated-vol", {"other": "1"}, size=100)
    c = _make_caches(tmp_path, docker, clock)
    c.unrecorded_age = warm.CLOCK_SETTLE + 50.0

    c.hold(["vrun-cache-old"])
    c.release(["vrun-cache-old"], IMAGE)
    clock.advance(500)
    c.hold(["vrun-cache-fresh"])
    c.release(["vrun-cache-fresh"], IMAGE)

    max_age = warm.CLOCK_SETTLE + 100.0
    # First pass starts the steady-clock window.
    c.prune(max_age=max_age)

    # When Docker fails to list, nothing is removed.
    docker.list_fails = True
    done = c.prune(max_age=max_age)
    assert not done.listed and len(docker.volumes) == 4
    docker.list_fails = False

    # Pass after clock settles: old is > max_age unused -> removed; orphan seen < unrecorded_age -> kept.
    clock.advance(warm.CLOCK_SETTLE + 10)
    done = c.prune(max_age=max_age)
    assert done.removed == ["vrun-cache-old"]
    assert "vrun-cache-orphan" in docker.volumes
    assert "vrun-cache-fresh" in docker.volumes

    # After unrecorded_age passes, orphan is removed; unrelated-vol is untouched.
    clock.advance(50)
    done = c.prune(max_age=max_age + 500)
    assert done.removed == ["vrun-cache-orphan"]
    assert "unrelated-vol" in docker.volumes


def test_unified_budget_evicts_oldest_across_slots_and_caches(tmp_path, monkeypatch):
    clock = Clock()
    docker = FakeCacheDocker()
    monkeypatch.setattr(srv, "Service", srv.Service)
    config = srv.Config(
        host="127.0.0.1",
        port=0,
        ticket_secret="x" * 32,
        work_root=str(tmp_path),
        images=(IMAGE,),
        warm_budget_bytes=1500,
        prune_interval=3600,
        prune_unused_seconds=14 * 86400,
    )
    service = srv.Service(config)
    service.caches = _make_caches(tmp_path, docker, clock, budget_bytes=1500)

    # Seed one cache (2048 bytes, t=100) and one newer cache (1024 bytes, t=200).
    docker.add("vrun-cache-older", {ex.LABEL: "1", ex.KIND_LABEL: "cache"}, size=2048)
    docker.add("vrun-cache-newer", {ex.LABEL: "1", ex.KIND_LABEL: "cache"}, size=1024)
    service.caches.hold(["vrun-cache-older"])
    service.caches.release(["vrun-cache-older"], IMAGE)
    clock.advance(100)
    service.caches.hold(["vrun-cache-newer"])
    service.caches.release(["vrun-cache-newer"], IMAGE)

    p = pruner.Pruner(service, clock=clock.monotonic)
    clock.advance(warm.CLOCK_SETTLE + 1)
    p.prune()
    # Older cache evicted so total <= 1500.
    assert "vrun-cache-older" not in docker.volumes
    assert "vrun-cache-newer" in docker.volumes
    assert service.caches.total_bytes() == 1024


@needs_run_image
def test_real_cache_is_measured_and_pruned_with_unique_prefix(tmp_path):
    prefix = f"vrun-cache-test-{uuid.uuid4().hex[:8]}-"
    vol = prefix + "pip"
    # List existing volumes first to ensure clean isolation.
    existing = ex._docker_call(ex.DOCKER, ["volume", "ls", "--format", "{{.Name}}"], 15)
    assert existing.returncode == 0 and vol not in existing.stdout.splitlines()

    clock = Clock()
    caches = caching.Caches(
        tmp_path,
        allowed_images=(IMAGE,),
        prefix=prefix,
        clock=clock.time,
        monotonic=clock.monotonic,
    )
    caches.unrecorded_age = 3600.0
    try:
        made = ex._docker_call(ex.DOCKER, ["volume", "create", *ex.labels(None, "cache"), vol], 15)
        assert made.returncode == 0, made.stderr
        # Write some bytes into the cache volume.
        wrote = ex._docker_call(
            ex.DOCKER,
            ["run", "--rm", "--user", "0", "--mount", f"type=volume,src={vol},dst=/cache", IMAGE,
             "sh", "-c", "dd if=/dev/zero of=/cache/data bs=1024 count=64 2>/dev/null"],
            30,
        )
        assert wrote.returncode == 0, wrote.stderr
        caches.hold([vol])
        caches.release([vol], IMAGE)
        clock.advance(warm.CLOCK_SETTLE + 1)
        done = caches.prune(max_age=3600)
        assert done.listed and not done.removed
        assert caches.total_bytes() >= 64 * 1024

        # Advance past max_age -> volume is pruned.
        clock.advance(4000)
        done = caches.prune(max_age=3600)
        assert done.removed == [vol]
        assert caches.total_bytes() == 0
    finally:
        ex._docker_call(ex.DOCKER, ["volume", "rm", "-f", vol], 15)
