"""`vapula run` from end to end (vap-oq6f.8): client -> router -> runner -> result on the router.

Every part is the real one. The router is the controller's own app, with
compute on, served on 127.0.0.1. The runner is the data port of runner/ with
its control loop, registered with that router by a runner token. The client
is bin/vapula, run as a shell runs it, holding a job API token and nothing of
the runner's. Only `docker` is a stand-in (the runner tests' own), so this
needs no Docker; the last test does the same with real containers from
`run-python:local` (or $RUNNER_TEST_IMAGE) and is skipped where that image is
not present, as in runner/tests.

It lives with the controller's tests because it needs the controller. The
runner is loaded from runner/ in the same checkout, as test_compute_router.py
and test_vapula_run.py load it; the controller's deploy ships no tests.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import io
import json
import os
import signal
import sys
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "runner"))

from fleet import broker_client  # noqa: E402
from vapula import compute_admin, config, gitea, server  # noqa: E402
from vapula.config import ComputeConfig, ComputeRunner, Config, Contact  # noqa: E402
from vapula.store import Store  # noqa: E402
from vapula_runner import control as runner_control  # noqa: E402
from vapula_runner import execute as runner_execute  # noqa: E402
from vapula_runner import server as runner_server  # noqa: E402
from test_vapula_jobapi import client, sha  # noqa: E402
from test_vapula_run import IMAGE, ClientCase, _docker, _fake_docker_source, _image_present, git  # noqa: E402

API_TOKEN = "vap_end-to-end-job-token-never-printed"
RUNNER_TOKEN = "vaprun_end-to-end-runner-token-never-printed"
TICKET_SECRET = "e" * 64
OTHER_RUNNER_TOKEN = "vaprun_end-to-end-second-runner-never-printed"
OTHER_TICKET_SECRET = "f" * 64
RUNNERS = {"testbox": (RUNNER_TOKEN, TICKET_SECRET), "otherbox": (OTHER_RUNNER_TOKEN, OTHER_TICKET_SECRET)}
BASE = "/api/v1/compute"


class EndToEnd(ClientCase):
    def setUp(self):
        super().setUp()
        no_broker = patch.object(broker_client, "SOCKET", self.tmp / "no-broker.sock")
        no_broker.start()
        self.addCleanup(no_broker.stop)
        caller = dataclasses.replace(client("laptop", API_TOKEN, may_run_compute=True),
                                     max_compute_runs=4, max_compute_cores=8, max_compute_runs_per_hour=50)
        cfg = Config((Contact("local", "Local", "local", None, ("direct",)),), (), config.hash_password("pw"), 2,
                     api_clients=(caller,),
                     compute=ComputeConfig(True, tuple(ComputeRunner(name, sha(token), secret)
                                                       for name, (token, secret) in RUNNERS.items()), (IMAGE,)))
        engine = MagicMock()
        engine.running_count.return_value = 0
        self.app = server.App(cfg, Store(self.tmp / "m.db", compute=True), engine, wake=threading.Event(),
                              ui_dir=None)
        ready = []
        threading.Thread(target=server.serve, args=(self.app, "127.0.0.1", 0, ready.append), daemon=True).start()
        while not ready:
            time.sleep(0.01)
        self.addCleanup(ready[0].server_close)
        self.addCleanup(ready[0].shutdown)
        self.url = f"http://127.0.0.1:{ready[0].server_address[1]}"
        self.configure(ready[0].server_address[1], token=API_TOKEN)

    def check_nothing_secret(self, shown):
        for secret in (API_TOKEN, RUNNER_TOKEN, TICKET_SECRET, OTHER_RUNNER_TOKEN, OTHER_TICKET_SECRET):
            self.assertNotIn(secret.encode(), shown)

    def router(self, path):
        request = urllib.request.Request(self.url + BASE + path, headers={"Authorization": f"Bearer {API_TOKEN}"})
        with urllib.request.urlopen(request, timeout=10) as answer:
            return json.loads(answer.read())

    def until(self, found, what, seconds=20):
        deadline = time.monotonic() + seconds
        while True:
            value = found()
            if value:
                return value
            self.assertLess(time.monotonic(), deadline, f"{what} did not happen")
            time.sleep(0.05)

    def start_runner(self, docker, name="testbox", **changes):
        """The data port and its control loop, configured as pool host *name*'s runner is."""
        token, secret = RUNNERS[name]
        values = dict(
            host="127.0.0.1", port=0, work_root=str(self.tmp / f"work-{name}"), ticket_secret=secret,
            images=[IMAGE], default_image=IMAGE, max_cpus=4, default_cpus=1, default_memory="512m",
            controller_url=self.url, runner_token=token, labels=["python", "linux"], controller_timeout=5,
            # 0: whether a run keeps its build directories must not hang on how full this machine's
            # disk is (the CI runner has less free than the default floor of 10 GiB).
            prune_min_free_bytes=0)
        # The CPU pressure to report: a number, or a function that gives one. Never this machine's
        # own: a host above the router's threshold is given no run, and the machine the tests run
        # on may well be above it.
        pressure = changes.pop("pressure", 0.0)
        # The cores in use by other work, as cores.Elsewhere.sample gives them: (the host's cores,
        # how many are in use), or a function that gives that. Never this machine's own either:
        # by default the runner says nothing of them, which the router reads as every core idle.
        cores = changes.pop("cores", None)
        values.update(changes)
        settings = runner_server.Config(**values)
        port = runner_server.DataServer(settings, docker=docker)
        thread = threading.Thread(target=port.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        loop = runner_control.Control(settings, port.service, runner_control.data_url(port.server_address),
                                      heartbeat=0.2,
                                      pressure=pressure if callable(pressure) else lambda: pressure,
                                      cores=cores if callable(cores) else lambda: cores)
        loop.start()

        def stop():
            port.shutdown()
            thread.join()
            port.close()
            loop.close()

        self.addCleanup(stop)
        host = self.until(lambda: [host for host in self.router("/pool")["hosts"]
                                   if host["live"] and host["name"] == name], "the runner's registration")[0]
        # The cores it gives the pool, and what its runner takes: runs at once, and the size of one.
        self.assertEqual((host["labels"], host["cores"], host["free_cores"], host["max_runs"], host["max_run_cpus"],
                          host["max_run_memory_bytes"]),
                         (["linux", "python"], settings.pool_cores, settings.pool_cores, settings.max_runs,
                          settings.cpu_limit, 8 << 30))
        return port, loop

    def recorded(self, run_id, state):
        return self.until(lambda: (lambda run: run if run["state"] == state else None)(self.router(f"/runs/{run_id}")),
                          f"run {run_id} becoming {state} on the router")

    def fake_docker(self, mode, seconds=0):
        state = self.tmp / "docker-state"
        state.mkdir(exist_ok=True)
        script = self.tmp / "fake_docker.py"
        script.write_text(_fake_docker_source())
        env = patch.dict(os.environ, {"FAKE_DOCKER_STATE": str(state), "FAKE_DOCKER_MODE": mode,
                                      "FAKE_DOCKER_SECONDS": str(seconds)})
        env.start()
        self.addCleanup(env.stop)
        return [sys.executable, str(script)]

    def test_mcp_reference_runs_a_gitea_archive_and_reads_runner_output(self):
        commit = git(self.repo, "rev-parse", "HEAD").decode().strip()
        archive = git(self.repo, "archive", "--format=tar.gz", "--prefix=lab/", commit)
        self.write("sub/run.sh", "uncommitted change\n")
        bot_token = "gitea-fixture-bot"
        requested, release = threading.Event(), threading.Event()
        received = []

        class GiteaArchive(BaseHTTPRequestHandler):
            def do_GET(self):
                received.append((self.path, self.headers["Authorization"]))
                requested.set()
                release.wait(10)
                self.send_response(200)
                self.send_header("Content-Length", str(len(archive)))
                self.end_headers()
                self.wfile.write(archive)

        upstream = ThreadingHTTPServer(("127.0.0.1", 0), GiteaArchive)
        upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        upstream_thread.start()
        self.addCleanup(upstream.server_close)
        self.addCleanup(upstream_thread.join)
        self.addCleanup(upstream.shutdown)
        self.addCleanup(release.set)
        self.app.engine.git = gitea.Client(f"http://127.0.0.1:{upstream.server_port}", bot_token)
        port, _ = self.start_runner(self.fake_docker("exit:7"))

        def tool(name, **arguments):
            request = urllib.request.Request(self.url + "/mcp", headers={"Authorization": f"Bearer {API_TOKEN}",
                                                                        "Content-Type": "application/json"},
                                             data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                              "params": {"name": name, "arguments": arguments}}).encode())
            with urllib.request.urlopen(request, timeout=5) as response:
                reply = json.load(response)
            self.assertIn("result", reply, reply)
            self.assertFalse(reply["result"]["isError"], reply)
            return reply["result"]["structuredContent"]

        answer = tool("submit_run", repository="yalt/lab", commit=commit, command=["pytest", "-q"])
        run_id = answer["run_id"]
        self.assertEqual(answer, {"run_id": run_id})
        self.assertTrue(requested.wait(5))
        self.assertEqual(received, [(f"/api/v1/repos/yalt/lab/archive/{commit}.tar.gz", f"token {bot_token}")])
        self.assertEqual(tool("run_status", run_id=run_id)["state"], "running")
        self.assertFalse(port.service._records)
        release.set()
        self.recorded(run_id, "finished")
        status = tool("run_status", run_id=run_id)
        self.assertEqual((status["state"], status["exit_status"]), ("finished", 7))
        self.assertEqual(sorted(status["output_tail"].split()), ["err", "out"])
        record = port.service._records[run_id]
        self.assertEqual((record.client, record.request.workdir, record.request.command, record.request.detach),
                         ("laptop", "lab", ["pytest", "-q"], True))

    def test_a_run_goes_through_the_router_to_the_runner_and_its_result_is_recorded(self):
        port, loop = self.start_runner(self.fake_docker("exit:7"))
        self.write("untracked.txt", "new\n")
        done = self.run_cli("--requires", "python", "--cpus", "2", "--", "pytest", "-q", cwd=self.repo / "sub")
        self.assertEqual((done.returncode, done.stderr), (7, b""))
        self.assertEqual(sorted(done.stdout.split()), [b"err", b"out"])
        record, = port.service._records.values()
        # The runner ran what the client asked, for the client the router named in the ticket.
        self.assertEqual((record.client, record.request.workdir, record.request.command, record.request.cpus),
                         ("laptop", "sub", ["pytest", "-q"], 2))
        run = self.recorded(record.run_id, "finished")
        self.assertEqual((run["exit_status"], run["host"], run["failure_reason"]), (7, "testbox", ""))
        self.until(lambda: not loop.unreported() and self.router("/pool")["hosts"][0]["free_cores"] == 4,
                   "the run's cores being free again")
        # No host carries the label: the router says so within the wait, and the runner hears nothing.
        # No host carries the label: the router says so at once, whatever the wait, and the runner
        # hears nothing. The same for more cpus than the runner allows one run (max_cpus 4).
        began = time.monotonic()
        done = self.run_cli("--requires", "gpu", "--wait", "600", "--", "true")
        self.assertEqual((done.returncode, done.stderr), (75, b"vapula run: no pool host can take this run: no "
                                                              b"enabled pool host has the labels gpu\n"))
        done = self.run_cli("--requires", "python", "--cpus", "5", "--wait", "600", "--", "true")
        self.assertEqual(done.returncode, 75)
        self.assertIn(b"vapula run: no pool host can take this run: no enabled pool host with those labels takes a "
                      b"run of this size", done.stderr)
        self.assertLess(time.monotonic() - began, 60)
        self.assertEqual(len(port.service._records), 1)

    def test_the_next_run_of_a_tree_goes_to_the_host_that_kept_its_build_directories(self):
        """The runner names the slot, lists it in its heartbeats, and the router finds the same
        key for the next request of that tree: each part the real one (vap-oq6f.45)."""
        docker = self.fake_docker("exit:0")
        port, _ = self.start_runner(docker, pressure=5.0)
        other, _ = self.start_runner(docker, "otherbox", pressure=0.0)
        store = self.app.store
        self.assertTrue(all(host["warm_slots"] for host in store.compute_hosts()))
        self.write(".vapula/run.toml", '[warm]\npaths = ["obj"]\n')
        # By pressure the first run would go to otherbox; the client names testbox.
        done = self.run_cli("--requires", "python", "--host", "testbox", "--", "true")
        self.assertEqual(done.returncode, 0, done.stderr)
        first, = store.compute_runs()
        self.assertRegex(first["warm_key"], r"^[0-9a-f]{32}$")
        (volume, _), = port.service.slots._slots().items()
        self.assertTrue(volume.endswith("-" + first["warm_key"]), volume)       # one key on both sides
        self.until(lambda: store.compute_host("testbox")["slots"] == [{"key": first["warm_key"], "free": True}],
                   "the slot being listed as free in a heartbeat")
        self.assertEqual(store.compute_host("otherbox")["slots"], [])
        dry = self.run_cli("--requires", "python", "--dry-run", "--", "true")
        self.assertEqual(dry.stdout.decode().splitlines()[0],
                         "host: testbox (4 of 4 cores free, holds this tree's kept build directories)")
        # The next run of the tree follows its slot to the busier host, and starts warm there.
        done = self.run_cli("--requires", "python", "--", "true")
        self.assertEqual((done.returncode, done.stderr), (0, b""))
        self.assertEqual([run["host"] for run in store.compute_runs()], ["testbox", "testbox"])
        self.assertEqual(len(other.service._records), 0)
        # A run of another tree, and one without warm paths, go by pressure as before.
        self.write(".vapula/run.toml", "")
        done = self.run_cli("--requires", "python", "--", "true")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(store.compute_runs()[0]["host"], "otherbox")
        self.check_nothing_secret(done.stdout + done.stderr + dry.stdout + dry.stderr)

    def test_two_runners_of_one_run_each_take_two_runs_and_the_third_waits_and_is_told_no_host(self):
        """vap-oq6f.34. Each host has cores to spare and a runner that holds one run. The router
        counts the runs, so no run is sent to a runner that would answer 503."""
        docker = self.fake_docker("hang")
        ports = {name: self.start_runner(docker, name, max_runs=1, pool_cpus=8)[0] for name in RUNNERS}

        def executing():
            return {name: record for name, port in ports.items() for record in port.service._records.values()
                    if record.executed_at is not None}

        first = self.start_cli("--requires", "python", "--cpus", "1", "--", "sleep", "600")
        self.until(lambda: len(executing()) == 1, "the first run starting")
        second = self.start_cli("--requires", "python", "--cpus", "1", "--", "sleep", "600")
        records = self.until(lambda: len(executing()) == 2 and executing(), "the second run starting on the other host")
        pool = {host["name"]: (host["running"], host["max_runs"], host["free_cores"])
                for host in self.router("/pool")["hosts"]}
        self.assertEqual(pool, {"testbox": (1, 1, 7), "otherbox": (1, 1, 7)})
        # Seven cores free on each host, and no run slot: the third queues, and its wait ends.
        began = time.monotonic()
        done = self.run_cli("--requires", "python", "--cpus", "1", "--wait", "4", "--", "true")
        self.assertEqual((done.returncode, done.stdout), (75, b""), done.stderr)
        self.assertEqual(done.stderr, b"vapula run: waiting for a free host, up to 4 seconds (1 run queued, this one "
                                      b"among them)\nvapula run: no host free within 4 seconds\n")
        self.assertGreaterEqual(time.monotonic() - began, 4)
        third = self.router("/runs")["runs"][0]
        self.assertEqual((third["state"], third["failure_reason"], third["host"]), ("failed", "no host free", ""))
        self.assertGreaterEqual(third["finished_at"] - third["queued_at"], 3.9)
        # It reached neither runner: each still has its one run and was asked for nothing else.
        self.assertEqual({name: len(port.service._records) for name, port in ports.items()},
                         {"testbox": 1, "otherbox": 1})
        self.assertEqual({self.router(f"/runs/{record.run_id}")["host"] for record in records.values()},
                         set(RUNNERS))
        for process in (first, second):
            process.send_signal(signal.SIGINT)
        for process in (first, second):
            self.assertEqual(process.wait(15), 130)
        for record in records.values():
            self.assertTrue(record.done.wait(30), "the run did not end on its runner")
            self.recorded(record.run_id, "cancelled")
        self.until(lambda: all(host["running"] == 0 for host in self.router("/pool")["hosts"]),
                   "both run slots being free again")

    def test_ctrl_c_ends_the_run_on_the_runner_and_on_the_router(self):
        port, loop = self.start_runner(self.fake_docker("hang"))
        process = self.start_cli("--requires", "python", "--", "sleep", "600")
        record = self.until(lambda: [record for record in port.service._records.values()
                                     if record.executed_at is not None], "the run starting")[0]
        self.assertEqual(self.router("/pool")["hosts"][0]["free_cores"], 0)      # 4 cores: the client's default
        process.send_signal(signal.SIGINT)
        self.assertEqual(process.wait(15), 130)
        process.stdout.close()
        self.assertRegex(process.stderr.read().decode(),
                         rf"^vapula run: interrupted; stopping run {record.run_id} on testbox\n$")
        process.stderr.close()
        self.assertTrue(record.done.wait(30), "the run did not end on the runner")
        run = self.recorded(record.run_id, "cancelled")
        self.assertEqual(run["host"], "testbox")
        self.until(lambda: self.router("/pool")["hosts"][0]["free_cores"] == 4, "the run's cores being free again")

    def pool(self):
        return {host["name"]: host for host in self.router("/pool")["hosts"]}

    def test_a_host_whose_lock_file_is_held_is_given_no_run_until_it_is_released(self):
        """vap-oq6f.54, each part the real one: the runner tests the lock file its configuration
        names, says so in its heartbeat, and the router sends the run to the other host."""
        lock = self.tmp / "other-work.lock"
        lock.write_text("")
        docker = self.fake_docker("exit:0")
        port, _ = self.start_runner(docker, pressure=0.0, busy_locks=[str(lock), str(self.tmp / "no-such-lock")])
        other, _ = self.start_runner(docker, "otherbox", pressure=9.0)
        self.assertEqual((self.pool()["testbox"]["busy"], self.pool()["testbox"]["busy_reason"]), (False, ""))
        with open(lock) as held:
            fcntl.flock(held, fcntl.LOCK_EX)        # as the other work's own tools take it
            self.until(lambda: self.pool()["testbox"]["busy"], "the host saying it is busy")
            self.assertIn(str(lock), self.pool()["testbox"]["busy_reason"])
            dry = self.run_cli("--requires", "python", "--dry-run", "--", "true")
            self.assertEqual(dry.stdout.decode().splitlines()[0], "host: otherbox (4 of 4 cores free)")
            done = self.run_cli("--requires", "python", "--", "true")
            self.assertEqual((done.returncode, done.stderr), (0, b""))
            self.assertEqual((len(port.service._records), len(other.service._records)), (0, 1))
            # Named outright, the busy host is waited for and not used.
            done = self.run_cli("--requires", "python", "--host", "testbox", "--wait", "1", "--", "true")
            self.assertEqual(done.returncode, 75, done.stderr)
            self.assertIn(b"no host free within 1 seconds", done.stderr)
            self.assertEqual(len(port.service._records), 0)
        self.until(lambda: not self.pool()["testbox"]["busy"], "the host saying it is no longer busy")
        done = self.run_cli("--requires", "python", "--", "true")
        self.assertEqual((done.returncode, done.stderr), (0, b""))
        self.assertEqual((len(port.service._records), len(other.service._records)), (1, 1))
        self.check_nothing_secret(done.stdout + done.stderr + dry.stdout + dry.stderr)

    def test_a_run_that_reaches_a_host_just_after_its_lock_was_taken_goes_to_another_host(self):
        """The router chose the host on a heartbeat from before the lock was held. The runner
        refuses the run at its data port and tells the router at once; the client gives the run
        back and is given the other host."""
        lock = self.tmp / "other-work.lock"
        lock.write_text("")
        docker = self.fake_docker("exit:0")
        port, _ = self.start_runner(docker, pressure=0.0, busy_locks=[str(lock)])
        other, _ = self.start_runner(docker, "otherbox", pressure=9.0)
        held = open(lock)
        self.addCleanup(held.close)
        refuse = port.service.refuse_if_busy

        def taken_just_now():
            fcntl.flock(held, fcntl.LOCK_EX)
            refuse()

        port.service.refuse_if_busy = taken_just_now
        done = self.run_cli("--requires", "python", "--wait", "60", "--", "true")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(b"vapula run: testbox is busy with other work and took no run", done.stderr)
        self.assertEqual((len(port.service._records), len(other.service._records)), (0, 1))
        newest, first = self.router("/runs")["runs"]
        self.assertEqual((newest["host"], first["host"], first["stop_requested"] or first["state"] == "cancelled"),
                         ("otherbox", "testbox", True))
        self.recorded(newest["id"], "finished")
        self.recorded(first["id"], "cancelled")         # the run given back ends at the host's next heartbeat
        self.assertTrue(self.pool()["testbox"]["busy"])
        self.assertFalse(list((self.tmp / "work-testbox").glob("vrun-*")))
        self.check_nothing_secret(done.stdout + done.stderr)

    def test_the_owner_disables_a_host_in_the_services_database_and_enables_it_again(self):
        """vap-oq6f.31: python3 -m vapula.compute_admin, on the database the running service reads."""
        docker = self.fake_docker("exit:0")
        port, _ = self.start_runner(docker, pressure=0.0)
        other, _ = self.start_runner(docker, "otherbox", pressure=9.0)
        settings = self.tmp / "config.json"
        settings.write_text(json.dumps({"compute": {"enabled": True, "runners": [{"name": name} for name in RUNNERS]}}))

        def admin(*arguments):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                compute_admin.main(list(arguments), config_path=settings, db_path=self.tmp / "m.db")
            return out.getvalue()

        self.assertIn("testbox is disabled (benchmark week)", admin("disable", "testbox", "--reason", "benchmark week"))
        host = self.pool()["testbox"]
        self.assertEqual((host["enabled"], host["disabled_reason"], host["live"]), (False, "benchmark week", True))
        self.assertRegex(admin("list"), r"testbox +disabled +0 +0 +- +benchmark week")
        done = self.run_cli("--requires", "python", "--", "true")
        self.assertEqual((done.returncode, done.stderr), (0, b""))
        self.assertEqual((len(port.service._records), len(other.service._records)), (0, 1))
        done = self.run_cli("--requires", "python", "--host", "testbox", "--wait", "30", "--", "true")
        self.assertEqual((done.returncode, done.stderr),
                         (75, b"vapula run: no pool host can take this run: testbox is not an enabled pool host\n"))
        admin("enable", "testbox")
        self.assertEqual((self.pool()["testbox"]["enabled"], self.pool()["testbox"]["disabled_reason"]), (True, ""))
        done = self.run_cli("--requires", "python", "--", "true")
        self.assertEqual((done.returncode, done.stderr), (0, b""))
        self.assertEqual((len(port.service._records), len(other.service._records)), (1, 1))

    def test_a_run_waits_while_every_host_is_above_the_pressure_threshold(self):
        """vap-oq6f.32: neither host is full, both are short of CPU; the run starts on neither."""
        docker = self.fake_docker("exit:0")
        said = {"testbox": 35.0, "otherbox": 60.0}
        ports = {name: self.start_runner(docker, name, pressure=lambda name=name: said[name])[0] for name in RUNNERS}
        self.until(lambda: all(host["over_pressure"] for host in self.pool().values()), "both hosts reading as loaded")
        done = self.run_cli("--requires", "python", "--wait", "2", "--", "true")
        self.assertEqual(done.returncode, 75, done.stderr)
        self.assertIn(b"vapula run: no host free within 2 seconds\n", done.stderr)
        self.assertEqual([len(port.service._records) for port in ports.values()], [0, 0])
        dry = self.run_cli("--requires", "python", "--dry-run", "--", "true")
        self.assertEqual(dry.stdout.decode().splitlines()[0], "host: none free now (0 queued)")
        # One host calms down: the run goes there, and never to the one still above the threshold.
        said["otherbox"] = 12.0
        self.until(lambda: not self.pool()["otherbox"]["over_pressure"], "otherbox reading as calm")
        done = self.run_cli("--requires", "python", "--", "true")
        self.assertEqual((done.returncode, done.stderr), (0, b""))
        self.assertEqual({name: len(port.service._records) for name, port in ports.items()},
                         {"testbox": 0, "otherbox": 1})
        # Named outright, the loaded host takes the run: that is how one is looked into.
        done = self.run_cli("--requires", "python", "--host", "testbox", "--", "true")
        self.assertEqual((done.returncode, len(ports["testbox"].service._records)), (0, 1), done.stderr)

    def test_a_run_waits_while_other_work_uses_the_cores_of_every_host(self):
        """vap-oq6f.58: neither host is full or short of CPU by its pressure; their cores are in
        use by work the runner did not start, and the run starts on top of neither."""
        docker = self.fake_docker("exit:0")
        said = {"testbox": (12, 9.6), "otherbox": (16, 14.0)}
        ports = {name: self.start_runner(docker, name, pressure=0.45, cores=lambda name=name: said[name])[0]
                 for name in RUNNERS}
        self.until(lambda: all(host["idle_cores"] is not None for host in self.pool().values()),
                   "both hosts saying how many cores are idle")
        pool = self.pool()
        self.assertEqual({name: (host["host_cores"], host["cores_in_use_elsewhere"], host["idle_cores"],
                                 host["over_pressure"]) for name, host in pool.items()},
                         {"testbox": (12, 9.6, 2.4, False), "otherbox": (16, 14.0, 2.0, False)})
        done = self.run_cli("--requires", "python", "--cpus", "3", "--wait", "2", "--", "true")
        self.assertEqual(done.returncode, 75, done.stderr)
        self.assertIn(b"vapula run: no host free within 2 seconds\n", done.stderr)
        self.assertEqual([len(port.service._records) for port in ports.values()], [0, 0])
        dry = self.run_cli("--requires", "python", "--cpus", "3", "--dry-run", "--", "true")
        self.assertEqual(dry.stdout.decode().splitlines()[:3], [
            "host: none free now (0 queued)",
            "passed over: otherbox (14 of 16 cores are in use by other work, 2 idle)",
            "passed over: testbox (9.6 of 12 cores are in use by other work, 2.4 idle)"])
        # Named outright the host is still not disturbed: a pin obeys this, unlike the pressure threshold.
        done = self.run_cli("--requires", "python", "--cpus", "3", "--host", "testbox", "--wait", "1", "--", "true")
        self.assertEqual((done.returncode, len(ports["testbox"].service._records)), (75, 0), done.stderr)
        # A run that fits in what is idle goes to the host with room for it.
        done = self.run_cli("--requires", "python", "--cpus", "2", "--host", "testbox", "--", "true")
        self.assertEqual((done.returncode, done.stderr), (0, b""))
        # The other work on otherbox ends: the run goes there, and never to the host still in use.
        said["otherbox"] = (16, 0.2)
        self.until(lambda: self.pool()["otherbox"]["idle_cores"] > 10, "otherbox reading as idle")
        done = self.run_cli("--requires", "python", "--cpus", "3", "--", "true")
        self.assertEqual((done.returncode, done.stderr), (0, b""))
        self.assertEqual({name: len(port.service._records) for name, port in ports.items()},
                         {"testbox": 1, "otherbox": 1})
        self.until(lambda: not self.pool()["testbox"]["running"], "the run on testbox to be reported as ended")
        settings = self.tmp / "config.json"
        settings.write_text(json.dumps({"compute": {"enabled": True, "runners": [{"name": name} for name in RUNNERS]}}))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            compute_admin.main(["list"], config_path=settings, db_path=self.tmp / "m.db")
        self.assertRegex(out.getvalue(), r"testbox +open +0 +0\.45 +2\.4/12 +9\.6 of 12 cores are in use by other work")

    def short_tickets(self, seconds):
        """Tickets that last *seconds*, not five minutes, and every fresh one the router then signs."""
        router = self.app.compute_router
        router.ticket_lifetime = seconds
        signed, reissue = [], router.reissue

        def noted(caller, run_id):
            answer = reissue(caller, run_id)
            signed.append((run_id, time.time(), answer["ticket_expires"]))
            return answer

        router.reissue = noted
        return signed

    def test_a_run_that_outlives_its_ticket_has_its_outputs_fetched_with_a_fresh_one(self):
        signed = self.short_tickets(4)
        port, loop = self.start_runner(self.fake_docker("exit:0", seconds=5))
        self.write(".vapula/run.toml", 'requires = ["python"]\ncpus = 1\n[outputs]\npaths = ["sub/**"]\n')
        process = self.start_cli("--", "make")
        record = self.until(lambda: [record for record in port.service._records.values()
                                     if record.executed_at is not None], "the run starting")[0]
        began = time.time()
        # The stand-in runs nothing, so the output is the snapshot's own file: changed here
        # meanwhile, it reads as it was sent once the outputs have been copied back.
        self.write("sub/run.sh", "changed while the run went on\n")
        self.assertEqual(process.wait(40), 0)
        self.assertEqual((process.stderr.read(), sorted(process.stdout.read().split())), (b"", [b"err", b"out"]))
        self.assertEqual((self.repo / "sub" / "run.sh").read_text(), "echo run\n")
        # One fresh ticket, asked for when the first was over, and the runner took it.
        (run_id, at, expires), = signed
        self.assertEqual(run_id, record.run_id)
        first_expired = int(self.app.store.compute_run(run_id)["started_at"]) + 4
        self.assertGreaterEqual(at, first_expired - 2)       # the client's margin
        self.assertGreaterEqual(time.time(), first_expired)
        self.assertGreater(at - began, 3)
        self.assertEqual(expires - int(at), 4)
        self.assertIsNone(record.outputs.path)               # fetched whole, so the runner let them go
        run = self.recorded(run_id, "finished")
        self.assertEqual((run["exit_status"], run["host"]), (0, "testbox"))

    @unittest.skipUnless(_image_present(), f"run image {IMAGE} is not present locally")
    def test_a_real_container_that_outlives_its_ticket_has_its_outputs_fetched(self):
        before = _docker("ps", "--all", "--quiet", "--filter", "label=vapula.runner=1").split()
        signed = self.short_tickets(4)
        port, loop = self.start_runner(runner_execute.DOCKER)
        self.write(".vapula/run.toml", f'image = "{IMAGE}"\nrequires = ["python"]\ncpus = 1\ntimeout = 60\n'
                                       'network = "none"\n[outputs]\npaths = ["out/**"]\n')
        done = self.run_cli("--", "sh", "-c", "sleep 6; mkdir out; echo result > out/r.txt", timeout=120)
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, b"", b""))
        self.assertEqual((self.repo / "out" / "r.txt").read_text(), "result\n")
        self.assertEqual(len(signed), 1)
        self.recorded(signed[0][0], "finished")
        self.assertEqual(_docker("ps", "--all", "--quiet", "--filter", "label=vapula.runner=1").split(), before)

    @unittest.skipUnless(_image_present(), f"run image {IMAGE} is not present locally")
    def test_the_same_with_a_real_container(self):
        before = _docker("ps", "--all", "--quiet", "--filter", "label=vapula.runner=1").split()
        port, loop = self.start_runner(runner_execute.DOCKER)
        self.write(".vapula/run.toml", f'image = "{IMAGE}"\nrequires = ["python"]\ncpus = 1\ntimeout = 60\n'
                                       'network = "none"\n[outputs]\npaths = ["out/**"]\n')
        self.write("tracked.txt", "an uncommitted change\n")
        done = self.run_cli("--", "sh", "-c", "cat tracked.txt; mkdir out; echo result > out/r.txt; exit 5",
                            timeout=120)
        self.assertEqual((done.returncode, done.stdout, done.stderr), (5, b"an uncommitted change\n", b""))
        self.assertEqual((self.repo / "out" / "r.txt").read_text(), "result\n")
        record, = port.service._records.values()
        run = self.recorded(record.run_id, "finished")
        self.assertEqual((run["exit_status"], run["host"]), (5, "testbox"))
        self.assertEqual(_docker("ps", "--all", "--quiet", "--filter", "label=vapula.runner=1").split(), before)


if __name__ == "__main__":
    unittest.main()
