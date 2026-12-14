"""The control loop (control.py): register, heartbeat, stops, result reports, and what it must never do.

Time is a clock the tests move, and they call `step()` themselves: nothing
here sleeps to let an interval pass. The controller is a scripted object, or,
for the HTTP side, a small server on 127.0.0.1. Runs go through a real data
port with the stand-in `docker` of test_execute.py.
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from test_execute import FAKE_DOCKER
from test_server import SECRET, SMALL, attach, config, docker, make_port, member, port, snapshot, write_config  # noqa: F401
from vapula_runner import __version__, bundle, control
from vapula_runner import server as srv

TOKEN = "vaprun_" + "t0ken-never-shown-" * 2
URL = "http://127.0.0.1:1"


class Clock:
    def __init__(self):
        self.at = 1000.0

    def __call__(self) -> float:
        return self.at


class Script:
    """A controller that answers from a script: `answers[path]` is (status, body), an exception to
    raise, or a callable given the payload. Every call is kept."""

    def __init__(self):
        self.calls = []
        self.answers = {"/hosts/register": (200, {"name": "testbox", "enabled": True, "heartbeat_seconds": 5}),
                        "/hosts/heartbeat": (200, {"stop": []})}
        self.default_result = (200, {"recorded": True, "state": "finished"})
        self.timeout = 5.0
        self.down = False

    def post(self, path, payload, timeout=None):
        self.calls.append((path, payload, timeout))
        if self.down:
            raise control.ControllerError("the controller cannot be reached (ConnectionRefusedError)")
        answer = self.answers.get(path, self.default_result)
        if callable(answer):
            answer = answer(payload)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def of(self, path):
        return [payload for called, payload, _ in self.calls if called == path]

    def paths(self):
        return [path for path, _, _ in self.calls]


class Kept:
    """The Service's warm slots, as far as a heartbeat asks."""

    def __init__(self):
        self.bytes = 0
        self.listed = []

    def total_bytes(self):
        return self.bytes

    def reported(self):
        return list(self.listed)


class Runs:
    """A Service stand-in: which runs are live, and which were cancelled."""

    def __init__(self):
        self.live = []
        self.cancelled = []
        self.listener = None
        self.slots = Kept()
        self.busy = ""              # why the host is busy elsewhere, as Service.busy_elsewhere says it
        self.images = SimpleNamespace(missing=lambda: list(self.missing))
        self.missing = []           # run images Docker lacks here, as ImageUsage.missing says it

    def busy_elsewhere(self):
        return self.busy

    def live_run_ids(self):
        return list(self.live)

    def cancel_run(self, run_id):
        if run_id not in self.live:
            return False
        self.cancelled.append(run_id)
        return True


def record(run_id="r1", *, outcome="exited", exit_status=0, error="", executed=True, cancelled=False, timeout=60):
    request = srv.Request(command=["true"], image="run-python:local", workdir="", cpus=1, memory="1g",
                          timeout=timeout, network="none", caches=[], outputs=[], detach=False)
    found = srv.Record(run_id, "alice", request)
    found.accepted_at = 10.0
    if executed:
        found.executed_at, found.outcome, found.exit_status = 12.5, outcome, exit_status
    found.error, found.finished_at = error, 20.0
    if cancelled:
        found.cancelled.set()
    return found


def make(tmp_path, **options):
    """(control, controller script, runs, clock) with a controller configured."""
    settings = config(tmp_path, controller_url=URL, runner_token=TOKEN, labels=["python", "linux"], max_cpus=6)
    script, runs, clock = Script(), Runs(), Clock()
    # Never this machine's own /proc/stat: a test says what the cores are doing, or nothing is said.
    options.setdefault("cores", lambda: None)
    made = control.Control(settings, runs, "http://127.0.0.1:8787", controller=script, clock=clock,
                           pressure=lambda: 2.5, **options)
    return made, script, runs, clock


# --- configuration -----------------------------------------------------------

def test_the_controller_keys_are_read_and_the_token_is_not_shown(tmp_path):
    found = srv.load_config(write_config(tmp_path, controller_url="http://192.168.1.10:8800/", runner_token=TOKEN,
                                         labels=["python"], controller_timeout=3))
    assert (found.controller_url, found.runner_token, list(found.labels), found.controller_timeout) == \
        ("http://192.168.1.10:8800/", TOKEN, ["python"], 3)
    assert TOKEN not in repr(found) and SECRET not in repr(found)
    assert srv.controller_address(found.controller_url) == (False, "192.168.1.10", 8800, "")
    assert srv.controller_address("https://vapula.example/base/") == (True, "vapula.example", 443, "/base")
    # Without them the runner stands alone, as before.
    alone = srv.load_config(write_config(tmp_path))
    assert (alone.controller_url, alone.runner_token, list(alone.labels)) == ("", "", [])


@pytest.mark.parametrize("changes, reason", [
    (dict(controller_url=URL), "go together"),
    (dict(runner_token=TOKEN), "go together"),
    (dict(controller_url="http://user:pw@box:8800", runner_token=TOKEN), "no credentials"),
    (dict(controller_url="http://tok@box:8800", runner_token=TOKEN), "no credentials"),
    (dict(controller_url="ftp://box", runner_token=TOKEN), "http or https"),
    (dict(controller_url="box:8800", runner_token=TOKEN), "http or https"),
    (dict(controller_url="http://:8800", runner_token=TOKEN), "no host"),
    (dict(controller_url="http://box:8800/?token=x", runner_token=TOKEN), "no query"),
    (dict(controller_url="http://box:8800/#x", runner_token=TOKEN), "no query"),
    (dict(controller_url="http://box:99999", runner_token=TOKEN), "not a valid address"),
    (dict(controller_url="http://bo x:8800", runner_token=TOKEN), "printable"),
    (dict(controller_url=URL, runner_token="vap_an-api-clients-token-0123456789"), "runner token (vaprun_"),
    (dict(controller_url=URL, runner_token="vaprun_with a space-0123456789"), "runner token (vaprun_"),
    (dict(controller_url=URL, runner_token=7), "must be strings"),
    (dict(labels=["Python"]), "labels must be a list"),
    (dict(labels="python"), "labels must be a list"),
    (dict(labels=["a"] * 33), "labels must be a list"),
    (dict(controller_url=URL, runner_token=TOKEN, controller_timeout=0), "controller_timeout"),
])
def test_unusable_controller_settings_are_refused_without_quoting_a_secret(tmp_path, changes, reason):
    with pytest.raises(srv.ConfigError) as caught:
        srv.load_config(write_config(tmp_path, **changes))
    message = str(caught.value)
    assert reason in message and SECRET not in message
    for value in changes.values():
        if isinstance(value, str) and value.startswith(("vaprun_", "vap_")):
            assert value not in message


def test_a_configuration_file_with_the_token_must_be_owner_only(tmp_path):
    for mode in (0o640, 0o604, 0o644):
        with pytest.raises(srv.ConfigError, match="owner only") as caught:
            srv.load_config(write_config(tmp_path, mode=mode, controller_url=URL, runner_token=TOKEN))
        assert TOKEN not in str(caught.value)


# --- what the controller is told ---------------------------------------------

def test_cpu_pressure_is_the_ten_second_average_or_nothing(tmp_path):
    path = tmp_path / "cpu"
    path.write_text("some avg10=3.25 avg60=1.00 avg300=0.50 total=12345\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n")
    assert control.cpu_pressure(str(path)) == 3.25
    assert control.cpu_pressure(str(tmp_path / "absent")) is None       # no pressure information: null
    for text in ("", "garbage\n", "some avg10=lots\n", "some avg10=-1\n", "some avg10=nan\n", "full avg10=1.0\n"):
        path.write_text(text)
        assert control.cpu_pressure(str(path)) is None
    assert control.memory_mb() >= 0


