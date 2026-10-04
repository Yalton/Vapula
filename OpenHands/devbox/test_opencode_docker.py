"""Opt-in production-boundary check for a real isolated OpenCode worker."""

import asyncio
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from fleet import isolation
from fleet.opencode_config import local_model_config
from fleet.opencode_docker import OpenCodeDockerWorker, OpenCodeCleanupUnconfirmed, _docker_command, _remove_container, start_opencode_worker


@unittest.skipUnless(
    shutil.which("docker") and os.environ.get("FLEET_TEST_OPENCODE_IMAGE")
    and os.environ.get("FLEET_TEST_OLLAMA_URL"),
    "requires Docker image and FLEET_TEST_OLLAMA_URL",
)
class OpenCodeDockerTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_container_session_events_and_model_reply(self):
        model = os.environ.get("FLEET_TEST_OLLAMA_MODEL", "qwen2.5-coder:7b")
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
        self.assertTrue(env["OPENCODE_SERVER_PASSWORD"])
        self.assertNotIn(env["OPENCODE_SERVER_PASSWORD"], " ".join(args))
        self.assertNotIn('{"model": "m"}', args)
        self.assertEqual(args[args.index("OPENCODE_SERVER_PASSWORD") - 1], "--env")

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


if __name__ == "__main__":
    unittest.main()
