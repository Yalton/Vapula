"""The repository file's `gpus` key asks for the host's GPUs (vap-xm42)."""
from __future__ import annotations

import importlib.machinery
import importlib.util
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1] / "vapula"


def load_cli():
    loader = importlib.machinery.SourceFileLoader("vapula_cli", str(BIN))
    spec = importlib.util.spec_from_loader("vapula_cli", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def write_run_file(tmp_path, text):
    (tmp_path / ".vapula").mkdir()
    (tmp_path / ".vapula" / "run.toml").write_text(text)


def test_a_run_file_that_asks_for_gpus_says_so(tmp_path):
    cli = load_cli()
    write_run_file(tmp_path, 'requires = ["gpu"]\ngpus = true\n')
    assert cli.load_run_file(str(tmp_path))["gpus"] is True


def test_a_run_file_without_gpus_asks_for_none(tmp_path):
    cli = load_cli()
    write_run_file(tmp_path, 'requires = ["go"]\n')
    assert cli.load_run_file(str(tmp_path))["gpus"] is False


def test_a_gpus_value_that_is_not_true_or_false_is_refused(tmp_path):
    cli = load_cli()
    write_run_file(tmp_path, 'gpus = "all"\n')
    with pytest.raises(cli.RunError, match="gpus must be true or false"):
        cli.load_run_file(str(tmp_path))


def request_sent(cli, monkeypatch, tmp_path, run_file, *options):
    """The run request `vapula run` would send from a tree with *run_file*, stopped before it is sent."""
    import subprocess
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    write_run_file(tmp_path, run_file)
    monkeypatch.chdir(tmp_path)
    sent = []

    def capture(request):
        sent.append(request)
        raise cli.RunError(cli.EX_USAGE, "stopped by the test")

    monkeypatch.setattr(cli, "canonical_request", capture)
    assert cli.main(["run", *options, "--", "true"]) == cli.EX_USAGE
    return sent[0]


def test_run_asks_for_gpus_from_the_flag_or_the_run_file(tmp_path, monkeypatch):
    cli = load_cli()
    plain = 'requires = ["gpu"]\nimage = "run-cuda:latest"\nnetwork = "none"\nmemory = "4G"\n'
    request = request_sent(cli, monkeypatch, tmp_path, plain, "--gpus")
    assert request["gpus"] is True
    assert request["image"] == "run-cuda:latest" and request["network"] == "none" and request["memory"] == "4g"


def test_run_asks_for_no_gpu_unless_told(tmp_path, monkeypatch):
    cli = load_cli()
    request = request_sent(cli, monkeypatch, tmp_path, 'requires = ["go"]\n[cache]\ngo = "/home/worker/go"\n')
    assert "gpus" not in request and request["caches"] == {"go": "/home/worker/go"}


def test_run_file_gpus_true_asks_for_gpus(tmp_path, monkeypatch):
    cli = load_cli()
    assert request_sent(cli, monkeypatch, tmp_path, 'requires = ["gpu"]\ngpus = true\n')["gpus"] is True


def test_a_run_file_may_ask_to_keep_a_larger_build_directory(tmp_path):
    cli = load_cli()
    write_run_file(tmp_path, '[warm]\npaths = ["target"]\nmax_size = "14g"\n')
    found = cli.load_run_file(str(tmp_path))
    assert (found["warm"], found["warm_max_bytes"]) == (["target"], 14 << 30)
    (tmp_path / ".vapula" / "run.toml").write_text('[warm]\npaths = ["target"]\n')
    assert cli.load_run_file(str(tmp_path))["warm_max_bytes"] == 0


@pytest.mark.parametrize("size", ['"14 GB"', '"0g"', '""', "14", "true"])
def test_a_max_size_that_is_no_size_is_refused(tmp_path, size):
    cli = load_cli()
    write_run_file(tmp_path, f'[warm]\npaths = ["target"]\nmax_size = {size}\n')
    with pytest.raises(cli.RunError, match="max_size"):
        cli.load_run_file(str(tmp_path))


def test_the_dry_run_prefers_the_kept_directory_then_room_for_one_then_free_cores():
    cli = load_cli()

    def host(name, free, **more):
        return {"name": name, "enabled": True, "live": True, "labels": ["rust"], "cores": free, "free_cores": free,
                "running": 0, "warm_slots": True, "slot": False, "slot_room": False, **more}

    big, room, holder = host("big", 16), host("room", 8, slot_room=True), host("holder", 4, slot=True)
    assert cli.would_choose({"hosts": [big, room, holder]}, 4, ["rust"], None, True)["name"] == "holder"
    assert cli.would_choose({"hosts": [big, room]}, 4, ["rust"], None, True)["name"] == "room"
    assert cli.would_choose({"hosts": [big, room]}, 4, ["rust"], None, False)["name"] == "big"


def test_the_size_to_keep_goes_with_the_request(tmp_path, monkeypatch):
    cli = load_cli()
    warm = request_sent(cli, monkeypatch, tmp_path, '[warm]\npaths = ["target"]\nmax_size = "14g"\n',
                        "--requires", "rust")["warm"]
    assert (warm["paths"], warm["max_bytes"]) == (["target"], 14 << 30)