def test_the_data_url_names_the_listening_address():
    assert control.data_url(("192.168.1.20", 8787)) == "http://192.168.1.20:8787"
    assert control.data_url(("fd00::20", 8787, 0, 0)) == "http://[fd00::20]:8787"


@pytest.mark.parametrize("made, result", [
    (dict(exit_status=0), {"state": "finished", "exit_status": 0}),
    (dict(exit_status=3), {"state": "finished", "exit_status": 3}),
    (dict(exit_status=255), {"state": "finished", "exit_status": 255}),
    (dict(outcome="cancelled", exit_status=137), {"state": "cancelled"}),
    (dict(outcome="timeout", exit_status=124, timeout=90),
     {"state": "failed", "reason": "the run reached its time limit of 90 seconds"}),
    (dict(error="cannot create container", exit_status=None), {"state": "failed", "reason": "cannot create container"}),
    (dict(outcome=None, exit_status=None), {"state": "failed", "reason": "the run ended without a usable exit status"}),
    (dict(exit_status=300), {"state": "failed", "reason": "the run ended without a usable exit status"}),
    (dict(executed=False, error="the upload stalled or the connection failed"),
     {"state": "failed", "reason": "not started: the upload stalled or the connection failed"}),
    (dict(executed=False, cancelled=True, error="the run was cancelled during the upload"), {"state": "cancelled"}),
    (dict(error="bad\nwords\x00" + "x" * 600, exit_status=None),
     {"state": "failed", "reason": ("bad?words?" + "x" * 600)[:500]}),
])
def test_a_runs_end_becomes_a_result_the_controller_accepts(made, result):
    found = control.result_of(record(**made))
    timings = found.pop("timings")
    assert found == result
    assert timings == ({} if made.get("executed") is False else {"upload": 2.5, "run": 7.5})
    assert found.get("reason", "x").isprintable() and len(found.get("reason", "")) <= 500


# --- the loop, with a scripted controller and a clock ------------------------

def test_it_registers_then_heartbeats_every_interval(tmp_path):
    loop, script, runs, clock = make(tmp_path)
    assert runs.listener == loop.run_ended
    assert loop.step() == 5
    (path, sent, _), (beat_path, beat, _) = script.calls
    assert path == "/hosts/register" and beat_path == "/hosts/heartbeat"
    assert sent == {"labels": ["linux", "python"], "cores": 6, "memory_mb": control.memory_mb(),
                    "version": __version__, "runner_version": __version__,
                    "code_hash": bundle.code_hash(control.CODE_DIR), "images_hash": bundle.built_images_hash(control.CODE_DIR),
                    "data_url": "http://127.0.0.1:8787",
                    "max_runs": 2, "max_run_cpus": 6, "max_run_memory_bytes": 8 << 30, "warm_slots": True,
                    "busy": False, "busy_reason": ""}
    assert beat == {"pressure": 2.5, "running_runs": [], "disk": {"warm_bytes": 0, "cache_bytes": 0}, "slots": [],
                    "busy": False, "busy_reason": ""}
    clock.at += 3
    assert loop.step() == 2 and len(script.calls) == 2       # nothing is due yet
    clock.at += 2
    runs.live = ["r1", "r2"]
    runs.slots.bytes = 3 << 30          # what the warm slots hold goes with every heartbeat
    runs.slots.listed = [{"key": "0123456789abcdef" * 2, "free": True}, {"key": "f" * 32, "free": False}]
    assert loop.step() == 5
    assert script.paths()[2:] == ["/hosts/heartbeat"]
    assert script.of("/hosts/heartbeat")[-1] == {"pressure": 2.5, "running_runs": ["r1", "r2"],
                                                 "disk": {"warm_bytes": 3 << 30, "cache_bytes": 0},
                                                 "slots": [{"key": "0123456789abcdef" * 2, "free": True},
                                                           {"key": "f" * 32, "free": False}],
                                                 "busy": False, "busy_reason": ""}


@pytest.mark.parametrize("changes, cores, one_run", [
    ({"max_cpus": 0}, os.cpu_count(), os.cpu_count()),      # nothing said: every core, for both
    ({"max_cpus": 6}, 6, 6),                                # only the limit of one run: the pool gets as much
    ({"max_cpus": 2.5, "default_cpus": 1}, 2, 2.5),
    ({"max_cpus": 4, "pool_cpus": 12}, 12, 4),              # three runs of four cores at once
    ({"max_cpus": 0, "pool_cpus": 3}, 3, os.cpu_count()),
])
def test_the_cores_of_the_pool_and_the_limit_of_one_run_are_registered_as_two_values(tmp_path, changes, cores, one_run):
    settings = config(tmp_path, controller_url=URL, runner_token=TOKEN, max_runs=1, default_memory="1g",
                      max_memory="2g", **changes)
    script = Script()
    control.Control(settings, Runs(), "http://127.0.0.1:8787", controller=script, clock=Clock(),
                    pressure=lambda: None, cores=lambda: None).step()
    sent = script.of("/hosts/register")[0]
    assert (sent["cores"], sent["max_run_cpus"], sent["max_runs"], sent["max_run_memory_bytes"]) == \
        (cores, one_run, 1, 2 << 30)
    assert isinstance(sent["cores"], int) and settings.cpu_limit == one_run


@pytest.mark.parametrize("value", [-1, 1.5, True, "4"])
def test_pool_cpus_must_be_a_whole_number(tmp_path, value):
    with pytest.raises(srv.ConfigError, match="pool_cpus must be a whole number"):
        config(tmp_path, pool_cpus=value)


def test_the_pressure_is_null_where_the_kernel_gives_none(tmp_path):
    # max_cpus 0: the helper's 16 matched only hosts with 16 cores (vap-8ob7).
    settings = config(tmp_path, controller_url=URL, runner_token=TOKEN, max_cpus=0)
    script = Script()
    loop = control.Control(settings, Runs(), "http://127.0.0.1:8787", controller=script, clock=Clock(),
                           pressure=lambda: control.cpu_pressure(str(tmp_path / "no-such-file")),
                           cores=lambda: None)
    loop.step()
    assert script.of("/hosts/heartbeat") == [{"pressure": None, "running_runs": [],
                                              "disk": {"warm_bytes": 0, "cache_bytes": 0}, "slots": [],
                                              "busy": False, "busy_reason": ""}]
    assert script.of("/hosts/register")[0]["cores"] == os.cpu_count()       # no max_cpus: every core


def test_the_interval_is_the_controllers_within_bounds(tmp_path):
    for said, interval in ((2, 2), (0.01, 1), (600, 15), ("soon", 5), (None, 5), (True, 5), (float("nan"), 5)):
        loop, script, _, _ = make(tmp_path)
        script.answers["/hosts/register"] = (200, {"name": "testbox", "heartbeat_seconds": said})
        assert loop.step() == interval
    loop, script, _, _ = make(tmp_path, heartbeat=0.5)
    assert loop.step() == 0.5


def test_a_409_on_a_heartbeat_registers_again_at_once(tmp_path):
    loop, script, _, clock = make(tmp_path)
    loop.step()
    answers = [(409, {"error": "this host is not registered; register first"}), (200, {"stop": []})]
    script.answers["/hosts/heartbeat"] = lambda payload: answers.pop(0)
    clock.at += 5
    assert loop.step() == 5
    assert script.paths()[2:] == ["/hosts/heartbeat", "/hosts/register", "/hosts/heartbeat"]
    # A controller that answers 409 whatever is done is a failure like any other, not a loop.
    script.answers["/hosts/heartbeat"] = (409, {"error": "no"})
    clock.at += 5
    before = len(script.calls)
    assert loop.step() == 5
    assert script.paths()[before:] == ["/hosts/heartbeat", "/hosts/register", "/hosts/heartbeat"]


