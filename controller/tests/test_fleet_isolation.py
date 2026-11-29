"""Launch-contract tests for disposable fleet containers."""

from __future__ import annotations

import json
import os
import shutil
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import eol, isolation, project


class IsolationTests(unittest.TestCase):
    def test_worker_contract_exposes_only_candidate_and_loopback_api(self):
        with tempfile.TemporaryDirectory() as directory:
            args = isolation._hardening_args("fleet-worker-test", Path(directory), network="bridge", detached=True)
        self.assertIn("--cap-drop", args)
        self.assertIn("ALL", args)
        self.assertEqual(args[args.index("--user") + 1], "10001:1000")
        self.assertIn("no-new-privileges", args)
        self.assertIn("/home/worker:rw,nosuid,nodev,size=1g,uid=10001,gid=10001,mode=700", args)
        self.assertIn("type=bind,src=", " ".join(args))
        self.assertIn("dst=/workspace", " ".join(args))
        self.assertNotIn("/projects", " ".join(args))
        self.assertNotIn(".claude", " ".join(args))
        self.assertNotIn(".codex", " ".join(args))

    def test_the_worker_home_is_the_images_home_and_the_old_name_links_to_it(self):
        # Every path the controller puts in a worker's home follows WORKER_HOME,
        # and the image's user lives there. Workers an older controller still
        # launches mount their tmpfs and skills at /home/openhands, which links here.
        from fleet import claude_worker
        dockerfile = (Path(__file__).resolve().parents[1] / "worker-image/Dockerfile").read_text()
        self.assertEqual(isolation.WORKER_HOME, "/home/worker")
        self.assertIn(f"--home-dir {isolation.WORKER_HOME} ", dockerfile)
        self.assertIn("ln -s worker /home/openhands", dockerfile)
        self.assertIn("USER worker\n", dockerfile)
        self.assertTrue(isolation.OPENCODE_SKILLS_MOUNT.startswith(isolation.WORKER_HOME + "/"))
        self.assertTrue(claude_worker.MCP_FILE.startswith(isolation.WORKER_HOME + "/"))
        strict = (Path(__file__).resolve().parents[2] / "adapters/opencode-vapula/strict-image.Dockerfile").read_text()
        self.assertIn(f"ENV HOME={isolation.WORKER_HOME}\n", strict)

    def test_every_container_launch_forbids_core_dumps(self):
        # A crashing browser once dumped a 167 MB core into /workspace and the
        # fleet published it as the bead's change; workers must not dump core.
        with tempfile.TemporaryDirectory() as directory:
            for options in ({"detached": True}, {"detached": False}, {"detached": True, "create": True}):
                args = isolation._hardening_args("fleet-worker-test", Path(directory), network="none", **options)
                with self.subTest(**options):
                    self.assertEqual(args[args.index("--ulimit") + 1], "core=0")

    def test_worker_metadata_round_trips_each_attempt_conversation_key(self):
        worker = isolation.Worker("fleet-worker-1", "http://127.0.0.1:1234", "key", "conversation-1")
        values = isolation.metadata(worker, "ci_conversation_id")

        self.assertEqual(isolation.from_metadata(values, "ci_conversation_id"), worker)
        self.assertIsNone(isolation.from_metadata({}, "ci_conversation_id"))

    def test_legacy_metadata_without_a_runtime_reads_as_an_errored_worker(self):
        # Beads written while workers ran openhands-agent-server carry no
        # worker_runtime. Nothing can read such a worker any more, so its
        # status is ERROR and the controller stops and reconciles it.
        values = {"worker_container": "fleet-worker-1", "worker_endpoint": "http://127.0.0.1:1234",
                  "worker_key": "key", "conversation_id": "conversation-1"}
        worker = isolation.from_metadata(values, "conversation_id")
        self.assertEqual(worker.runtime, isolation.LEGACY)
        with patch("fleet.isolation.subprocess.run", side_effect=AssertionError("no API or docker call")):
            self.assertEqual(isolation.terminal_status(worker), "ERROR")
        self.assertNotIn("worker_runtime", isolation.metadata(worker, "conversation_id"))

    def test_an_unknown_runtime_reads_as_an_errored_worker(self):
        worker = isolation.Worker("fleet-worker-1", "e", "k", "c", "something-new")
        self.assertEqual(isolation.terminal_status(worker), "ERROR")

    def test_terminal_status_reads_each_runtime_through_its_own_module(self):
        with patch("fleet.opencode_worker.terminal_status", return_value=None) as opencode, \
                patch("fleet.claude_worker.terminal_status", return_value="FINISHED") as claude:
            self.assertIsNone(isolation.terminal_status(
                isolation.Worker("w", "e", "k", "c", isolation.OPENCODE)))
            self.assertEqual(isolation.terminal_status(
                isolation.Worker("w", "docker:logs", "none", "c", isolation.CLAUDE_CODE)), "FINISHED")
        opencode.assert_called_once()
        claude.assert_called_once()

    def test_runtime_metadata_round_trips(self):
        worker = isolation.Worker("fleet-worker-1", "http://127.0.0.1:1", "key", "s", isolation.OPENCODE)
        values = isolation.metadata(worker, "conversation_id")
        self.assertEqual(values["worker_runtime"], isolation.OPENCODE)
        self.assertEqual(isolation.from_metadata(values, "conversation_id"), worker)

    def test_the_default_image_is_the_one_deploy_builds(self):
        source = (Path(__file__).resolve().parents[1] / "fleet" / "isolation.py").read_text()
        self.assertIn('os.environ.get("FLEET_AGENT_IMAGE", "fleet-worker:latest")', source)
        self.assertIn("docker build -q -t fleet-worker:latest",
                      (Path(__file__).resolve().parents[1] / "deploy.sh").read_text())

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
        self.assertIn("/home/worker:rw,nosuid,nodev,size=1g,uid=10001,gid=10001,mode=700", launch)
        self.assertNotIn(str(source), " ".join(launch))

    @patch("fleet.isolation.subprocess.run")
    def test_verifier_preserves_submitted_go_vendor_tree(self, run):
        def docker_result(args, **_kwargs):
            if len(args) > 1 and args[1] == "inspect":
                return subprocess.CompletedProcess(args, 1, "", "No such object")
            return subprocess.CompletedProcess(args, 0, "ok\n", "")
        run.side_effect = docker_result
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source"
            (source / "vendor").mkdir(parents=True)
            (source / "vendor" / "modules.txt").write_text("submitted vendor tree")
            (source / "go.mod").write_text("module example.test/pilot\ngo 1.20\n")
            passed, _ = isolation.verify(source, "go test -mod=vendor ./...")
        self.assertTrue(passed)
        self.assertFalse(any("go mod vendor" in str(c.args[0]) for c in run.call_args_list))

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
    def test_container_states_lists_every_container_in_one_call(self, run):
        run.return_value.returncode, run.return_value.stdout = 0, "fleet-direct-1\texited\nother\trunning\n"
        self.assertEqual(isolation.container_states(["fleet-direct-1", "fleet-direct-2"]),
                         {"fleet-direct-1": "exited", "fleet-direct-2": ""})
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0][1:3], ["ps", "-a"])
        run.return_value.returncode, run.return_value.stderr = 1, "Cannot connect to the Docker daemon"
        with self.assertRaises(RuntimeError):
            isolation.container_states(["fleet-direct-1"])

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

    def _snapshot_verify(self, docker, command="true", **kwargs):
        with patch("fleet.isolation.subprocess.run", side_effect=docker) as run, \
             patch("fleet.isolation.time.sleep"), \
             tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source"
            source.mkdir()
            result = isolation.verify(source, command, **kwargs)
        return result, [c.args[0] for c in run.call_args_list]

    def test_verifier_is_created_by_name_before_it_runs(self):
        # `docker run` killed by a timeout could leave the daemon still
        # creating the container, past any removal (vap-2hp). Creating first
        # means the name exists before anything can time out.
        def docker(args, **kwargs):
            if args[1] == "inspect":
                return subprocess.CompletedProcess(args, 1, "", "No such object")
            return subprocess.CompletedProcess(args, 0, "ok\n", "")
        (passed, _), calls = self._snapshot_verify(docker)
        self.assertTrue(passed)
        self.assertEqual(calls[0][1], "create")
        self.assertNotIn("--rm", calls[0])
        name = calls[0][calls[0].index("--name") + 1]
        self.assertEqual(calls[1][1:], ["start", "--attach", name])
        self.assertIn([isolation.DOCKER, "rm", "--force", "--volumes", name], calls)

    def test_a_timed_out_verifier_is_removed_after_it_was_created(self):
        state = {"exists": False}

        def docker(args, **kwargs):
            if args[1] == "create":
                state["exists"] = True
                return subprocess.CompletedProcess(args, 0, "id\n", "")
            if args[1] == "start":
                raise subprocess.TimeoutExpired(args, kwargs["timeout"], output="partial", stderr="")
            if args[1] == "rm":
                state["exists"] = False
                return subprocess.CompletedProcess(args, 0, "", "")
            if args[1] == "inspect" and state["exists"]:
                return subprocess.CompletedProcess(args, 0, "[{}]", "")
            return subprocess.CompletedProcess(args, 1, "", "No such object")
        (passed, detail), _ = self._snapshot_verify(docker, "sleep 30", timeout_seconds=7)
        self.assertFalse(passed)
        self.assertIn("timed out after 7s", detail)
        self.assertFalse(state["exists"])

    def test_timed_out_verifier_handles_byte_output(self):
        def docker(args, **kwargs):
            if args[1] == "start":
                raise subprocess.TimeoutExpired(args, kwargs["timeout"], output=b"partial bytes",
                                                stderr=b"more bytes")
            if args[1] == "inspect":
                return subprocess.CompletedProcess(args, 1, "", "No such object")
            return subprocess.CompletedProcess(args, 0, "", "")
        (passed, detail), _ = self._snapshot_verify(docker, "sleep 30", timeout_seconds=7)
        self.assertFalse(passed)
        self.assertIn("partial bytes", detail)
        self.assertIn("more bytes", detail)

    def test_a_deadline_inside_the_removal_still_removes_the_verifier(self):
        """vap-rufq: the scanner's ScanTimeout is a BaseException that can land
        in the finally's own removal; the verifier must not be stranded."""
        class Deadline(BaseException):
            pass

        state = {"exists": False, "rms": 0}

        def docker(args, **kwargs):
            if args[1] == "create":
                state["exists"] = True
                return subprocess.CompletedProcess(args, 0, "id\n", "")
            if args[1] == "start":
                return subprocess.CompletedProcess(args, 0, "ok", "")
            if args[1] == "rm":
                state["rms"] += 1
                if state["rms"] == 1:
                    raise Deadline("scan deadline")
                state["exists"] = False
                return subprocess.CompletedProcess(args, 0, "", "")
            if args[1] == "inspect" and state["exists"]:
                return subprocess.CompletedProcess(args, 0, "[{}]", "")
            return subprocess.CompletedProcess(args, 1, "", "No such object")
        with self.assertRaises(Deadline), \
                patch("fleet.isolation.subprocess.run", side_effect=docker) as run, \
                patch("fleet.isolation.time.sleep"), \
                tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source"
            source.mkdir()
            isolation.verify(source, "true")
        self.assertFalse(state["exists"])
        expected = ["chown", "-h"] if os.geteuid() == 0 else ["sudo", "chown"]
        self.assertEqual(run.call_args_list[-1].args[0][:2], expected)

    def test_a_create_that_times_out_waits_for_the_late_container_then_removes_it(self):
        state = {"exists": False, "inspects": 0}

        def docker(args, **kwargs):
            if args[1] == "create":
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            if args[1] == "start":
                self.fail("a container that was never confirmed created is not started")
            if args[1] == "rm":
                state["exists"] = False
                return subprocess.CompletedProcess(args, 0, "", "")
            if args[1] == "inspect":
                state["inspects"] += 1
                if state["inspects"] == 2:
                    state["exists"] = True  # the daemon finishes the create
                if state["exists"]:
                    return subprocess.CompletedProcess(args, 0, "[{}]", "")
            return subprocess.CompletedProcess(args, 1, "", "No such object")
        (passed, detail), calls = self._snapshot_verify(docker)
        self.assertFalse(passed)
        self.assertIn("could not be created", detail)
        self.assertFalse(state["exists"])
        self.assertTrue(any(c[1] == "rm" for c in calls))

    @patch("fleet.isolation.stop_worker")
    @patch("fleet.isolation._run")
    def test_only_old_verifier_and_go_vendor_containers_are_reaped(self, run, stop):
        # A verify run is capped at VERIFY_TIMEOUT_RANGE's 3600 s, so a verifier or Go
        # vendoring container older than STALE_VERIFIER_SECONDS (7200 s) is hung even
        # if Docker still reports it running. Workers are never reaped here.
        self.assertGreater(isolation.STALE_VERIFIER_SECONDS, project.VERIFY_TIMEOUT_RANGE[1])
        run.return_value.stdout = (
            "fleet-verifier-00000000000000aa\t2026-10-04 08:00:00 +0000 UTC\n"
            "fleet-verifier-00000000000000bb\t2026-10-04 09:59:00 +0000 UTC\n"
            "fleet-go-vendor-00000000000000ee\t2026-10-04 07:00:00 +0000 UTC\n"
            "fleet-py-prefetch-00000000000011\t2026-10-04 07:00:00 +0000 UTC\n"
            "fleet-py-prefetch-00000000000022\t2026-10-04 09:59:00 +0000 UTC\n"
            "fleet-py-probe-0000000000000033\t2026-10-04 07:00:00 +0000 UTC\n"
            "fleet-live-check-0000000000000ff\t2026-10-04 07:00:00 +0000 UTC\n"
            "fleet-worker-00000000000000cc\t2026-10-01 00:00:00 +0000 UTC\n"
            "fleet-verifier-00000000000000dd\tgarbage\n")
        now = isolation._docker_created_at("2026-10-04 10:00:00 +0000 UTC")
        with patch("fleet.isolation.time.time", return_value=now):
            removed = isolation.reap_stale_verifiers()
        self.assertEqual(removed, ["fleet-verifier-00000000000000aa", "fleet-go-vendor-00000000000000ee",
                                   "fleet-py-prefetch-00000000000011", "fleet-py-probe-0000000000000033",
                                   "fleet-live-check-0000000000000ff"])
        self.assertEqual([c.args[0] for c in stop.call_args_list], removed)
        argv = run.call_args.args[0]
        self.assertIn("--all", argv)
        for status in ("created", "exited", "running"):
            self.assertIn(f"status={status}", argv)

    @patch("fleet.isolation.stop_worker")
    @patch("fleet.isolation._run", side_effect=OSError("no docker"))
    def test_a_docker_failure_reaps_no_verifier(self, _run, stop):
        with patch("builtins.print"):
            self.assertEqual(isolation.reap_stale_verifiers(), [])
        stop.assert_not_called()

    def test_new_worker_names_match_the_broker_pattern(self):
        self.assertRegex(isolation.new_worker_name(), r"^fleet-worker-[0-9a-f]{16}$")

    @patch("fleet.isolation.subprocess.run")
    def test_forwarded_values_reach_docker_through_its_environment_only(self, run):
        isolation._run(["run", *isolation.env_args({"SECRET": "s3cret"}), "image"], env={"SECRET": "s3cret"})
        argv, kwargs = run.call_args.args[0], run.call_args.kwargs
        self.assertEqual(argv, [isolation.DOCKER, "run", "--env", "SECRET", "image"])
        self.assertEqual(kwargs["env"]["SECRET"], "s3cret")
        self.assertEqual(kwargs["env"]["PATH"], os.environ["PATH"])
        isolation._run(["ps"])
        self.assertIsNone(run.call_args.kwargs["env"])

    def test_shared_skills_checkout_is_mounted_read_only(self):
        with tempfile.TemporaryDirectory() as skills:
            with patch.dict(os.environ, {"FLEET_SKILLS_DIR": skills}):
                args = isolation.skills_mount("/dst/skills")
        self.assertEqual(args, ["--mount", f"type=bind,src={Path(skills).resolve()},dst=/dst/skills,readonly"])

    def test_disabling_shared_skills_keeps_checkout_off_new_workers(self):
        from fleet import claude_worker
        with tempfile.TemporaryDirectory() as skills:
            with patch.dict(os.environ, {"FLEET_SKILLS_DIR": skills, "FLEET_SKILLS_REPO": ""}):
                args, _ = claude_worker.launch_args("fleet-worker-test", Path("/w"), "p", "tok", "sess")
        self.assertNotIn(skills, " ".join(args))
        self.assertNotIn("--add-dir", args[-1])

    def test_missing_skills_checkout_mounts_nothing_and_warns(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = str(Path(directory) / "fleet-skills")
            with patch.dict(os.environ, {"FLEET_SKILLS_DIR": missing}), \
                    patch("builtins.print") as warn:
                self.assertEqual(isolation.skills_mount("/dst/skills"), [])
        self.assertIn(missing, str(warn.call_args))

    def test_claude_worker_loads_shared_skills_through_add_dir(self):
        from fleet import claude_worker
        with tempfile.TemporaryDirectory() as skills:
            with patch.dict(os.environ, {"FLEET_SKILLS_DIR": skills}):
                args, _ = claude_worker.launch_args("fleet-worker-test", Path("/w"), "p", "tok", "sess")
        self.assertIn(f"type=bind,src={Path(skills).resolve()},dst={isolation.CLAUDE_SKILLS_MOUNT},readonly", args)
        self.assertTrue(args[-1].endswith(f" --add-dir {isolation.SKILLS_ADD_DIR}"))
        # The default MCP servers stay alongside the skills directory.
        self.assertEqual(args[-1], claude_worker.with_mcp(claude_worker.COMMAND)
                         + f" --add-dir {isolation.SKILLS_ADD_DIR}")
        self.assertEqual(isolation.CLAUDE_SKILLS_MOUNT, isolation.SKILLS_ADD_DIR + "/.claude/skills")
        # Home stays the empty tmpfs: nothing is mounted beneath ~/.claude.
        self.assertNotIn("/home/worker/.claude", " ".join(args))

    def test_claude_worker_without_skills_checkout_is_unchanged(self):
        from fleet import claude_worker
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ, {"FLEET_SKILLS_DIR": str(Path(directory) / "none")}), \
                    patch("builtins.print"):
                args, _ = claude_worker.launch_args("fleet-worker-test", Path("/w"), "p", "tok", "sess")
        self.assertEqual(args[-1], claude_worker.with_mcp(claude_worker.COMMAND))
        self.assertNotIn("readonly", " ".join(args))



