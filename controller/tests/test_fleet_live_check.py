"""The live-check runner, against a fake docker command and, where Sysbox is installed, for real."""

from __future__ import annotations

from datetime import date
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))

from fleet import eol, isolation, live_check, project
from test_fleet_eol import RecordedEndoflife

TODAY = date(2026, 10, 17)

# Records each argv as a JSON line and answers like a Docker CLI whose daemon
# has Sysbox; FAKE_* variables steer it into each failure.
FAKE_DOCKER = textwrap.dedent("""\
    #!/usr/bin/env python3
    import json, os, sys, time
    args = sys.argv[1:]
    line = " ".join(args)
    state = os.environ["FAKE_STATE"]
    with open(os.path.join(state, "calls"), "a") as log:
        log.write(json.dumps(args) + "\\n")
    if os.environ.get("FAKE_HANG") and os.environ["FAKE_HANG"] in line:
        time.sleep(10)
    if os.environ.get("FAKE_FAIL") and os.environ["FAKE_FAIL"] in line:
        print("fake failure: " + line, file=sys.stderr)
        sys.exit(1)
    removed = os.path.join(state, "removed")
    if args[0] == "info" and args[1] == "--format" and "Runtimes" in args[2]:
        print("io.containerd.runc.v2 runc " + ("" if os.environ.get("FAKE_NO_SYSBOX") else "sysbox-runc "))
    elif args[:2] == ["image", "inspect"]:
        sys.exit(0 if os.environ.get("FAKE_IMAGE_PRESENT") else 1)
    elif args[0] == "rm":
        open(removed, "w").close()
    elif args[0] == "inspect" and "State.Running" in line:
        if os.environ.get("FAKE_SANDBOX_GONE"):
            print("Error: No such object: " + args[-1], file=sys.stderr)
            sys.exit(1)
        print(os.environ.get("FAKE_SANDBOX_STATE", "true false"))
    elif args[0] == "inspect" and "--format" in args:
        print("{\\"bridge\\":{}}" if os.environ.get("FAKE_STILL_ATTACHED") else "{}")
    elif args[0] == "inspect":
        if os.path.exists(removed):
            print("Error: No such object: " + args[-1], file=sys.stderr)
            sys.exit(1)
    elif args[0] == "exec" and "version" in args:
        print(os.environ.get("FAKE_ENGINE", "29.9.1"))
    elif args[0] == "exec" and "sh" in args:
        if os.environ.get("FAKE_NOT_STARTED"):
            print("Error response from daemon: container is not running", file=sys.stderr)
            sys.exit(int(os.environ.get("FAKE_SCENARIO_EXIT", "1")))
        print("fleet-live-check: scenario started", flush=True)
        open(os.path.join(state, "started"), "w").close()
        if os.environ.get("FAKE_HANG_AFTER_START"):
            time.sleep(10)
        print("scenario output")
        sys.exit(int(os.environ.get("FAKE_SCENARIO_EXIT", "0")))
    """)

POLICY = {"host": [{"component": "docker-engine", "range": "supported"}],
          "scenario": {"path": "scripts/live-check.sh",
                       "steps": [{"name": "Run it", "source": "README.md"}]}}


class MatrixTests(unittest.TestCase):
    def setUp(self):
        self.client = eol.EolClient(RecordedEndoflife())

    def matrix(self, range_):
        policy = {"host": [{"component": "go", "range": "supported"},
                           {"component": "docker-engine", "range": range_}]}
        return live_check.matrix(policy, TODAY, client=self.client)

    def test_supported_range_spans_oldest_supported_to_newest_stable(self):
        # Supported on TODAY: 25.0 (extended support) and 29; 26.x-28 are retired.
        self.assertEqual(self.matrix("supported"), ("25.0", "29"))

    def test_bounds_narrow_the_supported_range(self):
        self.assertEqual(self.matrix({"min": "26.0"}), ("29", "29"))
        self.assertEqual(self.matrix({"max": "28"}), ("25.0", "25.0"))
        self.assertEqual(self.matrix({"min": "20.10", "max": "29"}), ("25.0", "29"))

    def test_a_range_outside_support_or_no_docker_engine_means_no_live_check(self):
        self.assertIsNone(self.matrix({"min": "26.0", "max": "28"}))
        policy = {"host": [{"component": "go", "range": "supported"}]}
        self.assertIsNone(live_check.matrix(policy, TODAY, client=self.client))
        self.assertIsNone(live_check.matrix({"host": []}, TODAY, client=self.client))

    def test_dind_image_names_the_cycle(self):
        self.assertEqual(live_check.dind_image("25.0"), "docker:25.0-dind")
        self.assertEqual(live_check.dind_image("29"), "docker:29-dind")