def test_a_controller_that_is_down_is_tried_again_with_a_capped_pause(tmp_path, caplog):
    loop, script, runs, clock = make(tmp_path)
    script.down = True
    waits = []
    with caplog.at_level(logging.INFO, logger="vapula_runner"):
        for _ in range(6):
            waits.append(loop.step())
            clock.at += waits[-1]
        assert waits == [5, 10, 15, 15, 15, 15]
        assert set(script.paths()) == {"/hosts/register"}
        # One line for the outage, not one per try.
        assert len([line for line in caplog.messages if "the heartbeat failed" in line]) == 1
        script.down = False
        assert loop.step() == 5
        assert script.paths()[-2:] == ["/hosts/register", "/hosts/heartbeat"]
        assert "the controller answers again after 6 failed heartbeats" in caplog.text
    assert TOKEN not in caplog.text


@pytest.mark.parametrize("answer", [
    (200, None),                                    # not JSON, or not an object
    (200, {"stop": "r1"}), (200, {"stop": {"r1": 1}}), (200, {}),
    (200, {"stop": [None, 7, ["r1"], {"id": "r1"}, "", "not-a-run-here", "x" * 5000]}),
    (500, {"error": "internal error"}), (502, None), (301, None), (404, {"error": "no such route"}),
    control.ControllerError("the controller took too long to answer"),
    RuntimeError("anything at all"),
])
def test_whatever_the_controller_answers_the_loop_goes_on_and_no_run_is_touched(tmp_path, answer):
    loop, script, runs, clock = make(tmp_path)
    runs.live = ["r1"]
    script.answers["/hosts/heartbeat"] = answer
    for _ in range(3):
        clock.at += loop.step()
    assert runs.cancelled == []
    script.answers["/hosts/heartbeat"] = (200, {"stop": []})
    clock.at += loop.step()
    assert loop.step() == 5 and runs.cancelled == []


def test_a_stop_cancels_a_run_it_has_and_ignores_the_rest(tmp_path, caplog):
    loop, script, runs, clock = make(tmp_path)
    runs.live = ["r1", "r2"]
    script.answers["/hosts/heartbeat"] = (200, {"stop": ["r2", "r-unknown", "r-finished-long-ago"]})
    with caplog.at_level(logging.INFO, logger="vapula_runner"):
        loop.step()
        assert runs.cancelled == ["r2"]
        # The controller repeats the stop until the result arrives; the run is cancelled once.
        clock.at += 5
        loop.step()
        assert runs.cancelled == ["r2"]
        assert caplog.text.count("stopped at the controller's request") == 1
    assert "r-unknown" not in caplog.text


def test_a_result_is_reported_until_any_200_and_the_run_stays_listed_until_then(tmp_path):
    loop, script, runs, clock = make(tmp_path)
    runs.live = ["r1"]
    loop.step()
    runs.live = []
    loop.run_ended(record("r1", exit_status=3))
    assert loop._wake.is_set()                                  # the loop is woken, not left to its interval
    script.answers["/runs/r1/result"] = (503, {"error": "busy"})
    assert loop.step() == 5                                     # tried at once, refused: again in 5
    assert script.of("/runs/r1/result")[0] == {"state": "finished", "exit_status": 3,
                                               "timings": {"upload": 2.5, "run": 7.5}}
    clock.at += 5
    script.answers["/runs/r1/result"] = control.ControllerError("the controller cannot be reached")
    loop.step()
    assert script.of("/hosts/heartbeat")[-1]["running_runs"] == ["r1"]      # still listed: not yet reported
    assert loop.unreported() == ["r1"]
    clock.at += 10
    script.answers["/runs/r1/result"] = (200, {"recorded": False, "state": "failed"})     # any 200 ends it
    loop.step()
    assert loop.unreported() == [] and len(script.of("/runs/r1/result")) == 3
    clock.at += 5
    loop.step()
    assert script.of("/hosts/heartbeat")[-1]["running_runs"] == []
    assert len(script.of("/runs/r1/result")) == 3


def test_results_wait_in_order_for_a_controller_that_is_away_and_all_arrive(tmp_path):
    loop, script, runs, clock = make(tmp_path)
    loop.step()
    script.down = True
    for number in range(5):
        loop.run_ended(record(f"r{number}", exit_status=number))
        clock.at += loop.step()
    assert loop.unreported() == ["r0", "r1", "r2", "r3", "r4"]
    script.down = False
    clock.at += 15
    loop.step()
    assert loop.unreported() == []
    reported = [(path, sent["exit_status"]) for path, sent, _ in script.calls if path.endswith("/result")
                and (path, sent) not in []][-5:]
    assert reported == [(f"/runs/r{number}/result", number) for number in range(5)]


def test_a_result_the_controller_will_never_take_is_dropped_and_others_are_kept(tmp_path, caplog):
    loop, script, runs, clock = make(tmp_path)
    loop.step()
    script.answers["/runs/r-own/result"] = (404, {"error": "no such run"})        # a ticket signed elsewhere
    script.answers["/runs/r-bad/result"] = (400, {"error": "reason must be printable"})
    script.answers["/runs/r-auth/result"] = (401, {"error": f"bad token {TOKEN}"})
    for run_id in ("r-own", "r-bad", "r-auth", "r-later"):
        loop.run_ended(record(run_id))
    with caplog.at_level(logging.INFO, logger="vapula_runner"):
        loop.step()
    assert loop.unreported() == ["r-auth", "r-later"]          # a refused token may be put right: kept
    assert "refused its result for good" in caplog.text
    assert TOKEN not in caplog.text and "[token]" in caplog.text