PYTHON_FIXTURES = Path(__file__).parent / "fixtures" / "python"


def mount_source(launch, destination):
    """The host path a launch mounts at *destination*, or None."""
    for index, arg in enumerate(launch):
        if arg == "--mount" and f"dst={destination}" in launch[index + 1]:
            return Path(launch[index + 1].split("src=")[1].split(",")[0])
    return None


class FakeDocker:
    """subprocess.run for a Docker host: records argv; a prefetch writes a wheel.

    *present* lists the images already on the host. *prefetch* is the
    prefetch container's (returncode, output); *on_prefetch(launch)* runs
    when it starts.
    """

    def __init__(self, present=(), on_prefetch=None, prefetch=(0, "Saved\n"), pull_rc=0,
                 probe_rc=0, pull_stderr="toomanyrequests"):
        self.calls, self.present, self.created = [], set(present), {}
        self.on_prefetch, self.prefetch, self.pull_rc = on_prefetch, prefetch, pull_rc
        self.probe_rc, self.pull_stderr = probe_rc, pull_stderr
        self.requirements = None

    def __call__(self, args, **kwargs):
        self.calls.append(list(args))
        if args[0] == "sudo":
            return subprocess.CompletedProcess(args, 0, "", "")
        verb = args[1]
        if verb == "image" and args[2] == "inspect":
            return subprocess.CompletedProcess(args, 0 if args[3] in self.present else 1, "", "")
        if verb == "pull":
            if self.pull_rc:
                raise subprocess.CalledProcessError(self.pull_rc, args, "", self.pull_stderr)
            return subprocess.CompletedProcess(args, 0, "", "")
        if verb == "create":
            self.created[args[args.index("--name") + 1]] = args
            return subprocess.CompletedProcess(args, 0, "", "")
        if verb == "start":
            name = args[-1]
            launch = self.created[name]
            if name.startswith("fleet-py-probe-"):
                return subprocess.CompletedProcess(args, self.probe_rc, "", "")
            if name.startswith("fleet-py-prefetch-"):
                self.requirements = mount_source(launch, isolation.PYTHON_REQUIREMENTS).read_text()
                (mount_source(launch, "/wheelhouse") / "six-1.16.0-py2.py3-none-any.whl").write_text("w")
                if self.on_prefetch:
                    self.on_prefetch(launch)
                return subprocess.CompletedProcess(args, self.prefetch[0], self.prefetch[1], "")
            return subprocess.CompletedProcess(args, 0, "1 passed\n", "")
        if verb == "inspect":
            return subprocess.CompletedProcess(args, 1, "", "Error: No such object")
        return subprocess.CompletedProcess(args, 0, "", "")

    def launches(self):
        return [call for call in self.calls if call[1] == "create"]


