"""Launch-contract tests for disposable fleet containers."""

from __future__ import annotations

import os
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import isolation


class IsolationTests(unittest.TestCase):
    def test_worker_contract_exposes_only_candidate_and_loopback_api(self):
        with tempfile.TemporaryDirectory() as directory:
            args = isolation._hardening_args("fleet-worker-test", Path(directory), network="bridge", detached=True)
        self.assertIn("--cap-drop", args)
        self.assertIn("ALL", args)
        self.assertEqual(args[args.index("--user") + 1], "10001:1000")
        self.assertIn("no-new-privileges", args)
        self.assertIn("/home/openhands:rw,nosuid,nodev,size=1g,uid=10001,gid=10001,mode=700", args)
        self.assertIn("type=bind,src=", " ".join(args))
        self.assertIn("dst=/workspace", " ".join(args))
        self.assertNotIn("/projects", " ".join(args))
        self.assertNotIn(".claude", " ".join(args))
        self.assertNotIn(".codex", " ".join(args))

    @patch("fleet.isolation._run")
    @patch("fleet.isolation._request")
    @patch("fleet.isolation._endpoint", return_value="http://127.0.0.1:49123")
    def test_start_worker_uses_fresh_key_and_fixed_workspace(self, endpoint, request, run):
        run.return_value.stdout = "container-id\n"
        request.side_effect = [{}, {"id": "conversation-1"}, {}]
        with tempfile.TemporaryDirectory() as directory:
            worker = isolation.start_worker(directory, {"agent_settings": {"agent_kind": "openhands"}})
        launch = run.call_args.args[0]
        self.assertIn("--publish", launch)
        self.assertIn("127.0.0.1::8000", launch)
        self.assertEqual(run.call_args.kwargs["env"]["OH_SESSION_API_KEYS_0"], worker.key)
        self.assertEqual(run.call_args.kwargs["env"]["SESSION_API_KEY"], worker.key)
        self.assertNotIn(worker.key, " ".join(launch))
        self.assertNotIn("LOCAL_BACKEND_API_KEY", " ".join(launch))
        self.assertNotIn("--import-modules", " ".join(launch))
        self.assertNotIn("OH_EXTRA_PYTHON_PATH", " ".join(launch))
        self.assertEqual(worker.conversation, "conversation-1")
        created = request.call_args_list[1].args[4]
        self.assertEqual(created["workspace"]["working_dir"], "/workspace")

    @patch("fleet.isolation._run")
    @patch("fleet.isolation._request")
    @patch("fleet.isolation._endpoint", return_value="http://127.0.0.1:49123")
    def test_launch_sets_the_agent_server_session_key_to_the_handle_key(self, _endpoint, request, run):
        # The shell entrypoint bypasses the image's LOCAL_BACKEND_API_KEY
        # mapping; the agent server must receive the key under its own name
        # or it serves every API unauthenticated.
        request.side_effect = [{}, {"id": "conversation-1"}, {}]
        with tempfile.TemporaryDirectory() as directory:
            worker = isolation.start_worker(directory, {})
        launch = run.call_args.args[0]
        named = {launch[i + 1] for i, arg in enumerate(launch) if arg == "--env"}
        self.assertTrue({"OH_SESSION_API_KEYS_0", "SESSION_API_KEY"} <= named)
        env = run.call_args.kwargs["env"]
        self.assertEqual(env["OH_SESSION_API_KEYS_0"], worker.key)
        self.assertEqual(env["SESSION_API_KEY"], worker.key)
        self.assertTrue(worker.key)
        self.assertEqual({call.args[1] for call in request.call_args_list}, {worker.key})

    @patch("fleet.isolation._run")
    @patch("fleet.isolation._request")
    @patch("fleet.isolation._endpoint", return_value="http://127.0.0.1:49123")
    def test_start_worker_uses_the_isolated_worker_network(self, _endpoint, request, run):
        request.side_effect = [{}, {"id": "conversation-1"}, {}]
        with tempfile.TemporaryDirectory() as directory:
            isolation.start_worker(directory, {})
        launch = run.call_args.args[0]
        self.assertEqual(launch[launch.index("--network") + 1], isolation.WORKER_NETWORK)
        self.assertNotIn("bridge", launch)
        self.assertEqual(launch[launch.index("--publish") + 1], "127.0.0.1::8000")

    def test_worker_metadata_round_trips_each_attempt_conversation_key(self):
        worker = isolation.Worker("fleet-worker-1", "http://127.0.0.1:1234", "key", "conversation-1")
        values = isolation.metadata(worker, "ci_conversation_id")

        self.assertEqual(isolation.from_metadata(values, "ci_conversation_id"), worker)
        self.assertIsNone(isolation.from_metadata({}, "ci_conversation_id"))

    @patch("fleet.isolation.worker_status", return_value="finished")
    def test_terminal_status_normalizes_only_terminal_worker_states(self, status):
        worker = isolation.Worker("fleet-worker-1", "http://127.0.0.1:1234", "key", "conversation-1")
        self.assertEqual(isolation.terminal_status(worker), "FINISHED")
        status.return_value = "running"
        self.assertIsNone(isolation.terminal_status(worker))

    @patch("fleet.isolation.subprocess.run")
    @patch("fleet.isolation.worker_status", side_effect=OSError("connection refused"))
    def test_terminal_status_recovers_stopped_container_when_api_is_unreachable(self, _status, run):
        run.return_value.stdout = "exited\n"
        worker = isolation.Worker("fleet-worker-1", "http://127.0.0.1:1234", "key", "conversation-1")
        self.assertEqual(isolation.terminal_status(worker), "ERROR")
        self.assertEqual(run.call_args.args[0][:3], [isolation.DOCKER, "inspect", "--format"])

    @patch("fleet.isolation.subprocess.run")
    def test_verifier_is_networkless_and_receives_a_snapshot(self, run):
        def docker_result(args, **_kwargs):
            if len(args) > 1 and args[1] == "inspect":
                return subprocess.CompletedProcess(args, 1, "", "No such object")
            return subprocess.CompletedProcess(args, 0, "ok\n", "")
        run.side_effect = docker_result
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source"
            source.mkdir()
            (source / "proof.txt").write_text("candidate")
            passed, _ = isolation.verify(source, "test -f proof.txt")
        self.assertTrue(passed)
        launch = run.call_args_list[0].args[0]
        self.assertIn("--network", launch)
        self.assertEqual(launch[launch.index("--network") + 1], "none")
        self.assertIn("/home/openhands:rw,nosuid,nodev,size=1g,uid=10001,gid=10001,mode=700", launch)
        self.assertNotIn(str(source), " ".join(launch))

    @patch("fleet.isolation._run")
    def test_running_workers_lists_only_fleet_worker_names(self, run):
        run.return_value.stdout = "fleet-worker-0123456789abcdef\nfleet-worker-fedcba9876543210\n"
        self.assertEqual(isolation.running_workers(),
                         {"fleet-worker-0123456789abcdef", "fleet-worker-fedcba9876543210"})
        self.assertEqual(run.call_args.args[0],
                         ["ps", "--filter", "name=^fleet-worker-", "--format", "{{.Names}}"])

    @patch("fleet.isolation._run", side_effect=OSError("no docker"))
    def test_running_workers_is_empty_when_docker_fails(self, _run):
        with patch("builtins.print") as printed:
            self.assertEqual(isolation.running_workers(), set())
        self.assertEqual(len(printed.call_args_list), 1)

    @patch("fleet.isolation.subprocess.run")
    def test_container_state_tells_missing_from_docker_failure(self, run):
        run.return_value.returncode, run.return_value.stdout = 0, "exited\n"
        self.assertEqual(isolation.container_state("fleet-direct-1"), "exited")
        run.return_value.returncode, run.return_value.stderr = 1, "Error: No such object: fleet-direct-1"
        self.assertEqual(isolation.container_state("fleet-direct-1"), "")
        run.return_value.stderr = "Cannot connect to the Docker daemon"
        with self.assertRaises(RuntimeError):
            isolation.container_state("fleet-direct-1")

    @patch("fleet.isolation.subprocess.run")
    def test_stop_worker_removes_anonymous_volumes_with_the_container(self, run):
        run.side_effect = [subprocess.CompletedProcess([], 0, "", ""),
                           subprocess.CompletedProcess([], 1, "", "Error: No such object: c")]
        isolation.stop_worker("fleet-worker-1")
        self.assertEqual(run.call_args_list[0].args[0],
                         [isolation.DOCKER, "rm", "--force", "--volumes", "fleet-worker-1"])

    def test_stop_worker_removes_a_container_created_after_its_first_removal(self):
        # A `docker run` killed by its timeout can leave the daemon still
        # creating the container: the first `rm --force` finds nothing, then
        # the container appears. Removal must be retried, not just awaited.
        state = {"exists": False, "rm": 0}
        clock = iter(range(0, 1000))

        def docker(args, **_kwargs):
            if args[1] == "rm":
                state["rm"] += 1
                if state["rm"] == 1:
                    state["exists"] = True  # the in-flight create lands now
                    return subprocess.CompletedProcess(args, 1, "", "Error: No such container: c")
                state["exists"] = False
                return subprocess.CompletedProcess(args, 0, "c\n", "")
            if state["exists"]:
                return subprocess.CompletedProcess(args, 0, "[{}]", "")
            return subprocess.CompletedProcess(args, 1, "", "Error: No such object: c")

        with patch("fleet.isolation.subprocess.run", side_effect=docker), \
             patch("fleet.isolation.time.sleep"), \
             patch("fleet.isolation.time.monotonic", side_effect=lambda: next(clock) * 0.2):
            isolation.stop_worker("fleet-verifier-1")
        self.assertGreaterEqual(state["rm"], 2)
        self.assertFalse(state["exists"])

    def test_new_worker_names_match_the_broker_pattern(self):
        self.assertRegex(isolation.new_worker_name(), r"^fleet-worker-[0-9a-f]{16}$")

    @patch("fleet.isolation._request")
    @patch("fleet.isolation._endpoint", return_value="http://127.0.0.1:1")
    @patch("fleet.isolation._run")
    def test_start_worker_uses_the_given_name_and_environment(self, run, _endpoint, request):
        request.side_effect = [{}, {"id": "conv"}, {}]
        with tempfile.TemporaryDirectory() as directory:
            worker = isolation.start_worker(directory, {}, name="fleet-worker-0123456789abcdef",
                                            env={"ANTHROPIC_AUTH_TOKEN": "t"})
        args = run.call_args.args[0]
        self.assertEqual(worker.container, "fleet-worker-0123456789abcdef")
        self.assertEqual(args[args.index("--name") + 1], "fleet-worker-0123456789abcdef")
        self.assertEqual(args[args.index("ANTHROPIC_AUTH_TOKEN") - 1], "--env")
        self.assertLess(args.index("ANTHROPIC_AUTH_TOKEN"), args.index(isolation.IMAGE))
        self.assertEqual(run.call_args.kwargs["env"]["ANTHROPIC_AUTH_TOKEN"], "t")

    @patch("fleet.isolation.subprocess.run")
    def test_forwarded_values_reach_docker_through_its_environment_only(self, run):
        isolation._run(["run", *isolation.env_args({"SECRET": "s3cret"}), "image"], env={"SECRET": "s3cret"})
        argv, kwargs = run.call_args.args[0], run.call_args.kwargs
        self.assertEqual(argv, [isolation.DOCKER, "run", "--env", "SECRET", "image"])
        self.assertEqual(kwargs["env"]["SECRET"], "s3cret")
        self.assertEqual(kwargs["env"]["PATH"], os.environ["PATH"])
        isolation._run(["ps"])
        self.assertIsNone(run.call_args.kwargs["env"])


if __name__ == "__main__":
    unittest.main()
