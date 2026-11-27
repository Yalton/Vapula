"""Tests for runner on-demand prune_now and heartbeat prune delivery (vap-oq6f.46)."""
from __future__ import annotations

import time
from types import SimpleNamespace

from vapula_runner import control, prune, warm


def test_pruner_prune_now_all_volumes_passes_zero_age():
    calls = []

    class FakeStore:
        def __init__(self, name):
            self.name = name

        def prune(self, max_age, *, stop=None):
            calls.append((self.name, max_age))
            return warm.Pruned(removed=[f"{self.name}-vol1"])

        def total_bytes(self):
            return 0

    svc = SimpleNamespace(
        slots=FakeStore("slot"),
        caches=FakeStore("cache"),
        config=SimpleNamespace(prune_interval=3600, prune_unused_seconds=14 * 86400, warm_budget_bytes=0, image_max_age_seconds=0),
        work_root=None,
    )
    pruner = prune.Pruner(svc)
    res_expired = pruner.prune_now(all_volumes=False)
    assert res_expired == {"slots_removed": 1, "caches_removed": 1, "images_removed": 0, "failures": 0}
    assert calls == [("slot", 14 * 86400), ("cache", 14 * 86400)]

    calls.clear()
    res_all = pruner.prune_now(all_volumes=True)
    assert res_all == {"slots_removed": 1, "caches_removed": 1, "images_removed": 0, "failures": 0}
    assert calls == [("slot", 0), ("cache", 0)]