def test_unreported_results_are_bounded_and_the_oldest_goes_first(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(control, "MAX_UNREPORTED", 3)
    monkeypatch.setattr(control, "MAX_LISTED_RUNS", 4)
    loop, script, runs, clock = make(tmp_path)
    script.down = True
    with caplog.at_level(logging.WARNING, logger="vapula_runner"):
        for number in range(5):
            loop.run_ended(record(f"r{number}"))
    assert loop.unreported() == ["r2", "r3", "r4"]
    assert "run r0: its result was never reported" in caplog.text
    runs.live = ["live1", "live2"]
    assert loop.running_runs() == ["live1", "live2", "r2", "r3"]        # live runs first, within the limit


def test_stopping_reports_what_is_left_within_its_bound(tmp_path):
    loop, script, runs, clock = make(tmp_path)
    for number in range(4):
        loop.run_ended(record(f"r{number}", outcome="cancelled", exit_status=137))

    def slow(payload):
        clock.at += 2          # each call takes two seconds of the clock
        return 200, {"recorded": True}

    script.default_result = slow
    assert loop.flush(5) == ["r3"]                  # 2 + 2 + 2 seconds: the fourth is not tried
    timeouts = [timeout for path, _, timeout in script.calls if path.endswith("/result")]
    assert timeouts == [5, 3, 1]                    # no call may outlast what is left
    # A controller that is gone costs the bound at most, and nothing is lost that could be kept.
    script.down = True
    assert loop.flush(5) == ["r3"]


def test_a_listener_is_never_given_to_a_runner_without_a_controller(tmp_path):
    made = srv.Service(config(tmp_path))
    try:
        assert made.listener is None and made.live_run_ids() == [] and made.cancel_run("r1") is False
    finally:
        made.stop(0)


# --- the HTTP side -----------------------------------------------------------

class FakeController:
    """An HTTP server on 127.0.0.1 standing in for Vapula. `script[path]` answers a handler."""

    def __init__(self):
        self.requests = []
        self.script = {}
        self.changed = threading.Condition()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *arguments):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                with outer.changed:
                    outer.requests.append({"path": self.path, "token": self.headers.get("Authorization", ""),
                                           "body": json.loads(body or b"null")})
                    outer.changed.notify_all()
                self.close_connection = True
                try:
                    outer.script.get(self.path, outer.answer)(self)
                except OSError:
                    pass

            do_GET = do_POST

        class Server(ThreadingHTTPServer):
            daemon_threads = True

        self.server = Server(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    @staticmethod
    def send(handler, status, body, headers=()):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        handler.send_response(status)
        handler.send_header("Content-Length", str(len(data)))
        for name, value in headers:
            handler.send_header(name, value)
        handler.end_headers()
        handler.wfile.write(data)

    def answer(self, handler):
        if handler.path.endswith("/register"):
            self.send(handler, 200, {"name": "testbox", "enabled": True, "heartbeat_seconds": 5})
        elif handler.path.endswith("/heartbeat"):
            self.send(handler, 200, {"stop": []})
        else:
            self.send(handler, 200, {"recorded": True, "state": "finished"})

    def of(self, suffix):
        with self.changed:
            return [request for request in self.requests if request["path"].endswith(suffix)]

    def wait_for(self, suffix, count=1, seconds=20):
        with self.changed:
            assert self.changed.wait_for(
                lambda: len([r for r in self.requests if r["path"].endswith(suffix)]) >= count, seconds), \
                f"no {suffix} request arrived: {[r['path'] for r in self.requests]}"
        return self.of(suffix)

    def stop(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()


@pytest.fixture
def controller():
    made = FakeController()
    yield made
    made.stop()


def test_a_call_carries_the_token_as_a_bearer_and_json(controller):
    client = control.Controller(controller.url + "/", TOKEN, 5)
    assert client.post("/hosts/heartbeat", {"pressure": None, "running_runs": ["r1"]}) == (200, {"stop": []})
    request, = controller.requests
    assert request == {"path": "/api/v1/compute/hosts/heartbeat", "token": f"Bearer {TOKEN}",
                       "body": {"pressure": None, "running_runs": ["r1"]}}
    # A path in the address is kept in front (a controller behind a proxy).
    control.Controller(controller.url + "/vapula/", TOKEN, 5).post("/hosts/register", {})
    assert controller.requests[-1]["path"] == "/vapula/api/v1/compute/hosts/register"


def test_a_redirect_is_not_followed_so_the_token_goes_nowhere_else(controller):
    elsewhere = FakeController()
    try:
        for status in (301, 302, 303, 307, 308):
            controller.script["/api/v1/compute/hosts/register"] = lambda handler, status=status: controller.send(
                handler, status, b"", [("Location", elsewhere.url + "/api/v1/compute/hosts/register")])
            assert control.Controller(controller.url, TOKEN, 5).post("/hosts/register", {}) == (status, None)
        assert elsewhere.requests == []
    finally:
        elsewhere.stop()


def test_answers_that_are_not_a_json_object_are_a_status_and_nothing_more(controller):
    for body in (b"<html>busy</html>", b"[1, 2]", b'"text"', b"\xff\xfe", b"", b"[" * 100000):
        controller.script["/api/v1/compute/hosts/heartbeat"] = lambda handler, body=body: controller.send(
            handler, 200, body)
        if len(body) > control.MAX_ANSWER_BYTES:
            with pytest.raises(control.ControllerError, match="too large"):
                control.Controller(controller.url, TOKEN, 5).post("/hosts/heartbeat", {})
        else:
            assert control.Controller(controller.url, TOKEN, 5).post("/hosts/heartbeat", {}) == (200, None)


def test_a_call_is_bounded_in_all_however_the_controller_stalls(controller):
    release = threading.Event()

    def silent(handler):
        release.wait(30)

    def dripping(handler):          # a byte now and then: every read succeeds, the answer never ends
        handler.send_response(200)
        handler.send_header("Content-Length", "100000")
        handler.end_headers()
        while not release.wait(0.05):
            handler.wfile.write(b" ")
            handler.wfile.flush()

    try:
        for answer in (silent, dripping):
            controller.script["/api/v1/compute/hosts/heartbeat"] = answer
            began = time.monotonic()
            with pytest.raises(control.ControllerError, match="took too long") as caught:
                control.Controller(controller.url, TOKEN, 0.4).post("/hosts/heartbeat", {})
            assert time.monotonic() - began < 3
            assert TOKEN not in str(caught.value)
    finally:
        release.set()


def test_no_failure_puts_the_token_in_an_error_or_the_log(controller, caplog, tmp_path):
    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    refused = f"http://127.0.0.1:{closed.getsockname()[1]}"
    closed.close()
    with pytest.raises(control.ControllerError) as caught:
        control.Controller(refused, TOKEN, 2).post("/hosts/register", {})
    assert "cannot be reached" in str(caught.value) and TOKEN not in str(caught.value)
    with pytest.raises(control.ControllerError) as caught:
        control.Controller("http://no-such-host.invalid:8800", TOKEN, 2).post("/hosts/register", {})
    assert TOKEN not in str(caught.value)
    # The whole loop against answers that echo the token, hang up, or are refused.
    echo = {"error": f"unknown token {TOKEN} in Authorization: Bearer {TOKEN}"}
    controller.script["/api/v1/compute/hosts/register"] = lambda handler: controller.send(handler, 401, echo)
    controller.script["/api/v1/compute/runs/r1/result"] = lambda handler: handler.connection.close()
    settings = config(tmp_path, controller_url=controller.url, runner_token=TOKEN, controller_timeout=2)
    with caplog.at_level(logging.DEBUG):
        loop = control.Control(settings, Runs(), "http://127.0.0.1:8787", clock=Clock(), cores=lambda: None)
        loop.run_ended(record("r1"))
        loop.step()
        loop.flush(1)
    assert "the heartbeat failed" in caplog.text and "reporting a result failed" in caplog.text
    assert TOKEN not in caplog.text and SECRET not in caplog.text
    assert TOKEN not in repr(loop.config)


# --- with a real data port and the stand-in docker ---------------------------

def controlled(make_port, controller, **options):
    """A data port whose runs a real control loop reports to the fake controller."""
    made = make_port(controller_url=controller.url, runner_token=TOKEN, labels=["python"], controller_timeout=2)
    options.setdefault("cores", lambda: None)       # not this machine's own load
    loop = control.Control(made.config, made.service, control.data_url(made.server.server_address), **options)
    return made, loop


def test_a_run_is_listed_from_its_upload_and_reported_when_it_ends(make_port, docker, controller):
    made, loop = controlled(make_port, controller)
    docker.mode("exit:3")
    loop.step()
    assert controller.of("/register")[0]["body"]["data_url"] == f"http://127.0.0.1:{made.port}"
    assert controller.of("/heartbeat")[0]["body"]["running_runs"] == []
    status, _ = made.run("r1")
    assert status == 200 and loop.unreported() == ["r1"]
    assert loop.running_runs() == ["r1"]                # over, and still listed until the report is taken
    loop.step()
    report, = controller.of("/runs/r1/result")
    assert (report["body"]["state"], report["body"]["exit_status"]) == ("finished", 3)
    assert set(report["body"]["timings"]) == {"upload", "run"}
    assert loop.unreported() == [] and loop.running_runs() == []
    # A run that is going on is listed as it is.
    docker.mode("hang")
    connection = attach(made, "r2")
    assert loop.running_runs() == ["r2"]
    connection.close()
    made.wait("r2")
    loop.step()
    assert controller.of("/runs/r2/result")[0]["body"]["state"] == "cancelled"


def test_a_run_that_was_accepted_and_never_started_is_reported_as_failed(make_port, docker, controller):
    made, loop = controlled(make_port, controller)
    status, data = made.run("r1", data=snapshot(member("../evil", b"x")))
    assert status == 400 and made.wait_gone("r1")
    assert loop.unreported() == ["r1"]
    loop.step()
    body = controller.of("/runs/r1/result")[0]["body"]
    assert body["state"] == "failed" and body["reason"].startswith("not started: ") and "leaves the tree" in body["reason"]
    # A request refused before the runner took it (no slot, a bad ticket) was never this runner's run.
    assert made.run("r2", ticket=made.ticket("r2", secret="another-secret-" + "x" * 30))[0] == 401
    assert loop.unreported() == []


def test_the_controllers_stop_cancels_a_run_and_the_cancel_is_reported(make_port, docker, controller):
    made, loop = controlled(make_port, controller)
    docker.mode("hang")
    assert made.run("r1", {"detach": True})[0] == 202
    stops = [["r-unknown"], ["r1", "r-unknown"]]
    controller.script["/api/v1/compute/hosts/heartbeat"] = lambda handler: controller.send(
        handler, 200, {"stop": stops.pop(0) if stops else []})
    loop.step()                                         # a stop for a run it never had: nothing happens
    assert not made.record("r1").done.is_set() and not made.record("r1").cancelled.is_set()
    loop._next_beat = 0
    loop.step()
    made.wait("r1")
    assert made.record("r1").outcome == "cancelled" and docker.containers() == []
    loop.step()
    assert controller.of("/runs/r1/result")[0]["body"]["state"] == "cancelled"
    # A stop for a run that has finished is harmless.
    assert made.service.cancel_run("r1") is False
    controller.script["/api/v1/compute/hosts/heartbeat"] = lambda handler: controller.send(
        handler, 200, {"stop": ["r1"]})
    loop._next_beat = 0
    loop.step()
    assert made.record("r1").outcome == "cancelled" and made.left_behind() == []


def test_a_controller_that_hangs_or_is_down_or_returns_mid_run_does_not_touch_a_running_run(
        make_port, docker, controller):
    made, loop = controlled(make_port, controller)
    release = threading.Event()
    hung = threading.Event()

    def hang(handler):
        hung.set()
        release.wait(30)

    for path in ("/api/v1/compute/hosts/register", "/api/v1/compute/hosts/heartbeat"):
        controller.script[path] = hang
    loop.start()                                        # the real thread, stuck in a call that never answers
    try:
        assert hung.wait(10)
        docker.mode("exit:4")
        began = time.monotonic()
        status, data = made.run("r1")                   # the whole run, upload to exit status, meanwhile
        assert status == 200 and time.monotonic() - began < 10
        assert made.record("r1").exit_status == 4 and made.record("r1").clean is True
        docker.mode("hang")
        connection = attach(made, "r2")
        # The controller goes away altogether, then comes back with nothing in memory (a restart).
        controller.script.clear()
        answers = {"registered": False}

        def restarted(handler):
            if handler.path.endswith("/register"):
                answers["registered"] = True
                return controller.answer(handler)
            if not answers["registered"]:
                return controller.send(handler, 409, {"error": "this host is not registered; register first"})
            return controller.answer(handler)

        controller.script["/api/v1/compute/hosts/heartbeat"] = restarted
        controller.script["/api/v1/compute/hosts/register"] = restarted
        release.set()
        loop._next_beat = 0
        loop._wake.set()
        listed = controller.wait_for("/heartbeat", 2)
        assert not made.record("r2").done.is_set() and not made.record("r2").cancelled.is_set()
        assert controller.wait_for("/runs/r1/result")[0]["body"]["exit_status"] == 4    # reported once it could be
        assert any("r2" in request["body"]["running_runs"] for request in controller.wait_for("/heartbeat", 2))
        assert listed
        connection.close()
        made.wait("r2")
        assert controller.wait_for("/runs/r2/result")[0]["body"]["state"] == "cancelled"
    finally:
        release.set()
        loop.close()
    assert loop.unreported() == []


def test_a_listener_that_fails_does_not_fail_the_run(make_port, docker):
    made = make_port()

    def broken(found):
        raise RuntimeError("the control loop is broken")

    made.service.listener = broken
    docker.mode("exit:2")
    status, _ = made.run("r1")
    assert status == 200 and made.record("r1").exit_status == 2 and made.record("r1").clean is True
    assert made.run("r2", data=snapshot(member("../evil", b"x")))[0] == 400 and made.wait_gone("r2")


# --- the daemon --------------------------------------------------------------

def daemon(tmp_path, **changes):
    """The runner as it is started on a host, with a `docker` on PATH that is the stand-in."""
    state = tmp_path / "docker-state"
    state.mkdir(exist_ok=True)
    tools = tmp_path / "tools"
    tools.mkdir(exist_ok=True)
    (tools / "fake_docker.py").write_text(FAKE_DOCKER)
    (tools / "docker").write_text(f"#!/bin/sh\nexec '{sys.executable}' '{tools / 'fake_docker.py'}' \"$@\"\n")
    (tools / "docker").chmod(0o755)
    path = write_config(tmp_path, default_image="run-python:local", **changes)
    env = {**os.environ, "PATH": f"{tools}{os.pathsep}{os.environ.get('PATH', '')}", "FAKE_DOCKER_STATE": str(state),
           "FAKE_DOCKER_MODE": "hang"}
    return subprocess.Popen([sys.executable, "-m", "vapula_runner", "--config", str(path)], stderr=subprocess.PIPE,
                            text=True, cwd=Path(srv.__file__).parent.parent, env=env)


def test_the_daemon_registers_reports_a_run_cancelled_by_sigterm_and_never_shows_the_token(tmp_path, controller):
    process = daemon(tmp_path, controller_url=controller.url, runner_token=TOKEN, labels=["python"],
                     controller_timeout=2)
    try:
        first = process.stderr.readline()
        number = int(first.split(" port ")[1].split(",")[0])
        registered, = controller.wait_for("/register")
        assert registered["token"] == f"Bearer {TOKEN}"
        assert registered["body"]["data_url"] == f"http://127.0.0.1:{number}"
        assert registered["body"]["labels"] == ["python"] and registered["body"]["version"] == __version__
        controller.wait_for("/heartbeat")
        # The token and the ticket secret are in the file only: not among the process's arguments.
        arguments = Path(f"/proc/{process.pid}/cmdline").read_bytes()
        assert TOKEN.encode() not in arguments and SECRET.encode() not in arguments
        assert TOKEN.encode() not in Path(f"/proc/{process.pid}/environ").read_bytes()
        # A detached run that hangs, then SIGTERM: it is cancelled, cleaned up, and reported on the way out.
        from test_server import Port
        client = Port.__new__(Port)
        client.port = number
        assert client.run("r1", {"detach": True})[0] == 202
        process.send_signal(signal.SIGTERM)
        rest = process.stderr.read()
        assert process.wait(timeout=30) == 0
    finally:
        if process.poll() is None:
            process.kill()
        process.stderr.close()
    report, = controller.of("/runs/r1/result")
    assert report["body"]["state"] == "cancelled"
    logged = first + rest
    assert "registered with the controller as testbox" in logged and "stopped" in logged
    assert TOKEN not in logged and SECRET not in logged
    assert sorted(path.name for path in (tmp_path / "work").iterdir()) in (
        ["outputs", "started.log"], ["image-usage.json", "outputs", "started.log"])
    assert list((tmp_path / "docker-state").glob("container-*")) == []


def test_the_daemon_stops_within_its_bound_when_the_controller_never_answers(tmp_path, controller):
    release = threading.Event()
    for path in ("register", "heartbeat"):
        controller.script[f"/api/v1/compute/hosts/{path}"] = lambda handler: release.wait(60)
    controller.script["/api/v1/compute/runs/r1/result"] = lambda handler: release.wait(60)
    process = daemon(tmp_path, controller_url=controller.url, runner_token=TOKEN, controller_timeout=1)
    try:
        number = int(process.stderr.readline().split(" port ")[1].split(",")[0])
        controller.wait_for("/register")
        from test_server import Port
        client = Port.__new__(Port)
        client.port = number
        assert client.run("r1", {"detach": True})[0] == 202        # runs start whatever the controller does
        began = time.monotonic()
        process.send_signal(signal.SIGTERM)
        rest = process.stderr.read()
        assert process.wait(timeout=30) == 0
        assert time.monotonic() - began < control.SHUTDOWN_REPORT_SECONDS + 8
    finally:
        release.set()
        if process.poll() is None:
            process.kill()
        process.stderr.close()
    assert "1 results were not reported to the controller before stopping: r1" in rest
    assert TOKEN not in rest
    assert list((tmp_path / "docker-state").glob("container-*")) == []


def test_the_daemon_without_a_controller_stands_alone_and_calls_nobody(tmp_path):
    process = daemon(tmp_path)
    try:
        number = int(process.stderr.readline().split(" port ")[1].split(",")[0])
        assert "no controller configured: standing alone" in process.stderr.readline()
        from test_server import Port
        client = Port.__new__(Port)
        client.port = number
        assert client.run("r1", {"detach": True})[0] == 202        # as the first trial used it
        status, data = client.call("GET", "/v1/runs/r1", ticket=client.ticket("r1"))
        assert status == 200 and data["state"] in ("starting", "running")
        process.send_signal(signal.SIGTERM)
        rest = process.stderr.read()
        assert process.wait(timeout=30) == 0
    finally:
        if process.poll() is None:
            process.kill()
        process.stderr.close()
    assert "controller" not in rest and "stopped" in rest
    assert list((tmp_path / "docker-state").glob("container-*")) == []


# --- warm slots and a controller from before them (vap-oq6f.45) ---------------

def older(script):
    """Make *script* a controller that refuses the keys it does not know, as one from before
    warm slots were reported does."""
    def register(payload):
        if "warm_slots" in payload:
            return 400, {"error": "body has unknown key 'warm_slots'", "field": "body"}
        return 200, {"name": "testbox", "enabled": True, "heartbeat_seconds": 5}

    def heartbeat(payload):
        if "slots" in payload:
            return 400, {"error": "body has unknown key 'slots'", "field": "body"}
        return 200, {"stop": []}
    script.answers["/hosts/register"], script.answers["/hosts/heartbeat"] = register, heartbeat


def test_an_older_controller_is_registered_with_and_heartbeated_without_the_new_fields(tmp_path, caplog):
    loop, script, runs, clock = make(tmp_path)
    runs.slots.listed = [{"key": "0123456789abcdef" * 2, "free": True}]
    older(script)
    with caplog.at_level(logging.WARNING, logger="vapula_runner"):
        assert loop.step() == 5
        clock.at += 5
        assert loop.step() == 5
    first, middle, last = script.of("/hosts/register")
    assert first["warm_slots"] is True and "busy" in first
    assert middle["warm_slots"] is True and "busy" not in middle and "busy_reason" not in middle
    assert {key: value for key, value in middle.items() if key != "warm_slots"} == last
    # Not one refused heartbeat: the registration already said what the controller knows.
    assert script.of("/hosts/heartbeat") == [{"pressure": 2.5, "running_runs": [],
                                              "disk": {"warm_bytes": 0, "cache_bytes": 0}}] * 2
    assert len([line for line in caplog.messages if "does not know warm slots" in line]) == 1


def test_a_registration_refused_either_way_is_a_failure_with_the_first_reason(tmp_path, caplog):
    loop, script, _, _ = make(tmp_path)
    script.answers["/hosts/register"] = (400, {"error": "labels must be a list"})
    with caplog.at_level(logging.WARNING, logger="vapula_runner"):
        loop.step()
    assert len(script.of("/hosts/register")) == 4 and script.of("/hosts/heartbeat") == []
    assert any("labels must be a list" in line for line in caplog.messages)


def test_a_controller_replaced_by_an_older_one_gets_its_heartbeats_without_slots(tmp_path, caplog):
    loop, script, runs, clock = make(tmp_path)
    runs.slots.listed = [{"key": "0123456789abcdef" * 2, "free": True}]
    assert loop.step() == 5
    assert script.of("/hosts/heartbeat")[-1]["slots"] == runs.slots.listed
    older(script)                           # the host stays registered there: no 409, no new registration
    with caplog.at_level(logging.WARNING, logger="vapula_runner"):
        for _ in range(3):
            clock.at += 5
            assert loop.step() == 5         # no heartbeat is lost
    beats = script.of("/hosts/heartbeat")
    # The refused one is tried without the newest keys, then without the slots, and then stays so.
    assert ["slots" in beat for beat in beats] == [True, True, True, False, False, False]
    assert ["busy" in beat for beat in beats] == [True, True, False, False, False, False]
    assert len(script.of("/hosts/register")) == 1
    assert len([line for line in caplog.messages if "refused a heartbeat that lists warm slots" in line]) == 1


def test_after_registering_again_the_slots_are_offered_again(tmp_path):
    loop, script, runs, clock = make(tmp_path)
    older(script)
    loop.step()
    script.answers["/hosts/register"] = (200, {"name": "testbox", "enabled": True, "heartbeat_seconds": 5})
    script.answers["/hosts/heartbeat"] = lambda payload: (409, {"error": "register first"}) \
        if "slots" not in payload else (200, {"stop": []})
    clock.at += 5
    assert loop.step() == 5                 # 409: registers again, this time with a controller that knows
    assert script.of("/hosts/register")[-1]["warm_slots"] is True
    assert "slots" in script.of("/hosts/heartbeat")[-1]


def test_a_heartbeat_refused_with_and_without_slots_fails_and_slots_are_tried_again(tmp_path):
    loop, script, _, clock = make(tmp_path)
    loop.step()
    script.answers["/hosts/heartbeat"] = (400, {"error": "pressure must be a number"})
    clock.at += 5
    loop.step()
    assert ["slots" in beat for beat in script.of("/hosts/heartbeat")] == [True, True, True, False]
    assert ["busy" in beat for beat in script.of("/hosts/heartbeat")] == [True, True, False, False]
    script.answers["/hosts/heartbeat"] = (200, {"stop": []})
    clock.at += 60
    loop.step()
    assert "slots" in script.of("/hosts/heartbeat")[-1]


# --- busy elsewhere, and a controller from before it (vap-oq6f.54) ------------

def before_busy(script):
    """Make *script* a controller that knows warm slots and refuses the keys that say a host is
    busy elsewhere, as one from before vap-oq6f.54 does."""
    def register(payload):
        if "busy" in payload or "busy_reason" in payload:
            return 400, {"error": "body has unknown key 'busy'", "field": "body"}
        return 200, {"name": "testbox", "enabled": True, "heartbeat_seconds": 5}

    def heartbeat(payload):
        if "busy" in payload or "busy_reason" in payload:
            return 400, {"error": "body has unknown key 'busy'", "field": "body"}
        return 200, {"stop": []}
    script.answers["/hosts/register"], script.answers["/hosts/heartbeat"] = register, heartbeat


def test_a_host_without_a_run_image_does_not_offer_its_label_until_the_image_is_back(tmp_path, caplog):
    """vap-ynq7: mediabox was offered for python runs with no run-python:local, which cannot be pulled."""
    loop, script, runs, clock = make(tmp_path)
    runs.missing = ["run-python:local"]
    with caplog.at_level(logging.INFO, logger="vapula_runner"):
        loop.step()
    assert script.of("/hosts/register")[-1]["labels"] == ["linux"]
    assert any("run-python:local" in line and "python" in line for line in caplog.messages)
    clock.at += 5
    loop.step()
    assert len(script.of("/hosts/register")) == 1       # nothing changed: no new registration
    runs.missing = []                                   # the image was built again
    clock.at += 5
    loop.step()
    assert len(script.of("/hosts/register")) == 2
    assert script.of("/hosts/register")[-1]["labels"] == ["linux", "python"]


def test_the_registration_and_every_heartbeat_say_whether_the_host_is_busy_elsewhere(tmp_path, caplog):
    loop, script, runs, clock = make(tmp_path)
    runs.busy = "another process holds the lock file /home/bench/example-eval/lock"
    with caplog.at_level(logging.INFO, logger="vapula_runner"):
        loop.step()
        assert script.of("/hosts/register")[-1]["busy"] is True
        assert script.of("/hosts/register")[-1]["busy_reason"] == runs.busy
        assert (script.of("/hosts/heartbeat")[-1]["busy"], script.of("/hosts/heartbeat")[-1]["busy_reason"]) == \
            (True, runs.busy)
        clock.at += 5
        loop.step()
        runs.busy = ""
        clock.at += 5
        loop.step()
    assert [(beat["busy"], beat["busy_reason"]) for beat in script.of("/hosts/heartbeat")] == \
        [(True, "another process holds the lock file /home/bench/example-eval/lock")] * 2 + [(False, "")]
    # Said in the log when it changes, not with every heartbeat.
    assert len([line for line in caplog.messages if "is busy with other work" in line]) == 1
    assert len([line for line in caplog.messages if "no longer busy" in line]) == 1


def test_the_reason_sent_is_one_line_within_the_controllers_limit(tmp_path):
    loop, script, runs, _ = make(tmp_path)
    runs.busy = "lock\n" + "x" * 500
    loop.step()
    sent = script.of("/hosts/heartbeat")[-1]["busy_reason"]
    assert sent.isprintable() and len(sent) <= 200 and sent.startswith("lock?x")


def test_a_run_refused_for_being_busy_is_told_to_the_controller_at_once(tmp_path):
    loop, script, runs, clock = make(tmp_path)
    assert loop.step() == 5
    clock.at += 1
    assert loop.step() == 4 and len(script.of("/hosts/heartbeat")) == 1
    runs.busy = "another process holds the lock file /x"
    runs.busy_noticed()                     # the data port refused a run for it
    assert loop.step() == 5                 # not in four seconds: now
    assert script.of("/hosts/heartbeat")[-1]["busy"] is True
    runs.busy_noticed()                     # the controller knows already: nothing more is sent
    clock.at += 1
    assert loop.step() == 4 and len(script.of("/hosts/heartbeat")) == 2


def test_a_controller_from_before_busy_is_told_the_rest_and_the_runner_goes_on(tmp_path, caplog):
    loop, script, runs, clock = make(tmp_path)
    runs.slots.listed = [{"key": "0123456789abcdef" * 2, "free": True}]
    runs.busy = "another process holds the lock file /x"
    before_busy(script)
    with caplog.at_level(logging.WARNING, logger="vapula_runner"):
        assert loop.step() == 5
        clock.at += 5
        assert loop.step() == 5
    first, second = script.of("/hosts/register")
    assert first["busy"] is True and second["warm_slots"] is True and "busy" not in second
    # Not one refused heartbeat, and the slots are still listed.
    assert script.of("/hosts/heartbeat") == [{"pressure": 2.5, "running_runs": [],
                                              "disk": {"warm_bytes": 0, "cache_bytes": 0},
                                              "slots": runs.slots.listed}] * 2
    assert len([line for line in caplog.messages if "does not know that a host can be busy" in line]) == 1


def test_a_controller_replaced_by_one_from_before_busy_loses_no_heartbeat(tmp_path, caplog):
    loop, script, runs, clock = make(tmp_path)
    assert loop.step() == 5
    before_busy(script)
    with caplog.at_level(logging.WARNING, logger="vapula_runner"):
        for _ in range(3):
            clock.at += 5
            assert loop.step() == 5
    beats = script.of("/hosts/heartbeat")
    assert ["busy" in beat for beat in beats] == [True, True, False, False, False]
    assert all("slots" in beat for beat in beats)
    assert len(script.of("/hosts/register")) == 1
    assert len([line for line in caplog.messages if "refused a heartbeat that says whether" in line]) == 1


def test_a_controller_that_is_replaced_by_a_newer_one_is_told_everything_again_without_a_restart(tmp_path):
    loop, script, runs, clock = make(tmp_path)
    before_busy(script)
    loop.step()
    for _ in range(3):
        clock.at += 5
        loop.step()
    assert not any("busy" in beat for beat in script.of("/hosts/heartbeat"))
    tried = len(script.calls)
    # Still the older one when the full form is next tried: one refused call, and no heartbeat lost.
    clock.at += control.RETRY_NEWER_SECONDS
    assert loop.step() == 5
    assert ["busy" in payload for _, payload, _ in script.calls[tried:]] == [True, False]
    # The controller is upgraded. The runner was not restarted and nothing told it to register.
    script.answers["/hosts/register"] = (200, {"name": "testbox", "enabled": True, "heartbeat_seconds": 5})
    script.answers["/hosts/heartbeat"] = (200, {"stop": []})
    clock.at += 5
    loop.step()
    assert "busy" not in script.of("/hosts/heartbeat")[-1]      # not before the next try is due
    runs.busy = "another process holds the lock file /x"
    clock.at += control.RETRY_NEWER_SECONDS
    loop.step()
    assert script.of("/hosts/heartbeat")[-1]["busy"] is True
    # It registers again, so the controller also learns what only a registration says.
    clock.at += 5
    loop.step()
    assert len(script.of("/hosts/register")) == 3 and script.of("/hosts/register")[-1]["busy"] is True
    assert script.of("/hosts/heartbeat")[-1]["busy"] is True


# --- cores in use by other work, and a controller from before them (vap-oq6f.58) ---

def before_cores(script):
    """Make *script* a controller that knows busy and warm slots and refuses the keys that say
    how many cores other work is using, as one from before vap-oq6f.58 does."""
    def refuses(payload):
        return "host_cores" in payload or "cores_in_use_elsewhere" in payload

    def register(payload):
        if refuses(payload):
            return 400, {"error": "body has unknown key 'cores_in_use_elsewhere'", "field": "body"}
        return 200, {"name": "testbox", "enabled": True, "heartbeat_seconds": 5}

    def heartbeat(payload):
        if refuses(payload):
            return 400, {"error": "body has unknown key 'cores_in_use_elsewhere'", "field": "body"}
        return 200, {"stop": []}
    script.answers["/hosts/register"], script.answers["/hosts/heartbeat"] = register, heartbeat


def said(payload):
    return payload.get("host_cores"), payload.get("cores_in_use_elsewhere")


def test_the_registration_and_every_heartbeat_say_the_cores_in_use_by_other_work(tmp_path):
    seen = [(12, None), (12, 7.5), (12, 0.0)]
    loop, script, runs, clock = make(tmp_path, cores=lambda: seen.pop(0))
    assert loop.step() == 5
    # A first sample has nothing to compare: the host's cores, and no figure yet.
    assert script.of("/hosts/register")[-1]["host_cores"] == 12
    assert "cores_in_use_elsewhere" not in script.of("/hosts/register")[-1]
    assert "cores_in_use_elsewhere" not in script.of("/hosts/heartbeat")[-1]
    for _ in range(2):
        clock.at += 5
        assert loop.step() == 5
    assert [said(beat) for beat in script.of("/hosts/heartbeat")] == [(12, None), (12, 7.5), (12, 0.0)]
    # The cores the host gives the pool are still their own value: 6 of the 12 here.
    assert script.of("/hosts/register")[-1]["cores"] == 6
    assert len(script.of("/hosts/register")) == 1 and len(script.calls) == 4    # measured once a heartbeat


def test_where_the_cores_cannot_be_measured_nothing_is_sent_and_a_fault_stops_no_heartbeat(tmp_path, caplog):
    def broken():
        raise OSError("no /proc here")

    loop, script, _, clock = make(tmp_path, cores=broken)
    with caplog.at_level(logging.ERROR, logger="vapula_runner"):
        assert loop.step() == 5
        clock.at += 5
        assert loop.step() == 5
    assert [said(beat) for beat in script.of("/hosts/heartbeat")] == [(None, None)] * 2
    assert all("host_cores" not in beat for beat in script.of("/hosts/heartbeat"))
    assert script.paths() == ["/hosts/register", "/hosts/heartbeat", "/hosts/heartbeat"]


def test_the_default_measurement_is_of_the_services_own_containers(tmp_path, monkeypatch):
    settings = config(tmp_path, controller_url=URL, runner_token=TOKEN)
    runs, clock, made = Runs(), Clock(), []

    class Meter:
        def __init__(self, own_runs, **options):
            made.append((own_runs, options))

        def sample(self):
            return 12, 3.25

    runs.own_containers = lambda: [("r1", 4, "ab" * 32)]
    monkeypatch.setattr(control, "Elsewhere", Meter)
    script = Script()
    loop = control.Control(settings, runs, "http://127.0.0.1:8787", controller=script, clock=clock)
    assert made == [(runs.own_containers, {"clock": clock})]
    loop.step()
    assert said(script.of("/hosts/heartbeat")[-1]) == (12, 3.25)


def test_a_controller_from_before_the_cores_is_told_the_rest_and_the_runner_goes_on(tmp_path, caplog):
    loop, script, runs, clock = make(tmp_path, cores=lambda: (12, 7.5))
    runs.slots.listed = [{"key": "0123456789abcdef" * 2, "free": True}]
    runs.busy = "another process holds the lock file /x"
    before_cores(script)
    with caplog.at_level(logging.WARNING, logger="vapula_runner"):
        assert loop.step() == 5
        clock.at += 5
        assert loop.step() == 5
    first, second = script.of("/hosts/register")
    assert said(first) == (12, 7.5) and said(second) == (None, None)
    assert second["busy"] is True and second["warm_slots"] is True
    assert {key: value for key, value in first.items() if key not in ("host_cores", "cores_in_use_elsewhere")} \
        == second
    # Not one refused heartbeat, and it still says the host is busy and lists the slots.
    assert script.of("/hosts/heartbeat") == [{"pressure": 2.5, "running_runs": [],
                                              "disk": {"warm_bytes": 0, "cache_bytes": 0},
                                              "slots": runs.slots.listed, "busy": True,
                                              "busy_reason": runs.busy}] * 2
    assert len([line for line in caplog.messages if "does not know how many cores" in line]) == 1


def test_a_controller_from_before_busy_or_warm_slots_is_still_registered_with(tmp_path):
    for older_one, kept in ((before_busy, {"warm_slots"}), (older, set())):
        loop, script, _, _ = make(tmp_path, cores=lambda: (12, 7.5))
        older_one(script)
        assert loop.step() == 5
        last = script.of("/hosts/register")[-1]
        assert {"warm_slots", "busy", "host_cores", "cores_in_use_elsewhere"} & set(last) == kept
        assert said(script.of("/hosts/register")[0]) == (12, 7.5)
        assert len(script.of("/hosts/heartbeat")) == 1
        assert not {"busy", "host_cores", "cores_in_use_elsewhere"} & set(script.of("/hosts/heartbeat")[0])


def test_an_older_controller_refusing_max_runs_registers_without_limits(tmp_path, caplog):
    loop, script, _, clock = make(tmp_path)
    script.answers["/hosts/register"] = lambda body: (400, {"error": "unknown key 'max_runs'"}) \
        if "max_runs" in body else (200, {"name": "h", "heartbeat_seconds": 5})
    with caplog.at_level(logging.WARNING, logger="vapula_runner"):
        assert loop.step() == 5
    last = script.of("/hosts/register")[-1]
    assert set(last) == {"labels", "cores", "memory_mb", "version", "runner_version", "code_hash", "images_hash",
                         "data_url"}
    assert any("older" in msg for msg in caplog.messages)
    assert len(script.of("/hosts/heartbeat")) == 1
    assert not {"slots", "busy", "host_cores", "cores_in_use_elsewhere"} & set(script.of("/hosts/heartbeat")[0])
    # All forms refused: keeps the first refusal reason.
    script.answers["/hosts/register"] = lambda body: (400, {"error": f"bad:{'max_runs' in body}"})
    clock.at += 300
    assert loop.step() == 5
    assert "bad:True" in loop._register()


def test_unreported_results_survive_a_runner_restart(tmp_path):
    loop, script, service, _ = make(tmp_path)
    script.answers["/runs/r-saved/result"] = (503, {"error": "down"})
    loop.run_ended(record("r-saved", outcome="exited", exit_status=0))
    unreported_file = Path(loop.config.work_root) / "unreported.json"
    assert unreported_file.exists() and (unreported_file.stat().st_mode & 0o777) == 0o600
    loop.step()
    assert loop.unreported() == ["r-saved"]

    # Restart Control on the same config/work_root: the saved result is loaded and reported.
    script.answers.pop("/runs/r-saved/result")
    restarted = control.Control(loop.config, service, "http://127.0.0.1:8787",
                                controller=script, clock=loop._clock, pressure=lambda: 0.0, cores=lambda: None)
    assert restarted.unreported() == ["r-saved"]
    restarted.step()
    assert restarted.unreported() == []
    assert not unreported_file.exists()
    assert any(r["state"] == "finished" and r["exit_status"] == 0 for r in script.of("/runs/r-saved/result"))


def test_a_controller_replaced_by_one_from_before_the_cores_loses_no_heartbeat(tmp_path, caplog):
    loop, script, _, clock = make(tmp_path, cores=lambda: (12, 7.5))
    assert loop.step() == 5
    before_cores(script)
    with caplog.at_level(logging.WARNING, logger="vapula_runner"):
        for _ in range(3):
            clock.at += 5
            assert loop.step() == 5
    beats = script.of("/hosts/heartbeat")
    assert ["cores_in_use_elsewhere" in beat for beat in beats] == [True, True, False, False, False]
    assert all("busy" in beat and "slots" in beat for beat in beats)
    assert len(script.of("/hosts/register")) == 1
    assert len([line for line in caplog.messages if "refused a heartbeat that says how many cores" in line]) == 1
    # Offered again when the next try is due, and a controller that takes it is registered with again.
    script.answers["/hosts/register"] = (200, {"name": "testbox", "enabled": True, "heartbeat_seconds": 5})
    script.answers["/hosts/heartbeat"] = (200, {"stop": []})
    clock.at += control.RETRY_NEWER_SECONDS
    loop.step()
    assert said(script.of("/hosts/heartbeat")[-1]) == (12, 7.5)
    clock.at += 5
    loop.step()
    assert len(script.of("/hosts/register")) == 2 and said(script.of("/hosts/register")[-1]) == (12, 7.5)


def test_a_runner_that_measured_nothing_at_registration_still_finds_out_what_the_controller_takes(tmp_path):
    seen = [None, (12, 7.5), (12, 7.5), (12, 7.5)]
    loop, script, _, clock = make(tmp_path, cores=lambda: seen.pop(0))
    before_cores(script)
    assert loop.step() == 5
    assert len(script.of("/hosts/register")) == 1       # nothing to refuse: nothing was said
    for _ in range(3):
        clock.at += 5
        assert loop.step() == 5                         # no heartbeat is lost
    assert ["host_cores" in beat for beat in script.of("/hosts/heartbeat")] == [False, True, False, False, False]