class RunScenarioTests(unittest.TestCase):
    def setUp(self):
        directory = Path(tempfile.mkdtemp(prefix="live-check-test-"))
        self.addCleanup(shutil.rmtree, directory)
        self.state = directory / "state"
        self.state.mkdir()
        docker = directory / "docker"
        docker.write_text(FAKE_DOCKER)
        docker.chmod(0o755)
        self.repo = directory / "repo"
        (self.repo / "scripts").mkdir(parents=True)
        (self.repo / "scripts" / "live-check.sh").write_text("exit 0\n")
        (self.repo / "Dockerfile").write_text("FROM scratch\n")
        for patcher in (patch.object(live_check, "DOCKER", str(docker)),
                        patch.object(isolation, "DOCKER", str(docker)),
                        patch.dict(os.environ, {"FAKE_STATE": str(self.state)})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_scenario(self, version="29", **fake):
        with patch.dict(os.environ, {f"FAKE_{key.upper()}": value for key, value in fake.items()}):
            return live_check.run_scenario(self.repo, POLICY, version)

    def calls(self):
        path = self.state / "calls"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def index(self, calls, predicate):
        return next(i for i, call in enumerate(calls) if predicate(call))

    def assert_cleaned_up(self, calls, *, image_removed=True):
        self.assertTrue(any(call[:3] == ["rm", "--force", "--volumes"] for call in calls), calls)
        self.assertEqual(any(call[:2] == ["image", "rm"] for call in calls), image_removed)

    def test_a_passing_scenario_runs_setup_then_the_script_with_no_network(self):
        result = self.run_scenario()
        self.assertTrue(result.passed, result.log)
        self.assertEqual((result.reason, result.engine_version), (live_check.PASSED, "29"))
        calls = self.calls()
        create = calls[self.index(calls, lambda c: c[0] == "create")]
        self.assertEqual(create[create.index("--runtime") + 1], "sysbox-runc")
        self.assertEqual(create[-1], "docker:29-dind")
        self.assertNotIn("--privileged", create)
        self.assertFalse(any("docker.sock" in arg for call in calls for arg in call))
        build = self.index(calls, lambda c: c[0] == "exec" and "build" in c)
        registry = self.index(calls, lambda c: c[0] == "exec" and live_check.REGISTRY_IMAGE in c)
        cut = self.index(calls, lambda c: c[:2] == ["network", "disconnect"])
        scenario = self.index(calls, lambda c: c[0] == "exec" and "sh" in c)
        self.assertLess(max(build, registry), cut)
        self.assertLess(cut, scenario)
        # The engine and registry are re-checked over loopback after the cut.
        self.assertTrue(any(c[0] == "exec" and "wget" in c for c in calls[cut:scenario]))
        script = calls[scenario]
        self.assertIn("ENGINE_VERSION=29", script)
        self.assertIn(f"REGISTRY={live_check.REGISTRY}", script)
        self.assertEqual(script[-1], "/work/scripts/live-check.sh")
        self.assertIn("sh", script)
        self.assertEqual(script[script.index("--workdir") + 1], "/work")
        self.assert_cleaned_up(calls)

    def test_a_failing_scenario_is_the_only_possible_host_breakage(self):
        result = self.run_scenario(scenario_exit="3")
        self.assertFalse(result.passed)
        self.assertEqual(result.reason, live_check.SCENARIO)
        self.assertTrue(result.host_breakage)
        self.assertIn("scenario output", result.log)
        self.assert_cleaned_up(self.calls())

    def test_a_failing_exit_from_a_dead_or_broken_sandbox_is_infrastructure(self):
        cases = {"sandbox gone": {"sandbox_gone": "1"},
                 "sandbox stopped": {"sandbox_state": "false false"},
                 "sandbox OOM-killed": {"sandbox_state": "false true"},
                 "OOM flag on a running sandbox": {"sandbox_state": "true true"},
                 "docker exec failed with 125": {"scenario_exit": "125", "not_started": "1"},
                 "script never started": {"not_started": "1"}}
        for case, fake in cases.items():
            with self.subTest(case):
                (self.state / "removed").unlink(missing_ok=True)
                result = self.run_scenario(**{"scenario_exit": "1", **fake})
                self.assertEqual(result.reason, live_check.INFRASTRUCTURE, result.log)
                self.assertFalse(result.host_breakage)
                self.assert_cleaned_up(self.calls())

    def test_exit_125_from_a_started_script_on_a_live_sandbox_is_the_scenario(self):
        # An inner `docker run` failing with 125 under `set -e` is real inner-engine breakage.
        result = self.run_scenario(scenario_exit="125")
        self.assertEqual(result.reason, live_check.SCENARIO, result.log)
        self.assertTrue(result.host_breakage)
        self.assertIn("exit 125", result.log)
        self.assert_cleaned_up(self.calls())

    def test_missing_sysbox_is_infrastructure_and_starts_nothing(self):
        result = self.run_scenario(no_sysbox="1")
        self.assertEqual(result.reason, live_check.INFRASTRUCTURE)
        self.assertFalse(result.host_breakage)
        self.assertIn("sysbox-runc", result.log)
        self.assertFalse(any(call[0] in ("pull", "create") for call in self.calls()))

    def test_infrastructure_failures_are_never_host_breakage_and_clean_up(self):
        for fail in ("pull --quiet docker:29-dind", "create", "exec fleet-live-check",
                     "registry:2.8.3", "network disconnect", "push"):
            with self.subTest(fail=fail):
                (self.state / "calls").unlink(missing_ok=True)
                (self.state / "removed").unlink(missing_ok=True)
                with patch.object(live_check, "ENGINE_READY_SECONDS", 0), \
                        patch.object(live_check.time, "sleep"):
                    result = self.run_scenario(fail=fail)
                self.assertEqual(result.reason, live_check.INFRASTRUCTURE, result.log)
                self.assertFalse(result.passed or result.host_breakage)
                self.assertIn("fake failure", result.log)
                calls = self.calls()
                self.assertTrue(any(call[:2] == ["image", "rm"] for call in calls))
                if fail != "pull --quiet docker:29-dind":
                    self.assert_cleaned_up(calls)

    def test_a_sandbox_still_on_a_network_never_runs_the_scenario(self):
        result = self.run_scenario(still_attached="1")
        self.assertEqual(result.reason, live_check.INFRASTRUCTURE)
        self.assertFalse(any(call[0] == "exec" and "sh" in call for call in self.calls()))
        self.assert_cleaned_up(self.calls())

    def test_a_wrong_inner_engine_version_is_infrastructure(self):
        result = self.run_scenario(version="25.0", engine="29.9.1")
        self.assertEqual(result.reason, live_check.INFRASTRUCTURE)
        self.assertIn("not 25.0", result.log)
        result = self.run_scenario(version="25.0", engine="25.0.18")
        self.assertTrue(result.passed, result.log)

    def test_a_scenario_timeout_is_infrastructure_and_cleans_up(self):
        with patch.object(live_check, "SCENARIO_TIMEOUT_SECONDS", 1):
            result = self.run_scenario(hang="/work/scripts/live-check.sh")
        self.assertEqual(result.reason, live_check.INFRASTRUCTURE)
        self.assertIn("timed out", result.log)
        self.assert_cleaned_up(self.calls())

    def timed_from_the_start_marker(self):
        """subprocess.run whose scenario timeout starts once the fake printed the marker.

        A 1s timeout can otherwise run out while a loaded host is still
        starting the fake's interpreter, before the marker: a timeout before
        the start, which is rightly INFRASTRUCTURE and not the case under test.
        Every other call is the real subprocess.run.
        """
        real_run = subprocess.run
        started = self.state / "started"

        def run(args, *, timeout=None, **kwargs):
            if not any(live_check.STARTED in str(arg) for arg in args):
                return real_run(args, timeout=timeout, **kwargs)
            kwargs.pop("check", None)
            if kwargs.pop("capture_output", False):
                kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            started.unlink(missing_ok=True)
            with subprocess.Popen(args, **kwargs) as process:
                give_up = time.monotonic() + 60
                while not started.exists() and process.poll() is None and time.monotonic() < give_up:
                    time.sleep(0.01)
                try:
                    stdout, stderr = process.communicate(timeout=timeout)
                except subprocess.TimeoutExpired:
                    # As subprocess.run: the partial output rides on the exception.
                    process.kill()
                    process.wait()
                    raise
            return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)

        return patch.object(subprocess, "run", run)

    def test_a_scenario_that_hangs_after_it_started_is_the_scenario_failing(self):
        # A host that breaks the program may make it wait forever: that is not ours.
        with patch.object(live_check, "SCENARIO_TIMEOUT_SECONDS", 1), self.timed_from_the_start_marker():
            result = self.run_scenario(hang_after_start="1")
        self.assertEqual(result.reason, live_check.SCENARIO, result.log)
        self.assertTrue(result.host_breakage)
        self.assertIn("did not finish within 1s", result.log)
        self.assert_cleaned_up(self.calls())
        # The sandbox died with it: still ours.
        (self.state / "removed").unlink(missing_ok=True)
        with patch.object(live_check, "SCENARIO_TIMEOUT_SECONDS", 1), self.timed_from_the_start_marker():
            result = self.run_scenario(hang_after_start="1", sandbox_state="false false")
        self.assertEqual(result.reason, live_check.INFRASTRUCTURE, result.log)

    def test_the_networked_setup_runs_on_the_worker_network_not_the_default_bridge(self):
        # The build runs worker-written code: it gets the workers' network
        # (no inter-container traffic, no Vapula ports), and the cut removes it.
        with patch.object(live_check, "NETWORK", "fleet-workers-test"):
            result = self.run_scenario()
        self.assertTrue(result.passed, result.log)
        calls = self.calls()
        create = calls[self.index(calls, lambda c: c[0] == "create")]
        self.assertEqual(create[create.index("--network") + 1], "fleet-workers-test")
        self.assertNotIn("bridge", create)
        cut = calls[self.index(calls, lambda c: c[:2] == ["network", "disconnect"])]
        self.assertEqual(cut[2:], ["fleet-workers-test", create[create.index("--name") + 1]])
        self.assertEqual(live_check.NETWORK, isolation.WORKER_NETWORK)

    def test_a_program_that_does_not_build_is_setup_not_host_breakage(self):
        result = self.run_scenario(fail="docker build")
        self.assertEqual(result.reason, live_check.SETUP)
        self.assertFalse(result.host_breakage)
        self.assertFalse(any(call[:2] == ["network", "disconnect"] for call in self.calls()))
        self.assert_cleaned_up(self.calls())

    def test_a_missing_script_is_setup_and_runs_no_docker(self):
        (self.repo / "scripts" / "live-check.sh").unlink()
        result = self.run_scenario()
        self.assertEqual(result.reason, live_check.SETUP)
        self.assertEqual(self.calls(), [])

    def test_an_image_already_present_is_neither_pulled_nor_removed(self):
        result = self.run_scenario(image_present="1")
        self.assertTrue(result.passed, result.log)
        calls = self.calls()
        self.assertFalse(any(call[0] == "pull" for call in calls))
        self.assert_cleaned_up(calls, image_removed=False)

    def test_pinned_images_are_pulled_before_the_cut_and_no_dockerfile_skips_the_build(self):
        (self.repo / "Dockerfile").unlink()
        policy = {**POLICY, "scenario": {**POLICY["scenario"], "images": ["alpine:3.20"]}}
        result = live_check.run_scenario(self.repo, policy, "29")
        self.assertTrue(result.passed, result.log)
        calls = self.calls()
        pull = self.index(calls, lambda c: c[0] == "exec" and "alpine:3.20" in c)
        self.assertEqual(calls[pull][-2:], ["--", "alpine:3.20"])
        self.assertLess(pull, self.index(calls, lambda c: c[:2] == ["network", "disconnect"]))
        self.assertFalse(any(call[0] == "exec" and "build" in call for call in calls))

    def test_explicit_dockerfile_builds_the_checked_out_program_before_network_cut(self):
        (self.repo / "Dockerfile").unlink()
        (self.repo / "scripts" / "live-check.Dockerfile").write_text("FROM scratch\n")
        policy = {**POLICY, "scenario": {**POLICY["scenario"],
                                        "dockerfile": "scripts/live-check.Dockerfile"}}
        result = live_check.run_scenario(self.repo, policy, "29")
        self.assertTrue(result.passed, result.log)
        calls = self.calls()
        build = self.index(calls, lambda c: c[0] == "exec" and "build" in c)
        self.assertEqual(calls[build][-6:], ["build", "--file", "scripts/live-check.Dockerfile",
                                           "--tag", live_check.PROGRAM_IMAGE, "."])
        self.assertLess(build, self.index(calls, lambda c: c[:2] == ["network", "disconnect"]))

    def test_missing_explicit_dockerfile_is_setup_before_sandbox_creation(self):
        policy = {**POLICY, "scenario": {**POLICY["scenario"],
                                        "dockerfile": "scripts/missing.Dockerfile"}}
        result = live_check.run_scenario(self.repo, policy, "29")
        self.assertEqual(result.reason, live_check.SETUP)
        self.assertEqual(self.calls(), [])


    def test_an_unsafe_path_or_image_is_setup_and_runs_no_docker(self):
        bad = [{"path": "../outside.sh"}, {"path": "/etc/passwd"}, {"path": "scripts/../x.sh"},
               {"dockerfile": "../outside.Dockerfile"},
               {"images": ["--privileged"]}, {"images": ["a b"]}, {"images": "alpine"},
               {"images": ["alpine"] * 5}]
        for change in bad:
            with self.subTest(change=change):
                policy = {**POLICY, "scenario": {**POLICY["scenario"], **change}}
                result = live_check.run_scenario(self.repo, policy, "29")
                self.assertEqual(result.reason, live_check.SETUP, result.log)
                self.assertEqual(self.calls(), [])


