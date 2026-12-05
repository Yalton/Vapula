"""Opt-in production-boundary check for a real isolated OpenCode worker."""

import asyncio
import atexit
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from fleet import isolation, opencode_docker
from fleet.opencode_config import local_model_config
from fleet.opencode_docker import OpenCodeDockerWorker, OpenCodeCleanupUnconfirmed, _docker_command, _remove_container, start_opencode_worker, SERVE_COMMAND

# Unconfirmed names must never reach the developer's real controller state.
_STATE_TMP = tempfile.mkdtemp(prefix="fleet-opencode-test-")
atexit.register(shutil.rmtree, _STATE_TMP, True)
os.environ["FLEET_OPENCODE_UNCONFIRMED"] = os.path.join(_STATE_TMP, "unconfirmed.json")


@unittest.skipUnless(
    shutil.which("docker") and os.environ.get("FLEET_TEST_OPENCODE_IMAGE")
    and os.environ.get("FLEET_TEST_OLLAMA_URL"),
    "requires Docker image and FLEET_TEST_OLLAMA_URL",
)
class OpenCodeDockerTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_container_session_events_and_model_reply(self):
        model = os.environ.get("FLEET_TEST_OLLAMA_MODEL", "test-mini-model:7b")
        with tempfile.TemporaryDirectory() as workspace:
            isolation.make_worker_writable(Path(workspace))
            worker = await start_opencode_worker(
                workspace,
                local_model_config(
                    model, os.environ["FLEET_TEST_OLLAMA_URL"],
                    context_tokens=32768, output_tokens=4096,
                ),
                image=os.environ["FLEET_TEST_OPENCODE_IMAGE"],
                network="bridge",
            )
            api = worker.client()
            try:
                session_id = await api.create_session()
                stream = api.events(inactivity_timeout=25)
                try:
                    await asyncio.wait_for(anext(stream), 10)
                    await api.post_prompt(session_id, {
                        "parts": [{"type": "text", "text": "Reply with exactly READY."}],
                        "model": {"providerID": "fleet", "modelID": model},
                    })
                    event_types = set()
                    async with asyncio.timeout(90):
                        async for event in stream:
                            event_types.add(event.get("type"))
                            if event.get("type") in ("session.idle", "session.error"):
                                break
                finally:
                    await stream.aclose()
                messages = await api.messages(session_id)
                assistant = [
                    "".join(part.get("text", "") for part in message.get("parts", [])
                            if part.get("type") == "text")
                    for message in messages if message.get("info", {}).get("role") == "assistant"
                ]
                self.assertIn("session.idle", event_types)
                self.assertIn("READY", assistant[-1] if assistant else "")
            finally:
                await api.aclose()
                await worker.stop()


class OpenCodeDockerCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_run_preserves_redacted_docker_reason(self):
        with tempfile.TemporaryDirectory() as temp:
            fake_docker = Path(temp) / "docker"
            fake_docker.write_text("#!/bin/sh\necho 'port is already allocated secret-password' >&2\nexit 125\n")
            fake_docker.chmod(0o755)
            with patch.object(isolation, "DOCKER", str(fake_docker)):
                with self.assertRaisesRegex(RuntimeError, "port is already allocated") as caught:
                    await asyncio.to_thread(_docker_command, ["run"], 2,
                                            {"OPENCODE_SERVER_PASSWORD": "secret-password"})
            self.assertNotIn("secret-password", str(caught.exception))
            self.assertIn("[redacted]", str(caught.exception))

    def test_launch_diagnostic_redacts_a_credential_crossing_the_limit(self):
        secret = "secret-password-crossing-boundary"
        message = "x" * 1190 + secret + " port is already allocated"
        detail = opencode_docker._launch_diagnostic(message, {"OPENCODE_SERVER_PASSWORD": secret})
        self.assertNotIn(secret[:10], detail)
        self.assertIn("[redacted]", detail)

    async def test_failed_run_keeps_the_daemon_reason_within_the_stored_detail(self):
        # Vapula stores the last 500 characters of a launch error (Engine._clean).
        # Docker's reason sits after any pull chatter and before its help line, so a
        # long stderr must still leave "exited 125" and the reason inside that tail.
        chatter = "".join(f"layer{i:02d}: Waiting\n" for i in range(60))
        stderr = ("Unable to find image 'sha256:abc' locally\n" + chatter
                  + "docker: Error response from daemon: No such image: sha256:abc\n\n"
                  "Run 'docker run --help' for more information\n")
        with tempfile.TemporaryDirectory() as temp:
            fake_docker = Path(temp) / "docker"
            fake_docker.write_text(f"#!/bin/sh\ncat >&2 <<'EOF'\n{stderr}EOF\nexit 125\n")
            fake_docker.chmod(0o755)
            with patch.object(isolation, "DOCKER", str(fake_docker)):
                with self.assertRaises(RuntimeError) as caught:
                    await asyncio.to_thread(_docker_command, ["run"], 2)
        stored = str(caught.exception)[-500:]
        self.assertIn("docker run exited 125", stored)
        self.assertIn("No such image: sha256:abc", stored)
        self.assertNotIn("docker run --help", stored)

    def test_launch_diagnostic_drops_docker_help_boilerplate(self):
        detail = opencode_docker._launch_diagnostic(
            "docker: Error response from daemon: Conflict. The container name is already in use.\n"
            "See 'docker run --help'.\n", None)
        self.assertEqual(detail, "docker: Error response from daemon: Conflict. The container name is already in use.")

    async def test_stalled_docker_cli_has_a_real_process_deadline(self):
        with tempfile.TemporaryDirectory() as temp:
            fake_docker = Path(temp) / "docker"
            fake_docker.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(60)\n")
            fake_docker.chmod(0o755)
            with patch.object(isolation, "DOCKER", str(fake_docker)):
                start = time.monotonic()
                with self.assertRaises(subprocess.TimeoutExpired):
                    await asyncio.to_thread(_docker_command, ["run"], 0.2)
                self.assertLess(time.monotonic() - start, 2)

    def test_removal_also_removes_anonymous_volumes(self):
        calls = []

        def command(args, _timeout, _env=None):
            calls.append(args)
            if args[0] == "inspect":
                raise subprocess.CalledProcessError(1, args, stderr="No such container")
            return subprocess.CompletedProcess(args, 0, "", "")

        with patch("fleet.opencode_docker._docker_command", side_effect=command):
            _remove_container("fleet-direct-1")
        self.assertEqual(calls[0], ["rm", "--force", "--volumes", "fleet-direct-1"])

    def test_transient_inspect_timeout_retries_until_absence_is_confirmed(self):
        inspections = []

        def command(args, _timeout, _env=None):
            if args[0] == "inspect":
                inspections.append(args)
                if len(inspections) == 1:
                    raise subprocess.TimeoutExpired(args, 0.01)
                raise subprocess.CalledProcessError(1, args, stderr="No such container")
            return subprocess.CompletedProcess(args, 0, "", "")

        with patch("fleet.opencode_docker._docker_command", side_effect=command):
            _remove_container("fleet-direct-1")
        self.assertEqual(len(inspections), 2)

    async def test_password_and_config_reach_docker_only_through_its_environment(self):
        runs = []

        def command(args, _timeout, env=None):
            if args[0] == "run":
                runs.append((args, env))
                raise subprocess.CalledProcessError(125, args, stderr="")
            if args[0] == "inspect":
                raise subprocess.CalledProcessError(1, args, stderr="No such container")
            return subprocess.CompletedProcess(args, 0, "", "")

        with tempfile.TemporaryDirectory() as workspace:
            with patch("fleet.opencode_docker._docker_command", side_effect=command):
                with self.assertRaises(subprocess.CalledProcessError):
                    await start_opencode_worker(workspace, '{"model": "m"}', health_timeout=5)
        args, env = runs[0]
        self.assertEqual(env["OPENCODE_CONFIG_CONTENT"], '{"model": "m"}')
        self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")
        self.assertIn("PYTHONDONTWRITEBYTECODE", args)
        self.assertTrue(env["OPENCODE_SERVER_PASSWORD"])
        self.assertNotIn(env["OPENCODE_SERVER_PASSWORD"], " ".join(args))
        self.assertNotIn('{"model": "m"}', args)
        self.assertEqual(args[args.index("OPENCODE_SERVER_PASSWORD") - 1], "--env")
        self.assertEqual(args[args.index("--ulimit") + 1], "core=0")

    async def test_the_gitea_catalog_url_reaches_the_worker(self):
        runs = []

        def command(args, _timeout, env=None):
            if args[0] == "run":
                runs.append((args, env))
                raise subprocess.CalledProcessError(125, args, stderr="")
            if args[0] == "inspect":
                raise subprocess.CalledProcessError(1, args, stderr="No such container")
            return subprocess.CompletedProcess(args, 0, "", "")

        with tempfile.TemporaryDirectory() as workspace, \
                patch.dict(os.environ, {"FLEET_CATALOG_URL": "http://172.17.0.1:8792"}), \
                patch("fleet.opencode_docker._docker_command", side_effect=command):
            with self.assertRaises(subprocess.CalledProcessError):
                await start_opencode_worker(workspace, '{"model": "m"}', health_timeout=5)
        args, env = runs[0]
        self.assertEqual(env["FLEET_CATALOG_URL"], "http://172.17.0.1:8792")
        self.assertEqual(args[args.index("FLEET_CATALOG_URL") - 1], "--env")

    async def _run_args(self, skills_dir: str) -> list[str]:
        runs = []

        def command(args, _timeout, env=None):
            if args[0] == "run":
                runs.append(args)
                raise subprocess.CalledProcessError(125, args, stderr="")
            if args[0] == "inspect":
                raise subprocess.CalledProcessError(1, args, stderr="No such container")
            return subprocess.CompletedProcess(args, 0, "", "")

        with tempfile.TemporaryDirectory() as workspace, \
                patch.dict(os.environ, {"FLEET_SKILLS_DIR": skills_dir}), \
                patch("fleet.opencode_docker._docker_command", side_effect=command), \
                patch("builtins.print"):
            with self.assertRaises(subprocess.CalledProcessError):
                await start_opencode_worker(workspace, '{"model": "m"}', health_timeout=5)
        return runs[0]

    async def test_shared_skills_are_mounted_read_only_where_opencode_finds_them(self):
        with tempfile.TemporaryDirectory() as skills:
            args = await self._run_args(skills)
            source = Path(skills).resolve()
        self.assertEqual(isolation.OPENCODE_SKILLS_MOUNT, "/home/worker/.agents/skills")
        self.assertIn(f"type=bind,src={source},dst={isolation.OPENCODE_SKILLS_MOUNT},readonly", args)
        # Mounted before the image name, so docker reads it as an option.
        self.assertLess(args.index(f"type=bind,src={source},dst={isolation.OPENCODE_SKILLS_MOUNT},readonly"),
                        args.index("--entrypoint"))

    async def test_opencode_serves_under_a_group_writable_umask(self):
        with tempfile.TemporaryDirectory() as directory:
            args = await self._run_args(str(Path(directory) / "absent"))
        self.assertEqual(args[args.index("--entrypoint") + 1], "/bin/sh")
        self.assertEqual(args[-2:], ["-c", SERVE_COMMAND])
        self.assertTrue(SERVE_COMMAND.startswith("umask 0007; "))
        self.assertIn("git config --global --add safe.directory /workspace; ", SERVE_COMMAND)
        self.assertIn("; exec opencode serve ", SERVE_COMMAND)
        self.assertIn("--hostname 0.0.0.0 --port 4096", SERVE_COMMAND)

    async def test_missing_skills_checkout_launches_without_the_mount(self):
        with tempfile.TemporaryDirectory() as directory:
            args = await self._run_args(str(Path(directory) / "absent"))
        self.assertNotIn("readonly", " ".join(args))

    async def test_timed_out_launch_reports_unconfirmed_cleanup(self):
        def command(args, _timeout, _env=None):
            if args[0] == "run":
                raise subprocess.TimeoutExpired(args, 0.1)
            if args[0] == "inspect":
                raise subprocess.CalledProcessError(1, args, stderr="No such container")
            return subprocess.CompletedProcess(args, 0, "", "")

        with tempfile.TemporaryDirectory() as workspace:
            with patch("fleet.opencode_docker._docker_command", side_effect=command):
                with self.assertRaises(OpenCodeCleanupUnconfirmed) as caught:
                    await start_opencode_worker(workspace, "{}", health_timeout=0.1)
        self.assertTrue(caught.exception.container.startswith("fleet-opencode-"))
        # The name outlives this process so a later reap pass can remove it.
        noted = json.loads(opencode_docker.unconfirmed_path().read_text())
        self.assertIn(caught.exception.container, noted)

    async def test_cancellation_during_uncertain_cleanup_keeps_container_identity(self):
        entered = threading.Event()
        release = threading.Event()

        def timed_out_run(_args, _timeout, _env=None):
            raise subprocess.TimeoutExpired("docker run", 0.1)

        def cleanup(_name):
            entered.set()
            release.wait(5)

        with tempfile.TemporaryDirectory() as workspace:
            with patch("fleet.opencode_docker._docker_command", side_effect=timed_out_run), patch(
                "fleet.opencode_docker._remove_container", side_effect=cleanup
            ):
                starting = asyncio.create_task(start_opencode_worker(workspace, "{}"))
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                starting.cancel()
                release.set()
                with self.assertRaises(OpenCodeCleanupUnconfirmed) as caught:
                    await starting
        self.assertTrue(caught.exception.container.startswith("fleet-opencode-"))

    async def test_cancelled_launch_waits_then_removes_container(self):
        entered = threading.Event()
        release = threading.Event()
        removed = []

        def delayed_run(_args, _timeout, _env=None):
            entered.set()
            release.wait(5)

        with tempfile.TemporaryDirectory() as workspace:
            with patch("fleet.opencode_docker._docker_command", side_effect=delayed_run), patch(
                "fleet.opencode_docker._remove_container", side_effect=removed.append
            ):
                starting = asyncio.create_task(start_opencode_worker(workspace, "{}"))
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                starting.cancel()
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await starting
        self.assertEqual(len(removed), 1)
        self.assertTrue(removed[0].startswith("fleet-opencode-"))

    async def test_cancelled_stop_waits_for_removal_proof(self):
        entered = threading.Event()
        release = threading.Event()
        completed = []

        def delayed_stop(name):
            entered.set()
            release.wait(5)
            completed.append(name)

        worker = OpenCodeDockerWorker("fleet-opencode-test", "http://127.0.0.1:1", "secret")
        with patch("fleet.opencode_docker._remove_container", side_effect=delayed_stop):
            stopping = asyncio.create_task(worker.stop())
            self.assertTrue(await asyncio.to_thread(entered.wait, 5))
            stopping.cancel()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await stopping
        self.assertEqual(completed, ["fleet-opencode-test"])