def python_candidate(directory, fixture="uv"):
    source = Path(directory) / "source"
    shutil.copytree(PYTHON_FIXTURES / fixture, source)
    (source / "test_pilot.py").write_text("def test_pilot():\n    pass\n")
    return source


class PythonVerificationTests(unittest.TestCase):
    def setUp(self):
        # endoflife.date answers from the recorded feed: no network in tests.
        feed = json.loads((Path(__file__).parent / "fixtures" / "endoflife" / "python.json").read_text())
        recorded = eol.EolClient(lambda url: feed)
        patcher = patch("fleet.eol.client", return_value=recorded)
        patcher.start()
        self.addCleanup(patcher.stop)

    def verify(self, docker, fixture="uv", source=None, **kwargs):
        with tempfile.TemporaryDirectory() as directory, \
                patch("fleet.isolation.subprocess.run", side_effect=docker), \
                patch("fleet.isolation.time.sleep"):
            source = source or python_candidate(directory, fixture)
            return isolation.verify(source, "python -m pytest -q", **kwargs)

    def test_an_ordinary_python_candidate_still_verifies_in_the_worker_image(self):
        # The regression guard: only a maintenance candidate's ecosystem switches the path.
        docker = FakeDocker()
        passed, _ = self.verify(docker)
        self.assertTrue(passed)
        [launch] = docker.launches()
        self.assertIn(isolation.IMAGE, launch)
        self.assertEqual(launch[-1], "umask 0007; python -m pytest -q")
        self.assertFalse(any("python:" in " ".join(call) or "wheelhouse" in " ".join(call)
                             for call in docker.calls))

    def test_a_python_maintenance_candidate_prefetches_wheels_then_verifies_offline(self):
        docker = FakeDocker()
        passed, output = self.verify(docker, ecosystem="python")
        self.assertTrue(passed, output)
        pull = [call for call in docker.calls if call[1] == "pull"]
        self.assertEqual(pull, [[isolation.DOCKER, "pull", "--quiet", "python:3.10-slim"]])
        prefetch, verifier = docker.launches()
        self.assertTrue(prefetch[prefetch.index("--name") + 1].startswith("fleet-py-prefetch-"))
        self.assertEqual(prefetch[prefetch.index("--network") + 1], "bridge")
        # uv.lock says requires-python >=3.10: the lowest supported minor, pinned.
        self.assertIn("python:3.10-slim", prefetch)
        self.assertEqual(prefetch[-1], "umask 0007; python -I -m pip download --only-binary :all: "
                                       "--no-deps -r /fleet-requirements.txt -d /wheelhouse")
        self.assertEqual(docker.requirements, "certifi==2024.2.2\npytest==8.1.1\nrequests==2.31.0\n")
        self.assertEqual(verifier[verifier.index("--network") + 1], "none")
        self.assertIn("python:3.10-slim", verifier)
        self.assertTrue(any(arg.endswith("dst=/wheelhouse,readonly") for arg in verifier))
        self.assertTrue(any(arg.endswith("dst=/fleet-requirements.txt,readonly") for arg in verifier))
        self.assertIn("pip install --quiet --no-index --find-links /wheelhouse --no-deps "
                      "-r /fleet-requirements.txt", verifier[-1])
        self.assertTrue(verifier[-1].endswith("; python -m pytest -q"))
        # Both containers are proven gone. The image this run pulled is kept,
        # so a retry the scan deadline cut short does not pull it cold again.
        removed = [call[-1] for call in docker.calls if call[1] == "rm"]
        for launch in (prefetch, verifier):
            self.assertIn(launch[launch.index("--name") + 1], removed)
        self.assertIn([isolation.DOCKER, "pull", "--quiet", "python:3.10-slim"], docker.calls)
        self.assertFalse(any(call[1:3] == ["image", "rm"] for call in docker.calls))

    def test_the_prefetch_never_sees_the_candidate(self):
        # pip -m would import a candidate's pip/ or a shadowed stdlib module from the
        # working directory, on the network. The checkout is not mounted at all.
        docker = FakeDocker()
        self.assertTrue(self.verify(docker, ecosystem="python")[0])
        prefetch = docker.launches()[0]
        mounts = [prefetch[i + 1] for i, arg in enumerate(prefetch) if arg == "--mount"]
        self.assertEqual(sorted(m.split("dst=")[1] for m in mounts),
                         ["/fleet-requirements.txt,readonly", "/wheelhouse"])
        self.assertFalse(any("candidate" in m or "dst=/workspace" in m for m in mounts))
        self.assertEqual(prefetch[prefetch.index("--workdir") + 1], "/tmp")
        self.assertIn("python -I -m pip download", prefetch[-1])
        self.assertNotIn("pip wheel", prefetch[-1])

    def test_hashed_lockfiles_require_hashes(self):
        docker = FakeDocker()
        self.assertTrue(self.verify(docker, fixture="pipenv", ecosystem="python")[0])
        self.assertIn("--require-hashes", docker.launches()[0][-1])
        self.assertIn("django==4.2.1 --hash=sha256:", docker.requirements)

    def test_a_pin_with_no_wheel_fails_the_candidate_with_a_clear_message(self):
        output = ("ERROR: Could not find a version that satisfies the requirement pyyaml==5.4.1 "
                  "(from versions: none)\nERROR: No matching distribution found for pyyaml==5.4.1\n")
        passed, detail = self.verify(FakeDocker(prefetch=(1, output)), ecosystem="python")
        self.assertFalse(passed)
        self.assertTrue(detail.startswith("pyyaml==5.4.1 has no wheel for 3.10 on PyPI; "
                                          "source builds are not run"), detail)

    def test_pypi_not_answering_is_decided_by_the_probe_alone(self):
        output = ("WARNING: Retrying (Retry(total=4)) after connection broken by "
                  "'NewConnectionError'\nERROR: Could not find a version that satisfies the "
                  "requirement six==1.16.0\n")
        docker = FakeDocker(prefetch=(1, output), probe_rc=1)
        with self.assertRaisesRegex(isolation.InfrastructureError, "PyPI did not answer"):
            self.verify(docker, ecosystem="python")
        probe = [launch for launch in docker.launches() if "fleet-py-probe-" in " ".join(launch)]
        self.assertEqual(len(probe), 1)
        self.assertTrue(probe[0][-1].endswith(f"-d /tmp/probe {isolation.PYPI_PROBE}"))
        self.assertEqual(probe[0][probe[0].index("--workdir") + 1], "/tmp")
        # The probe sees nothing from the candidate.
        self.assertFalse(any("candidate" in arg or "requirements" in arg for arg in probe[0]))

    def test_network_words_in_the_candidates_own_pins_never_make_it_infrastructure(self):
        # pip echoes requirement text; `six==SSLError` must not pass as PyPI being down.
        output = ("ERROR: Could not find a version that satisfies the requirement six==SSLError "
                  "(from versions: none)\nRetrying (ConnectionError) Read timed out\n")
        docker = FakeDocker(prefetch=(1, output), probe_rc=0)
        passed, detail = self.verify(docker, ecosystem="python")
        self.assertFalse(passed)
        self.assertTrue(detail.startswith("six==SSLError has no wheel for 3.10"), detail)

    def test_a_prefetch_that_times_out_with_pypi_answering_fails_the_candidate(self):
        docker = FakeDocker()
        real = docker.__call__

        def slow(args, **kwargs):
            if args[1] == "start" and args[-1].startswith("fleet-py-prefetch-"):
                docker.calls.append(list(args))
                raise subprocess.TimeoutExpired(args, 300)
            return real(args, **kwargs)
        passed, detail = self.verify(slow, ecosystem="python")
        self.assertFalse(passed)
        self.assertIn("prefetch timed out", detail)

    def test_a_python_minor_that_was_never_released_fails_the_candidate(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source"
            source.mkdir()
            (source / "pyproject.toml").write_text('[project]\nname = "x"\nrequires-python = ">=3.99"\n')
            (source / "requirements.txt").write_text("six==1.16.0\n")
            docker = FakeDocker()
            passed, detail = self.verify(docker, source=source, ecosystem="python")
        self.assertFalse(passed)
        self.assertIn("requires-python asks for 3.99, which is not a released CPython", detail)
        self.assertFalse(any(call[1] in ("pull", "create") for call in docker.calls))

    def test_an_end_of_life_but_released_minor_is_still_used(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "pyproject.toml").write_text(
                '[project]\nname = "x"\nrequires-python = ">=3.8"\n')
            self.assertEqual(isolation.python_image(Path(directory)), "python:3.8-slim")

    def test_endoflife_date_not_answering_is_infrastructure(self):
        with patch("fleet.eol.EolClient.cycles", side_effect=OSError("timed out")), \
                tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "pyproject.toml").write_text(
                '[project]\nname = "x"\nrequires-python = ">=3.12"\n')
            with self.assertRaisesRegex(isolation.InfrastructureError, "endoflife.date"):
                isolation.python_image(Path(directory))

    def test_a_malformed_lockfile_fails_the_candidate(self):
        for name, lock in (("uv.lock", 'version = 1\npackage = "oops"\n'),
                           ("uv.lock", 'version = 1\n[[package]]\nname = "six"\nversion = "1"\nsource = "x"\n'),
                           ("uv.lock", 'version = 1\n[[package]]\nname = "six"\nversion = "1"\n'
                                       'wheels = [{ hash = 3 }]\n'),
                           ("poetry.lock", 'package = ["six"]\n'),
                           ("Pipfile.lock", '{"default": ["six"]}')):
            with self.subTest(lock=lock), tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / "source"
                source.mkdir()
                (source / "pyproject.toml").write_text('[project]\nname = "x"\nrequires-python = ">=3.12"\n')
                (source / name).write_text(lock)
                docker = FakeDocker(present={"python:3.12-slim"})
                passed, detail = self.verify(docker, source=source, ecosystem="python")
                self.assertFalse(passed)
                self.assertIn("Python dependencies could not be read", detail)
                self.assertEqual(docker.launches(), [])

    def test_a_failed_pull_is_infrastructure(self):
        docker = FakeDocker(pull_rc=1)
        with self.assertRaisesRegex(isolation.InfrastructureError, "could not pull python:3.10-slim"):
            self.verify(docker, ecosystem="python")
        self.assertEqual(docker.launches(), [])

    def test_a_lockfile_changed_during_prefetch_rejects_the_candidate(self):
        def change(launch):
            wheelhouse = mount_source(launch, "/wheelhouse")
            (wheelhouse.parent / "candidate" / "uv.lock").write_text("changed")
        docker = FakeDocker(on_prefetch=change)
        passed, detail = self.verify(docker, ecosystem="python")
        self.assertFalse(passed)
        self.assertEqual(detail, "Python prefetch changed the submitted lockfile or requirements")
        self.assertEqual(len(docker.launches()), 1)  # no verifier ran

    def test_a_requirements_file_the_prefetch_rewrites_is_never_read_back(self):
        # The wheelhouse is container-writable; the verifier installs from the
        # controller's own, read-only copy of the lines.
        def replace(launch):
            (mount_source(launch, "/wheelhouse") / "requirements.txt").write_text("-e /workspace\n")
        docker = FakeDocker(on_prefetch=replace)
        self.assertTrue(self.verify(docker, ecosystem="python")[0])
        verifier = docker.launches()[1]
        self.assertNotIn("/wheelhouse/requirements.txt", verifier[-1])
        self.assertIn("-r /fleet-requirements.txt", verifier[-1])

    def test_a_failed_prefetch_rejects_the_candidate_and_cleans_up(self):
        docker = FakeDocker(prefetch=(1, "ERROR: hash mismatch\n"))
        passed, detail = self.verify(docker, ecosystem="python")
        self.assertFalse(passed)
        self.assertTrue(detail.startswith("Python dependency prefetch failed:"), detail)
        prefetch, probe = docker.launches()
        self.assertIn("fleet-py-probe-", probe[probe.index("--name") + 1])
        self.assertIn(["docker", "rm", "--force", "--volumes", prefetch[prefetch.index("--name") + 1]],
                      [[Path(call[0]).name, *call[1:]] for call in docker.calls])

    def test_an_injected_lockfile_line_rejects_the_candidate_before_any_container(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source"
            source.mkdir()
            (source / "pyproject.toml").write_text('[project]\nname = "x"\nrequires-python = ">=3.12"\n')
            (source / "uv.lock").write_text('version = 1\n[[package]]\nname = "six"\n'
                                            'version = "1.0\\n-e /workspace"\n')
            docker = FakeDocker(present={"python:3.12-slim"})
            passed, detail = self.verify(docker, source=source, ecosystem="python")
        self.assertFalse(passed)
        self.assertIn("unsafe pin in uv.lock", detail)
        self.assertEqual(docker.launches(), [])

    def test_the_no_lockfile_path_is_binary_only_and_resolves_dependencies(self):
        docker = FakeDocker()
        self.assertTrue(self.verify(docker, fixture="pinned", ecosystem="python")[0])
        prefetch, verifier = docker.launches()
        self.assertIn("--only-binary :all:", prefetch[-1])
        self.assertNotIn("--no-deps", prefetch[-1])
        self.assertNotIn("--no-deps", verifier[-1])
        self.assertIn("gradio==3.50.0", docker.requirements)

    def test_without_requires_python_the_newest_supported_cpython_is_used(self):
        newest = {"cycle": "3.14"}
        with patch("fleet.eol.EolClient.newest_stable", return_value=newest) as eol:
            docker = FakeDocker()
            self.assertTrue(self.verify(docker, fixture="pinned", ecosystem="python")[0])
        eol.assert_called_once()
        self.assertEqual(eol.call_args.args[0], "python")
        self.assertTrue(all("python:3.14-slim" in launch for launch in docker.launches()))

    def test_without_requires_python_the_python_the_repository_runs_is_used(self):
        # yalt/MassTranscribeGradio runs on python:3.9-slim; on the newest
        # CPython its old pins had no wheels (vap-2h7h).
        for files, image in (({".python-version": "3.10.14\n"}, "python:3.10-slim"),
                             ({".python-version": "# pyenv\npypy3.10\n3.11\n"}, "python:3.11-slim"),
                             ({"runtime.txt": "python-3.12.4\n"}, "python:3.12-slim"),
                             ({"Dockerfile": "FROM python:3.9-slim\nCOPY . /app\n"}, "python:3.9-slim"),
                             ({"docker/Dockerfile": "FROM python:3.11 AS build\nFROM python:3.10-slim\n"},
                              "python:3.10-slim"),
                             ({".python-version": "3.11\n", "Dockerfile": "FROM python:3.9\n"},
                              "python:3.11-slim"),
                             ({"pyproject.toml": '[project]\nname = "x"\nrequires-python = ">=3.12"\n',
                               "Dockerfile": "FROM python:3.9\n"}, "python:3.12-slim")):
            with self.subTest(files=files), tempfile.TemporaryDirectory() as directory, \
                    patch("fleet.eol.EolClient.newest_stable") as newest:
                for name, text in files.items():
                    (Path(directory) / name).parent.mkdir(parents=True, exist_ok=True)
                    (Path(directory) / name).write_text(text)
                self.assertEqual(isolation.python_image(Path(directory)), image)
                newest.assert_not_called()

    def test_a_runtime_hint_without_a_minor_falls_back_to_the_newest(self):
        for files in ({".python-version": "system\n"}, {"Dockerfile": "FROM python:3\n"},
                      {"Dockerfile": "FROM python\n"}, {"runtime.txt": "python-3\n"}):
            with self.subTest(files=files), tempfile.TemporaryDirectory() as directory, \
                    patch("fleet.eol.EolClient.newest_stable", return_value={"cycle": "3.14"}):
                for name, text in files.items():
                    (Path(directory) / name).write_text(text)
                self.assertEqual(isolation.python_image(Path(directory)), "python:3.14-slim")

    def test_a_runtime_hint_for_an_unreleased_minor_fails_the_candidate(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / ".python-version").write_text("3.99\n")
            with self.assertRaisesRegex(ValueError, r"\.python-version asks for 3\.99"):
                isolation.python_image(Path(directory))

    def test_no_known_cpython_release_is_infrastructure(self):
        with patch("fleet.eol.EolClient.newest_stable", return_value=None):
            docker = FakeDocker()
            with self.assertRaisesRegex(isolation.InfrastructureError, "no supported CPython release"):
                self.verify(docker, fixture="pinned", ecosystem="python")
        self.assertEqual(docker.launches(), [])

    def test_a_manifest_linked_outside_the_candidate_is_refused(self):
        for target in ("secret", "/dev/zero"):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as directory:
                outside = Path(directory) / "secret"
                outside.write_text("token")
                source = Path(directory) / "source"
                source.mkdir()
                (source / "pyproject.toml").write_text('[project]\nname = "x"\nrequires-python = ">=3.12"\n')
                (source / "poetry.lock").symlink_to(outside if target == "secret" else target)
                docker = FakeDocker(present={"python:3.12-slim"})
                passed, detail = self.verify(docker, source=source, ecosystem="python")
                self.assertFalse(passed)
                self.assertIn("points outside the candidate", detail)
                self.assertEqual(docker.launches(), [])

    def test_a_manifest_that_is_not_a_regular_file_is_not_read(self):
        with tempfile.TemporaryDirectory() as directory:
            snapshot = Path(directory)
            (snapshot / "uv.lock").mkdir()
            os.mkfifo(snapshot / "Pipfile")
            manifests = isolation._python_manifests(snapshot)
        self.assertIsNone(manifests["uv.lock"])
        self.assertIsNone(manifests["Pipfile"])

    def test_an_oversized_manifest_is_refused(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(isolation, "MANIFEST_LIMIT", 10):
            (Path(directory) / "uv.lock").write_text("x" * 11)
            with self.assertRaisesRegex(ValueError, "larger than"):
                isolation._python_manifests(Path(directory))

    def test_lowest_supported_minor_picks_the_image(self):
        for spec, image in ((">=3.11", "python:3.11-slim"), (">3.9", "python:3.10-slim"),
                            ("^3.8", "python:3.8-slim"), (">=3.9,<4", "python:3.9-slim")):
            with self.subTest(spec=spec), tempfile.TemporaryDirectory() as directory:
                (Path(directory) / "pyproject.toml").write_text(
                    f'[project]\nname = "x"\nrequires-python = "{spec}"\n')
                self.assertEqual(isolation.python_image(Path(directory)), image)

    @unittest.skipUnless(os.environ.get("FLEET_DOCKER_TESTS") == "1" and shutil.which("docker"),
                         "set FLEET_DOCKER_TESTS=1 on a Docker host (needs sudo and PyPI)")
    def test_real_docker_prefetch_then_networkless_import(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source"
            source.mkdir()
            (source / "pyproject.toml").write_text(
                '[project]\nname = "pilot"\nversion = "0"\nrequires-python = ">=3.12"\n')
            (source / "requirements.txt").write_text("six==1.16.0\n")
            # A candidate pip/ package would run if the prefetch imported from the checkout.
            (source / "pip").mkdir()
            (source / "pip" / "__main__.py").write_text("raise SystemExit('candidate pip ran')\n")
            # six must come from the wheelhouse; the verifier has no network.
            passed, detail = isolation.verify(
                source, "python -c 'import six, urllib.request as u; print(six.__version__); "
                "u.urlopen(\"https://pypi.org\", timeout=5)' 2>&1 | tail -3", ecosystem="python")
        self.assertIn("1.16.0", detail)
        self.assertIn("URLError", detail)
        self.assertNotIn("candidate pip ran", detail)
        self.assertTrue(passed, detail)

    def test_chown_cmd_omits_sudo_when_root(self):
        with patch.object(os, "geteuid", return_value=0), \
                patch.object(os, "getuid", return_value=0), \
                patch.object(os, "getgid", return_value=0):
            self.assertEqual(
                isolation.chown_cmd("/tmp/work"),
                ["chown", "-h", "-R", "-P", "0:0", "/tmp/work"],
            )
        with patch.object(os, "geteuid", return_value=1000), \
                patch.object(os, "getuid", return_value=1000), \
                patch.object(os, "getgid", return_value=1000):
            self.assertEqual(
                isolation.chown_cmd("/tmp/work"),
                ["sudo", "chown", "-h", "-R", "-P", "1000:1000", "/tmp/work"],
            )


    def test_host_mount_path_translates_container_data_dir(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FLEET_CONTAINER_DATA_DIR", None)
            os.environ.pop("FLEET_HOST_DATA_DIR", None)
            self.assertEqual(isolation.host_mount_path("/data/workspaces/job1"), Path("/data/workspaces/job1"))
        with tempfile.TemporaryDirectory() as tmp:
            container_root = Path(tmp) / "data"
            ws = container_root / "workspaces" / "job1"
            ws.mkdir(parents=True)
            with patch.dict(os.environ, {
                "FLEET_CONTAINER_DATA_DIR": str(container_root),
                "FLEET_HOST_DATA_DIR": "/host/vapula/data",
            }):
                self.assertEqual(isolation.host_mount_path(ws), Path("/host/vapula/data/workspaces/job1"))
                self.assertEqual(isolation.host_mount_path("/unrelated/path"), Path("/unrelated/path"))
                args = isolation._hardening_args("w1", ws, network="fleet-workers", detached=True)
                self.assertIn("type=bind,src=/host/vapula/data/workspaces/job1,dst=/workspace", args)


if __name__ == "__main__":
    unittest.main()