class BudgetTests(unittest.TestCase):
    def test_the_worst_case_run_ends_before_the_reaper_may_remove_it(self):
        self.assertLess(live_check.worst_case_seconds(), isolation.STALE_VERIFIER_SECONDS)
        self.assertEqual(live_check.worst_case_seconds(),
                         live_check.worst_case_seconds(project.MAX_SCENARIO_IMAGES,
                                                       live_check.SCENARIO_TIMEOUT_RANGE[1]))

    def test_the_scenario_timeout_is_clamped_and_a_bad_value_is_the_default(self):
        low, high = live_check.SCENARIO_TIMEOUT_RANGE
        default = live_check.DEFAULT_SCENARIO_TIMEOUT_SECONDS
        for value, expected in ((None, default), ("", default), ("ten", default),
                                ("1.5", default), ("0", low), ("-5", low),
                                ("900", 900), ("99999", high)):
            with self.subTest(value=value):
                self.assertEqual(live_check.scenario_timeout(value), expected)
        self.assertLessEqual(live_check.SCENARIO_TIMEOUT_SECONDS, high)

    def test_a_bad_environment_value_does_not_break_the_import(self):
        env = {**os.environ, "FLEET_LIVE_CHECK_TIMEOUT": "not-a-number"}
        result = subprocess.run([sys.executable, "-c",
                                 "from fleet import live_check; print(live_check.SCENARIO_TIMEOUT_SECONDS)"],
                                cwd=Path(__file__).parent.parent, env=env, text=True,
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), str(live_check.DEFAULT_SCENARIO_TIMEOUT_SECONDS))