class _FakeClock:
    """Stands in for the module's time: Docker calls advance it, nothing sleeps."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class RemovalDeadlineTests(unittest.TestCase):
    """_remove_container on a slow daemon: per-call hang guards inside one hard limit (vap-djry)."""

    def setUp(self):
        self.clock = _FakeClock()
        self.calls = []  # (verb, timeout given, started at)
        clock = patch.object(opencode_docker, "time", self.clock)
        clock.start()
        self.addCleanup(clock.stop)

    def docker(self, reply):
        """A fake CLI; *reply(verb, n)* gives (seconds it takes, outcome). n counts that verb."""
        counts = {}

        def command(args, timeout, _env=None):
            verb = args[0]
            counts[verb] = counts.get(verb, 0) + 1
            self.calls.append((verb, timeout, self.clock.now))
            seconds, outcome = reply(verb, counts[verb])
            if timeout <= 0 or seconds > timeout:
                self.clock.now += max(timeout, 0)
                raise subprocess.TimeoutExpired([isolation.DOCKER, verb], timeout)
            self.clock.now += seconds
            if outcome == "absent":
                raise subprocess.CalledProcessError(1, args, stderr="Error: No such container: x")
            return subprocess.CompletedProcess(args, 0, "[{}]" if verb == "inspect" else "", "")

        return patch("fleet.opencode_docker._docker_command", side_effect=command)

    def test_slow_daemon_that_answers_is_given_a_fresh_guard_per_call(self):
        # The evidence host: rm took longer than the old 6 s and inspect longer than 2 s.
        def reply(verb, n):
            if verb == "rm":
                return 10, "ok"
            return 8, "present" if n == 1 else "absent"

        with self.docker(reply):
            _remove_container("fleet-opencode-slow")
        self.assertEqual([c[0] for c in self.calls], ["rm", "inspect", "rm", "inspect"])
        # Each call after a reply gets the whole step guard, not what a fixed total left.
        self.assertEqual(self.calls[1][1], opencode_docker.REMOVE_STEP_GUARD)
        self.assertLessEqual(self.clock.now - 1000, opencode_docker.REMOVE_LIMIT)

    def test_rm_and_inspect_each_time_out_once_then_absence_is_proved(self):
        def reply(verb, n):
            if n == 1:
                return 60, None  # hangs past its guard
            return 1, "absent"

        with self.docker(reply):
            _remove_container("fleet-opencode-once")
        self.assertEqual([c[0] for c in self.calls], ["rm", "inspect", "inspect"])
        # A timed-out rm proves nothing, so it is not repeated until inspect sees the container.
        self.assertEqual(self.calls[0][1], opencode_docker.REMOVE_STEP_GUARD)
        self.assertEqual(self.calls[1][1], opencode_docker.REMOVE_STEP_GUARD)
        self.assertLessEqual(self.clock.now - 1000, opencode_docker.REMOVE_LIMIT)

    def test_container_still_landing_is_removed_again(self):
        # The first rm answers before a slow create commits; inspect then finds it.
        def reply(verb, n):
            if verb == "inspect":
                return .1, "present" if n == 1 else "absent"
            return .1, "ok"

        with self.docker(reply):
            _remove_container("fleet-opencode-late")
        self.assertEqual([c[0] for c in self.calls], ["rm", "inspect", "rm", "inspect"])

    def test_hung_daemon_is_reported_unconfirmed_by_the_hard_limit(self):
        with self.docker(lambda verb, n: (3600, None)):
            with self.assertRaises(OpenCodeCleanupUnconfirmed) as caught:
                _remove_container("fleet-opencode-hung")
        self.assertIn("timed out", str(caught.exception))
        self.assertTrue(all(c[1] <= opencode_docker.REMOVE_STEP_GUARD for c in self.calls))
        self.assertLessEqual(self.clock.now - 1000, opencode_docker.REMOVE_LIMIT + 0.2)
        self.assertIn("fleet-opencode-hung", json.loads(opencode_docker.unconfirmed_path().read_text()))

    def test_container_that_never_goes_is_reported_by_the_hard_limit(self):
        with self.docker(lambda verb, n: (.5, "present" if verb == "inspect" else "ok")):
            with self.assertRaises(OpenCodeCleanupUnconfirmed) as caught:
                _remove_container("fleet-opencode-stuck")
        self.assertIn("still exists", str(caught.exception))
        self.assertLessEqual(self.clock.now - 1000, opencode_docker.REMOVE_LIMIT + 0.2)
        self.assertGreater(sum(c[0] == "rm" for c in self.calls), 1)

    def test_definite_inspect_error_raises_at_once(self):
        def command(args, _timeout, _env=None):
            if args[0] == "inspect":
                raise subprocess.CalledProcessError(1, args, stderr="permission denied")
            return subprocess.CompletedProcess(args, 0, "", "")

        with patch("fleet.opencode_docker._docker_command", side_effect=command):
            with self.assertRaises(OpenCodeCleanupUnconfirmed) as caught:
                _remove_container("fleet-opencode-denied")
        self.assertIn("permission denied", str(caught.exception))
        self.assertEqual(self.clock.now, 1000.0)


class OpenCodeWorkerStopDeadlineTests(unittest.IsolatedAsyncioTestCase):
    async def test_stop_succeeds_on_a_daemon_slower_than_the_old_fixed_deadline(self):
        """The vap-djry failure: stop() raised once rm and inspect outlasted 6 s and 2 s."""
        clock = _FakeClock()
        inspections = []

        def command(args, timeout, _env=None):
            seconds = 9 if args[0] == "rm" else 4
            self.assertGreaterEqual(timeout, seconds)
            clock.now += seconds
            if args[0] == "inspect":
                inspections.append(args)
                raise subprocess.CalledProcessError(1, args, stderr="No such container")
            return subprocess.CompletedProcess(args, 0, "", "")

        worker = OpenCodeDockerWorker("fleet-opencode-loaded", "http://127.0.0.1:1", "secret")
        with patch.object(opencode_docker, "time", clock), patch(
                "fleet.opencode_docker._docker_command", side_effect=command):
            await worker.stop()
        self.assertEqual(len(inspections), 1)


class ReconcileUnconfirmedTests(unittest.TestCase):
    """reconcile_unconfirmed against a fake daemon on a fake clock: nothing sleeps."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "state" / "unconfirmed.json"
        env = patch.dict(os.environ, {"FLEET_OPENCODE_UNCONFIRMED": str(self.path)})
        env.start()
        self.addCleanup(env.stop)
        self.clock = _FakeClock()
        clock = patch.object(opencode_docker, "time", self.clock)
        clock.start()
        self.addCleanup(clock.stop)
        self.settled_age = self.clock.now - opencode_docker.SETTLE_SECONDS - 1

    def reconcile(self, noted, behaviour, **kwargs):
        """*behaviour(name)* is "absent", "present", "hung" or a CalledProcessError."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(noted))
        removed = []

        def command(args, timeout, _env=None):
            verb, name = args[0], args[-1]
            if verb == "rm":
                removed.append(name)
            outcome = behaviour(name)
            if outcome == "hung" or timeout <= 0:
                self.clock.now += max(timeout, 0)
                raise subprocess.TimeoutExpired(["docker", verb], timeout)
            self.clock.now += .1
            if verb == "rm":
                return subprocess.CompletedProcess(args, 0, "", "")
            if isinstance(outcome, subprocess.CalledProcessError):
                raise outcome
            if outcome == "absent":
                raise subprocess.CalledProcessError(1, args, stderr="No such container")
            return subprocess.CompletedProcess(args, 0, "[{}]", "")

        started = self.clock.now
        with patch("fleet.opencode_docker._docker_command", side_effect=command), \
                patch("builtins.print"):
            settled = opencode_docker.reconcile_unconfirmed(**kwargs)
        self.elapsed = self.clock.now - started
        return settled, removed, json.loads(self.path.read_text())

    def test_absent_names_are_forgotten_only_after_creation_could_land(self):
        old, fresh = "fleet-opencode-old", "fleet-opencode-fresh"
        settled, removed, left = self.reconcile(
            {old: self.settled_age, fresh: self.clock.now}, lambda name: "absent")
        self.assertEqual(settled, [old])
        self.assertEqual(sorted(removed), [fresh, old])
        self.assertEqual(list(left), [fresh])

    def test_names_wait_while_docker_is_unanswered(self):
        name = "fleet-opencode-stuck"
        settled, removed, left = self.reconcile({name: self.settled_age}, lambda name: "hung")
        self.assertEqual(settled, [])
        self.assertEqual(removed, [name])
        self.assertEqual(left, {name: self.settled_age})

    def test_hung_daemon_stops_the_pass_after_one_removal(self):
        """vap-0b71: N names on a hung daemon used to block the reap for N * REMOVE_LIMIT."""
        noted = {f"fleet-opencode-n{i}": self.settled_age for i in range(10)}
        settled, removed, left = self.reconcile(noted, lambda name: "hung")
        self.assertEqual(settled, [])
        self.assertEqual(removed, ["fleet-opencode-n0"])
        self.assertLessEqual(self.elapsed, opencode_docker.REMOVE_LIMIT + 1)
        self.assertEqual(left, noted)  # Every name is still noted for the next pass.

    def test_daemon_that_hangs_midway_keeps_the_rest_noted(self):
        names = [f"fleet-opencode-n{i}" for i in range(4)]
        noted = {name: self.settled_age for name in names}
        settled, removed, left = self.reconcile(
            noted, lambda name: "absent" if name == names[0] else "hung")
        self.assertEqual(settled, [names[0]])
        self.assertEqual(removed, names[:2])
        self.assertEqual(left, {name: self.settled_age for name in names[1:]})

    def test_a_container_that_answers_but_stays_does_not_stop_the_pass(self):
        # Docker replies, so the daemon is not hung: later names are still tried.
        stuck, gone = "fleet-opencode-a-stuck", "fleet-opencode-b-gone"
        settled, removed, left = self.reconcile(
            {stuck: self.settled_age, gone: self.settled_age},
            lambda name: "present" if name == stuck else "absent")
        self.assertEqual(settled, [gone])
        self.assertIn(gone, removed)
        self.assertEqual(left, {stuck: self.settled_age})

    def test_definite_inspect_error_does_not_stop_the_pass(self):
        denied, gone = "fleet-opencode-a-denied", "fleet-opencode-b-gone"
        error = subprocess.CalledProcessError(1, ["docker", "inspect"], stderr="permission denied")
        settled, removed, left = self.reconcile(
            {denied: self.settled_age, gone: self.settled_age},
            lambda name: error if name == denied else "absent")
        self.assertEqual(settled, [gone])
        self.assertEqual(left, {denied: self.settled_age})

    def test_total_budget_bounds_a_pass_of_slow_answered_removals(self):
        # Each stuck container answers but holds out for REMOVE_LIMIT; the budget
        # stops the pass instead of running REMOVE_LIMIT per name.
        noted = {f"fleet-opencode-n{i}": self.settled_age for i in range(6)}
        settled, removed, left = self.reconcile(noted, lambda name: "present")
        self.assertEqual(settled, [])
        self.assertLessEqual(self.elapsed, opencode_docker.RECONCILE_BUDGET + 1)
        self.assertEqual(sorted(set(removed)), sorted(noted)[:2])
        self.assertEqual(left, noted)

    def test_budget_too_small_for_one_removal_touches_nothing(self):
        noted = {"fleet-opencode-x": self.settled_age}
        settled, removed, left = self.reconcile(noted, lambda name: "absent",
                                                budget=opencode_docker.REMOVE_LIMIT - 1)
        self.assertEqual((settled, removed, left), ([], [], noted))

    def test_foreign_names_are_dropped_without_touching_docker(self):
        settled, removed, left = self.reconcile(
            {"postgres": 0, "fleet-opencode-x; rm": 0}, lambda name: "absent")
        self.assertEqual((settled, removed, left), ([], [], {}))

    def test_no_file_means_no_docker_calls(self):
        with patch("fleet.opencode_docker._docker_command") as command:
            self.assertEqual(opencode_docker.reconcile_unconfirmed(), [])
        command.assert_not_called()
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
