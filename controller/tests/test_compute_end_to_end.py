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

import dataclasses
import json
import os
import signal
import sys
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "runner"))

from fleet import broker_client  # noqa: E402
from vapula import config, server  # noqa: E402
from vapula.config import ComputeConfig, ComputeRunner, Config, Contact  # noqa: E402
from vapula.store import Store  # noqa: E402
from vapula_runner import control as runner_control  # noqa: E402
from vapula_runner import execute as runner_execute  # noqa: E402
from vapula_runner import server as runner_server  # noqa: E402
from test_vapula_jobapi import client, sha  # noqa: E402
from test_vapula_run import IMAGE, ClientCase, _docker, _fake_docker_source, _image_present  # noqa: E402

API_TOKEN = "vap_end-to-end-job-token-never-printed"
RUNNER_TOKEN = "vaprun_end-to-end-runner-token-never-printed"
TICKET_SECRET = "e" * 64
BASE = "/api/v1/compute"


class EndToEnd(ClientCase):
    def setUp(self):
        super().setUp()
        no_broker = patch.object(broker_client, "SOCKET", self.tmp / "no-broker.sock")
        no_broker.start()
        self.addCleanup(no_broker.stop)
        caller = dataclasses.replace(client("laptop", API_TOKEN, may_run_compute=True),
                                     max_compute_runs=2, max_compute_cores=8, max_compute_runs_per_hour=50)
        cfg = Config((Contact("local", "Local", "local", None, ("direct",)),), (), config.hash_password("pw"), 2,
                     api_clients=(caller,),
                     compute=ComputeConfig(True, (ComputeRunner("testbox", sha(RUNNER_TOKEN), TICKET_SECRET),),
                                           (IMAGE,)))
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
        for secret in (API_TOKEN, RUNNER_TOKEN, TICKET_SECRET):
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

    def start_runner(self, docker):
        """The data port and its control loop, configured as a pool host's runner is."""
        settings = runner_server.Config(
            host="127.0.0.1", port=0, work_root=str(self.tmp / "work"), ticket_secret=TICKET_SECRET,
            images=[IMAGE], default_image=IMAGE, max_cpus=4, default_cpus=1, default_memory="512m",
            controller_url=self.url, runner_token=RUNNER_TOKEN, labels=["python", "linux"], controller_timeout=5)
        port = runner_server.DataServer(settings, docker=docker)
        thread = threading.Thread(target=port.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        loop = runner_control.Control(settings, port.service, runner_control.data_url(port.server_address),
                                      heartbeat=0.2)
        loop.start()

        def stop():
            port.shutdown()
            thread.join()
            port.close()
            loop.close()

        self.addCleanup(stop)
        host = self.until(lambda: [host for host in self.router("/pool")["hosts"] if host["live"]],
                          "the runner's registration")[0]
        self.assertEqual((host["name"], host["labels"], host["cores"], host["free_cores"]),
                         ("testbox", ["linux", "python"], 4, 4))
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
        done = self.run_cli("--requires", "gpu", "--wait", "0", "--", "true")
        self.assertEqual((done.returncode, done.stderr), (75, b"vapula run: no host free within 0 seconds\n"))
        self.assertEqual(len(port.service._records), 1)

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