def _sysbox_installed():
    try:
        result = subprocess.run(["docker", "info", "--format",
                                 "{{range $name, $_ := .Runtimes}}{{$name}} {{end}}"],
                                text=True, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and live_check.RUNTIME in result.stdout.split()


@unittest.skipUnless(_sysbox_installed(), "Sysbox (sysbox-runc) is not installed on this Docker host")
class LiveSysboxTest(unittest.TestCase):
    """A trivial scenario on a real Sysbox host: build, local registry, no egress."""

    def test_a_trivial_scenario_passes_with_only_loopback(self):
        with tempfile.TemporaryDirectory(prefix="live-check-live-") as directory:
            repo = Path(directory)
            (repo / "Dockerfile").write_text("FROM registry:2.8.3\nRUN echo built > /built\n")
            (repo / "scripts").mkdir()
            (repo / "scripts" / "live-check.sh").write_text(textwrap.dedent("""\
                set -eu
                echo "engine $ENGINE_VERSION registry $REGISTRY"
                docker version --format 'inner server {{.Server.Version}}'
                docker run --rm --entrypoint cat "$REGISTRY/program:live-check" /built
                docker run --rm busybox:1.36.1 echo pinned image runs
                if wget -q -T 5 -O /dev/null http://1.1.1.1; then echo "egress reachable"; exit 1; fi
                echo "no egress"
                """))
            policy = {**POLICY, "scenario": {**POLICY["scenario"], "images": ["busybox:1.36.1"]}}
            result = live_check.run_scenario(repo, policy, "29")
        print(result.log)
        self.assertTrue(result.passed, result.log)
        self.assertIn("no egress", result.log)
        self.assertIn("\nbuilt\n", result.log)
        self.assertIn("pinned image runs", result.log)


if __name__ == "__main__":
    unittest.main()
