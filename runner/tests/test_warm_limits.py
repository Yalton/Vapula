"""How large one kept build directory may get: the host's limit, and more for a repository the
host's configuration names (vap-d0k7). The first tests use the stand-in for Docker of
test_warm.py, the last ones a whole data port."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from test_control import TOKEN, URL, Clock, Runs, Script
from test_server import Port, config
from test_warm import WARM, Bench, docker, final_frame  # noqa: F401
from vapula_runner import control, warm
from vapula_runner import server as srv
from vapula_runner.warm_limits import SlotLimits

GIB = 1 << 30
MOST = 14 * GIB
DEMO = "games/demo"


def limited(tmp_path, free=1 << 50, min_free=40 * GIB, budget=40 * GIB) -> Bench:
    bench = Bench(tmp_path, budget_bytes=budget)
    bench.free = free
    bench.limits["limits"] = SlotLimits(5 * GIB, {"Games/Demo": MOST}, min_free, lambda: bench.free)
    bench.restart()
    return bench


def run(bench, asked=0, repo=DEMO, tree="t1", holds=None) -> dict:
    """One whole run whose build leaves *holds* bytes."""
    if holds is not None:
        bench.docker.kilobytes[bench.volume(tree, repo=repo)] = holds // 1024
    lease, info = take(bench, asked, repo, tree)
    return info if lease is None else bench.slots.release(lease, True)


def take(bench, asked=0, repo=DEMO, tree="t1"):
    bench.runs += 1
    return bench.slots.acquire(f"r{bench.runs}", "alice", "run-a", bench.workspace,
                               warm.WarmRequest(("target",), repo, tree, False, asked))


def test_a_named_repository_keeps_exactly_its_most_and_not_one_block_over(tmp_path):
    bench = limited(tmp_path)
    assert run(bench, MOST, holds=MOST) == {"state": "new", "kept": True, "bytes": MOST, "reason": ""}
    assert run(bench, MOST)["state"] == "warm"
    over = run(bench, MOST, holds=MOST + 1024)      # du counts in KiB
    assert over["kept"] is False and f"limit of {MOST}" in over["reason"] and bench.docker.volumes == {}


def test_asking_for_more_than_the_host_allows_raises_nothing(tmp_path):
    bench = limited(tmp_path)
    info = run(bench, MOST + 1)
    assert info["state"] == "cold" and str(MOST) in info["reason"] and bench.docker.volumes == {}
    # Named or not, a repository that does not ask is held to the host's usual limit.
    for repo in (DEMO, "games/other"):
        assert run(bench, repo=repo, holds=5 * GIB)["kept"] is True
        assert run(bench, repo=repo, holds=5 * GIB + 1024)["kept"] is False


def test_a_repository_the_host_does_not_name_gets_no_larger_slot_whatever_it_asks(tmp_path):
    bench = limited(tmp_path)
    # games-demo has the same slug as games/demo, and is another repository.
    for repo in ("games/other", "games-demo", "demo"):
        info = run(bench, MOST, repo=repo)
        assert info["state"] == "cold" and f"lets it keep {5 * GIB} at most" in info["reason"], repo
        assert run(bench, 5 * GIB, repo=repo, holds=5 * GIB)["kept"] is True


def test_the_larger_slot_is_refused_when_the_disk_would_fall_below_its_reserve(tmp_path):
    bench = limited(tmp_path, free=54 * GIB - 1)
    info = run(bench, MOST)
    assert info["state"] == "cold" and "to leave its reserve" in info["reason"] and bench.docker.volumes == {}
    assert run(bench, tree="usual")["kept"] is True         # a slot of the usual size is not held to it
    bench.free = 54 * GIB
    assert run(bench, MOST, holds=11 * GIB)["kept"] is True
    # What the slot already holds is not needed again: 3 GiB more is all it can grow by.
    bench.free = 43 * GIB
    assert run(bench, MOST)["state"] == "warm"
    bench.free -= 1
    assert run(bench, MOST)["state"] == "cold" and bench.volume(repo=DEMO) in bench.docker.volumes
    bench.free = None
    assert "could not be read" in run(bench, MOST)["reason"]


def test_runs_at_the_same_time_do_not_promise_the_same_free_space_twice(tmp_path):
    bench = limited(tmp_path, free=60 * GIB)
    first, _ = take(bench, MOST)
    second, info = take(bench, MOST, tree="t2")
    assert second is None and "to leave its reserve" in info["reason"]
    bench.slots.release(first, True)
    assert take(bench, MOST, tree="t2")[0] is not None


def test_larger_slots_stay_within_the_hosts_budget_the_least_recently_used_going_first(tmp_path):
    bench = limited(tmp_path)
    for tree in ("t1", "t2", "t3"):
        bench.later(10)
        assert run(bench, MOST, tree=tree, holds=MOST)["kept"] is True
    assert set(bench.docker.volumes) == {bench.volume(tree, repo=DEMO) for tree in ("t2", "t3")}


def test_a_slot_larger_than_this_run_may_keep_is_replaced_before_the_run(tmp_path):
    bench = limited(tmp_path)
    run(bench, MOST, holds=11 * GIB)
    lease, info = take(bench)
    assert info["state"] == "new" and "holds more than" in info["reason"] and lease.max_bytes == 5 * GIB


@pytest.mark.parametrize("most", [0, -1, 1.5, True, "14g", None, 1 << 63])
def test_a_size_that_is_no_whole_number_of_bytes_is_refused(most):
    with pytest.raises(ValueError, match="max_bytes"):
        warm.check({"paths": ["target"], "repo": DEMO, "tree": "t1", "max_bytes": most})


def test_the_limits_are_configuration(tmp_path):
    found = config(tmp_path)
    assert (found.warm_repository_max_bytes, found.warm_large_min_free_bytes) == ({}, 40 * GIB)
    assert config(tmp_path, warm_repository_max_bytes={DEMO: 40 * GIB})     # all of the host's budget
    for bad in ({DEMO: 40 * GIB + 1}, {DEMO: 0}, {DEMO: True}, {DEMO: "14g"}, {"": 1}, {"a\nb": 1},
                {"a/b": 1, "A/B": 1}, [DEMO], {str(n): 1 for n in range(65)}):
        with pytest.raises(srv.ConfigError, match="warm_repository_max_bytes"):
            config(tmp_path, warm_repository_max_bytes=bad)
    with pytest.raises(srv.ConfigError):
        config(tmp_path, warm_large_min_free_bytes=-1)


def test_the_controller_is_told_which_repositories_may_keep_more(tmp_path):
    settings = config(tmp_path, controller_url=URL, runner_token=TOKEN, warm_repository_max_bytes={DEMO: MOST})
    script = Script()
    control.Control(settings, Runs(), "http://127.0.0.1:8787", controller=script, clock=Clock(),
                    pressure=lambda: 0, cores=lambda: None).step()
    assert script.of("/hosts/register")[0]["warm_repository_max_bytes"] == {DEMO: MOST}


def test_through_the_data_port_the_host_decides_not_the_request(tmp_path, docker, monkeypatch):  # noqa: F811
    port = Port(tmp_path, docker.argv, warm_repository_max_bytes={WARM["repo"]: MOST})
    free = [1 << 50]
    monkeypatch.setattr(srv.disk.shutil, "disk_usage", lambda path: SimpleNamespace(free=free[0]))

    def ask(run_id, **more):
        return final_frame(port.run(run_id, {"warm": {**WARM, **more}})[1])["warm"]
    try:
        monkeypatch.setenv("FAKE_DOCKER_DU", str(MOST // 1024))
        assert ask("r1", max_bytes=MOST) == {"state": "new", "kept": True, "bytes": MOST, "reason": ""}
        assert ask("r2", max_bytes=MOST)["state"] == "warm"
        assert ask("r3", max_bytes=MOST + 1)["state"] == "cold"
        assert ask("r4", max_bytes=MOST, repo="fleet/other")["state"] == "cold"
        free[0] = 40 * GIB - 1
        assert "reserve" in ask("r5", max_bytes=MOST)["reason"]
        free[0] = 1 << 50
        monkeypatch.setenv("FAKE_DOCKER_DU", str(MOST // 1024 + 1))
        assert ask("r6", max_bytes=MOST)["kept"] is False
    finally:
        port.stop()


@pytest.mark.parametrize("over", [0, 1])
def test_a_run_is_stopped_only_once_its_slot_passes_the_larger_limit(tmp_path, docker, monkeypatch, over):  # noqa: F811
    monkeypatch.setenv("FAKE_DOCKER_DU", str(MOST // 1024 + over))
    monkeypatch.setattr(srv.disk.shutil, "disk_usage", lambda path: SimpleNamespace(free=1 << 50))
    if over:
        monkeypatch.setenv("FAKE_DOCKER_MODE", "hangs")
    port = Port(tmp_path, docker.argv, warm_repository_max_bytes={WARM["repo"]: MOST})
    port.service.slots.watch_interval = 0.02
    try:
        final = final_frame(port.run("r1", {"warm": {**WARM, "max_bytes": MOST}})[1])
        if over:
            assert final["outcome"] == "cancelled" and f"passed the {MOST}-byte limit" in final["error"]
        else:
            assert final["outcome"] == "exited" and final["warm"]["kept"] is True
    finally:
        port.stop()
