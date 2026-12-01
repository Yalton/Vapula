"""Real OpenCode worker, Vapula event store, and confirmed cleanup.

The live OpenCodeRuntimeTests run only when FLEET_TEST_OPENCODE_IMAGE (a built
worker image) and FLEET_TEST_OLLAMA_URL (an OpenAI-compatible model endpoint)
are set; FLEET_TEST_OLLAMA_MODEL names the model. FLEET_TEST_TURN_TIMEOUT is
how many seconds to wait for a worker turn to finish (default 300); raise it
when the shared model endpoint is busy.
"""

import asyncio
from contextlib import closing
import os
import secrets
import subprocess
from pathlib import Path
import json
import tempfile
import time
import unittest
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import fleet_test_guard
from fleet import isolation
from fleet.harness_contract import TurnOutcome
from fleet.opencode_docker import OpenCodeDockerWorker
from vapula import config, engine, server
from vapula.config import Config, Contact
from vapula.opencode_runtime import OpenCodeRuntime, _Session
from vapula.store import Store, now as store_now

# Seconds a live test waits for a model turn to finish. A shared endpoint under
# load can take minutes, so this is generous and adjustable.
TURN_TIMEOUT = float(os.environ.get("FLEET_TEST_TURN_TIMEOUT", "300"))


class OpenCodeRecoveryTests(unittest.TestCase):
    def setUp(self):
        # Engine steps stop fixture containers; never let them reach docker.
        fleet_test_guard.install(self.addCleanup)

    def test_fixture_container_cleanup_never_reaches_docker(self):
        self.assertTrue(fleet_test_guard.active())

    def test_failed_delivery_write_never_queues_or_publishes(self):
        with tempfile.TemporaryDirectory() as temp:
            store = Store(Path(temp) / "messenger.db")
            thread_id = store.create_direct("local", "lab/repo", "task")
            attempt_id = store.new_attempt(thread_id, "main", str(Path(temp) / "workspace"),
                                           "local", runtime="opencode")
            store.update_attempt(attempt_id, container="fleet-direct-steeringfixture")
            store.set_state(thread_id, "running")
            message_id = store.add_message(thread_id, "steer once")
            runtime = OpenCodeRuntime(store, model="unused", base_url="http://127.0.0.1:1/v1")
            cfg = Config((Contact("local", "Local", "local", None, ("direct",)),),
                         ("lab/repo",), "password-hash")
            eng = engine.Engine(store, cfg, MagicMock(), MagicMock(), workspace_root=Path(temp),
                                token="test", opencode_runtime=runtime)
            harness = MagicMock()
            harness.stop_execution = AsyncMock()
            harness.run_prompt = AsyncMock(return_value=TurnOutcome(success=True))
            harness.client.aclose = AsyncMock()
            session = _Session(MagicMock(), harness, thread_id, attempt_id, 0, 0)
            session.accepting = True

            async def install():
                runtime._sessions["fleet-direct-steeringfixture"] = session

            async def count_queue():
                return session.messages.qsize()

            original_mark = store.mark_delivered
            calls = 0

            def flaky_mark(*args):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise OSError("temporary database write failure")
                return original_mark(*args)

            try:
                runtime._call(install())
                with patch.object(store, "mark_delivered", side_effect=flaky_mark):
                    self.assertFalse(eng._deliver_pending(store.thread(thread_id), store.attempt(attempt_id)))
                    self.assertEqual(runtime._call(count_queue()), 0)
                    runtime._call(runtime._work(session, ("initial", "task")))
                    with patch.object(runtime, "stop"), patch("fleet.isolation.reclaim_candidate"):
                        eng.step(store.thread(thread_id))
                self.assertEqual(runtime._call(count_queue()), 0)
                self.assertIsNone(store.messages(thread_id)[0]["attempt_id"])
                self.assertEqual(store.current_attempt(thread_id)["status"], "ERROR")
                self.assertEqual(store.thread(thread_id)["state"], "queued")
                self.assertNotEqual(store.thread(thread_id)["state"], "publishing")
                self.assertEqual(message_id, 1)
            finally:
                runtime.close()

    def test_committed_claim_before_restart_replays_without_publishing(self):
        with tempfile.TemporaryDirectory() as temp:
            store = Store(Path(temp) / "messenger.db")
            thread_id = store.create_direct("local", "lab/repo", "task")
            attempt_id = store.new_attempt(thread_id, "main", str(Path(temp) / "workspace"),
                                           "local", runtime="opencode")
            store.update_attempt(attempt_id, container="fleet-direct-claimedfixture",
                                 endpoint="http://127.0.0.1:1", key="secret", conversation="ses_old")
            message_id = store.add_message(thread_id, "apply this instruction")
            store.mark_delivered(message_id, attempt_id)
            store.set_state(thread_id, "running")
            runtime = OpenCodeRuntime(store, model="unused", base_url="http://127.0.0.1:1/v1")
            cfg = Config((Contact("local", "Local", "local", None, ("direct",)),),
                         ("lab/repo",), "password-hash")
            eng = engine.Engine(store, cfg, MagicMock(), MagicMock(), workspace_root=Path(temp),
                                token="test", opencode_runtime=runtime)
            try:
                with patch("fleet.isolation.reclaim_candidate"):
                    eng.step(store.thread(thread_id))
                self.assertEqual(store.current_attempt(thread_id)["status"], "ERROR")
                self.assertNotEqual(store.thread(thread_id)["state"], "publishing")
                self.assertEqual([m["text"] for m in eng._delivered(store.thread(thread_id))],
                                 ["apply this instruction"])
                self.assertEqual(store.pending_messages(thread_id), [])
            finally:
                runtime.close()

    def test_abort_error_does_not_submit_queued_steering(self):
        with tempfile.TemporaryDirectory() as temp:
            store = Store(Path(temp) / "messenger.db")
            thread_id = store.create_direct("local", "lab/repo", "task")
            attempt_id = store.new_attempt(thread_id, "main", str(Path(temp) / "workspace"),
                                           "local", runtime="opencode")
            store.update_attempt(attempt_id, container="fleet-direct-abortfixture")
            store.set_state(thread_id, "running")
            message_id = store.add_message(thread_id, "steer")
            runtime = OpenCodeRuntime(store, model="unused", base_url="http://127.0.0.1:1/v1")
            harness = MagicMock()
            harness.run_prompt = AsyncMock(side_effect=RuntimeError("abort was not acknowledged"))
            harness.stop_execution = AsyncMock()
            harness.client.aclose = AsyncMock()
            session = _Session(MagicMock(), harness, thread_id, attempt_id, 0, 0)
            session.accepting = True

            async def run():
                runtime._sessions["fleet-direct-abortfixture"] = session
                session.messages.put_nowait((f"messenger-{message_id}", "steer"))
                await runtime._work(session, ("initial", "task"))

            try:
                store.mark_delivered(message_id, attempt_id)
                runtime._call(run())
                self.assertEqual(harness.run_prompt.await_count, 1)
                self.assertEqual(store.attempt(attempt_id)["status"], "ERROR")
                self.assertEqual(session.messages.qsize(), 1)
                self.assertNotEqual(store.thread(thread_id)["state"], "publishing")
            finally:
                runtime.close()

    def test_restarted_unsettled_attempt_cannot_publish(self):
        with tempfile.TemporaryDirectory() as temp:
            store = Store(Path(temp) / "messenger.db")
            thread_id = store.create_direct("local", "lab/repo", "task")
            attempt_id = store.new_attempt(thread_id, "main", str(Path(temp) / "workspace"),
                                           "local", runtime="opencode")
            store.update_attempt(attempt_id, container="fleet-direct-interruptedfixture",
                                 endpoint="http://127.0.0.1:1", key="secret", conversation="ses_old")
            store.add_events(thread_id, [{"id": "event-before-restart", "type": "token", "content": "work"}])
            store.set_state(thread_id, "running")
            runtime = OpenCodeRuntime(store, model="unused", base_url="http://127.0.0.1:1/v1")
            cfg = Config((Contact("local", "Local", "local", None, ("direct",)),),
                         ("lab/repo",), "password-hash")
            eng = engine.Engine(store, cfg, MagicMock(), MagicMock(), workspace_root=Path(temp),
                                token="test", opencode_runtime=runtime)
            try:
                with patch("fleet.isolation.reclaim_candidate"):
                    eng.step(store.thread(thread_id))
                self.assertNotEqual(store.thread(thread_id)["state"], "publishing")
                self.assertEqual(store.current_attempt(thread_id)["status"], "ERROR")
                self.assertEqual(store.events(thread_id)[0]["event"]["id"], "event-before-restart")
            finally:
                runtime.close()


def _give_back_workspace(workspace):
    """Chown a worker-written checkout back to the test UID through Docker.

    The dev host running these live tests has Docker but not the service sudo
    rule that isolation.reclaim_candidate uses, so settlement and cleanup would
    fail on any file the worker wrote. A root container can do the chown.
    """
    subprocess.run(["docker", "run", "--rm", "--user", "0:0", "--mount",
                    f"type=bind,src={workspace},dst=/w", "--entrypoint", "chown",
                    os.environ["FLEET_TEST_OPENCODE_IMAGE"], "-R",
                    f"{os.getuid()}:{os.getgid()}", "/w"], check=True,
                   capture_output=True, text=True)


@unittest.skipUnless(os.environ.get("FLEET_TEST_OPENCODE_IMAGE") and os.environ.get("FLEET_TEST_OLLAMA_URL"),
                     "requires a built worker image and local model endpoint "
                     "(FLEET_TEST_OPENCODE_IMAGE, FLEET_TEST_OLLAMA_URL; optional "
                     "FLEET_TEST_OLLAMA_MODEL, FLEET_TEST_TURN_TIMEOUT)")
class OpenCodeRuntimeTests(unittest.TestCase):
    def test_api_quota_checkpoint_restarts_with_real_local_worker(self):
        from fleet.settings import ResolvedEngine
        from fleet.isolation import Worker

        class AutoConfig(Config):
            def engine_for(self, agent, provider):
                return (ResolvedEngine("opencode", "local", os.environ["FLEET_TEST_OLLAMA_MODEL"],
                                       os.environ["FLEET_TEST_OLLAMA_URL"])
                        if provider == "local" else ResolvedEngine("claude-code", "claude", "opus"))

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            repo.mkdir()
            env = dict(os.environ, GIT_AUTHOR_NAME="Fleet", GIT_AUTHOR_EMAIL="fleet@example.invalid",
                       GIT_COMMITTER_NAME="Fleet", GIT_COMMITTER_EMAIL="fleet@example.invalid")
            for args in (("init", "-q", "-b", "integration"), ("add", "-A"),
                         ("commit", "-q", "--allow-empty", "-m", "initial")):
                subprocess.run(["git", "-C", str(repo), *args], check=True, env=env,
                               capture_output=True, text=True)
            store = Store(root / "messenger.db")
            cfg = AutoConfig((Contact("auto", "Nova", "frontier", None, ("direct",),
                                      local_fallback=True),), ("lab/repo",), config.hash_password("pw"), 1)
            git = MagicMock()
            git.settings.return_value = {"integration_branch": "integration", "verify_command": "true",
                                         "broker_budget": 1000, "broker_deadline_seconds": 60}
            git.clone_url.return_value = str(repo)
            cap = MagicMock()
            cap.decide.return_value = ("claude", "")
            wake = threading.Event()
            eng = engine.Engine(store, cfg, git, cap, workspace_root=root / "work", token="test",
                                wake=wake, beads=False)
            app = server.App(cfg, store, eng, wake=wake, ui_dir=None)
            status, headers, _ = app.handle("POST", "/login", {"Content-Type": "application/json"},
                                            json.dumps({"password": "pw"}).encode())
            self.assertEqual(status, 200)
            cookie = headers["Set-Cookie"].split(";")[0]
            status, _, payload = app.handle("POST", "/api/contacts/auto/threads",
                                            {"Content-Type": "application/json", "Cookie": cookie},
                                            json.dumps({"repo": "lab/repo",
                                                        "instruction": "Finish calc.py so add(a, b) returns a + b."}).encode())
            self.assertEqual(status, 201)
            tid = json.loads(payload)["id"]
            fake = Worker("fleet-direct-frontierfixture", "http://unused", "key", "conversation")
            with patch("fleet.launch.start", return_value=(fake, "")), \
                 patch("fleet.isolation.new_direct_name", return_value=fake.container):
                eng.step(store.thread(tid))
            first = store.current_attempt(tid)
            Path(first["workspace"], "calc.py").write_text("def add(a, b):\n    return a\n")
            store.add_events(tid, [{"id": "real-local-quota", "type": "error",
                                    "error": "You've hit your usage limit"}])
            cap.decide.return_value = ("local", "both providers full")
            with patch.object(eng, "worker_status", return_value="ERROR"), \
                 patch("fleet.launch.stop_and_revoke"), \
                 patch("vapula.worker_events.fetch_events", return_value=[]):
                eng.step(store.thread(tid))
            self.assertEqual(store.attempt(first["id"])["status"], "quota-switch")

            runtime = OpenCodeRuntime(store, wake=wake, model=os.environ["FLEET_TEST_OLLAMA_MODEL"],
                                      base_url=os.environ["FLEET_TEST_OLLAMA_URL"],
                                      image=os.environ["FLEET_TEST_OPENCODE_IMAGE"], network="bridge")
            try:
                resumed = engine.Engine(store, cfg, git, cap, workspace_root=root / "work", token="test",
                                        wake=wake, beads=False, opencode_runtime=runtime)
                resumed.recover()
                resumed.step(store.thread(tid))
                successor = store.current_attempt(tid)
                self.assertEqual((successor["provider"], successor["continuation_of"]),
                                 ("local", first["id"]))
                deadline = time.monotonic() + TURN_TIMEOUT
                while time.monotonic() < deadline and not runtime.status(successor):
                    time.sleep(0.2)
                self.assertEqual(runtime.status(successor), "FINISHED")
                self.assertIn("a + b", Path(successor["workspace"], "calc.py").read_text())
                _give_back_workspace(successor["workspace"])
                resumed.step(store.thread(tid))
                self.assertEqual(store.thread(tid)["state"], "publishing")
                self.assertTrue(any("local model" in r["event"].get("text", "")
                                    for r in store.events(tid)))
            finally:
                latest = store.current_attempt(tid)
                if latest and isolation.container_state(latest["container"]):
                    runtime.stop(latest)
                runtime.close()

    def test_real_worker_events_are_durable_after_stop(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp) / "workspace"
            workspace.mkdir()
            isolation.make_worker_writable(workspace)
            store = Store(Path(temp) / "messenger.db")
            thread_id = store.create_direct("local", "lab/repo", "Reply READY")
            attempt_id = store.new_attempt(thread_id, "main", str(workspace), "local", runtime="opencode")
            # A separate Vapula store may reap its own fleet-direct-* names
            # on this shared Docker daemon. Give the isolated test its own name.
            name = "fleet-opencode-test-" + secrets.token_hex(8)
            store.update_attempt(attempt_id, container=name)
            runtime = OpenCodeRuntime(
                store, model=os.environ.get("FLEET_TEST_OLLAMA_MODEL", "test-mini-model:7b"),
                base_url=os.environ["FLEET_TEST_OLLAMA_URL"],
                image=os.environ["FLEET_TEST_OPENCODE_IMAGE"], network="bridge",
            )
            try:
                worker = runtime.launch(str(workspace), name)
                store.update_attempt(attempt_id, endpoint=worker.endpoint, key=worker.key,
                                     conversation=worker.conversation, stage="launched")
                attempt = store.attempt(attempt_id)
                runtime.start_turn(attempt, "Reply exactly READY.")
                deadline = time.monotonic() + TURN_TIMEOUT
                while time.monotonic() < deadline and not runtime.status(attempt):
                    time.sleep(0.1)
                self.assertEqual(runtime.status(attempt), "FINISHED")
                rows = store.events(thread_id)
                self.assertTrue(any(row["event"].get("type") == "token" for row in rows))
                self.assertEqual(sum(row["event"].get("type") == "execution_complete" for row in rows), 1)
                runtime.stop(attempt)
                self.assertEqual(isolation.container_state(name), "")
                self.assertTrue(store.events(thread_id))
            finally:
                if isolation.container_state(name):
                    runtime.stop(store.attempt(attempt_id))
                runtime.close()

    def test_api_thread_launches_worker_and_persists_steering(self):
        from fleet.settings import ResolvedEngine

        class LocalConfig(Config):
            def engine_for(self, agent, provider):
                if agent == "local" and provider == "local":
                    return ResolvedEngine("opencode", "local", os.environ["FLEET_TEST_OLLAMA_MODEL"],
                                          os.environ["FLEET_TEST_OLLAMA_URL"])
                return super().engine_for(agent, provider)

        with tempfile.TemporaryDirectory() as temp:
            store = Store(Path(temp) / "messenger.db")
            wake = threading.Event()
            runtime = OpenCodeRuntime(
                store, wake=wake, model=os.environ.get("FLEET_TEST_OLLAMA_MODEL", "test-mini-model:7b"),
                base_url=os.environ["FLEET_TEST_OLLAMA_URL"],
                image=os.environ["FLEET_TEST_OPENCODE_IMAGE"], network="bridge",
            )
            cfg = LocalConfig((Contact("local", "Local", "local", None, ("direct",)),),
                              ("lab/repo",), config.hash_password("pw"), 1)
            git = MagicMock()
            git.settings.return_value = {"integration_branch": "integration", "verify_command": "true",
                                         "broker_budget": 10, "broker_deadline_seconds": 60}
            git.clone_url.return_value = "unused-test-fixture"
            capacity = MagicMock()
            capacity.decide.return_value = ("local", "")
            eng = engine.Engine(store, cfg, git, capacity, workspace_root=Path(temp), token="test-token",
                                wake=wake, beads=True, opencode_runtime=runtime)
            app = server.App(cfg, store, eng, wake=wake, ui_dir=None)

            def call(method, path, body=None, cookie=""):
                headers = {"Content-Type": "application/json", "Cookie": cookie}
                status, reply_headers, payload = app.handle(
                    method, path, headers, json.dumps(body).encode() if body is not None else b""
                )
                return status, reply_headers, json.loads(payload or b"null")

            status, headers, _ = call("POST", "/login", {"password": "pw"})
            self.assertEqual(status, 200)
            cookie = headers["Set-Cookie"].split(";")[0]
            status, _, thread = call("POST", "/api/contacts/local/threads",
                                     {"repo": "lab/repo", "instruction": "Write 200 numbered lines."}, cookie)
            self.assertEqual(status, 201)
            thread_id = thread["id"]
            # The existing planner owns this transition in production. Enter
            # the planned execution state to exercise the same Local branch.
            store.set_plan(thread_id, 0, [{"title": "Write lines", "description": "Write 200 numbered lines",
                                           "acceptance": "A response is produced"}], "local")
            store.set_state(thread_id, "queued", bead_seq=1)

            def prepare(workdir, _clone, _branch, **_kwargs):
                path = Path(workdir)
                path.mkdir()
                isolation.make_worker_writable(path)
                return path, "fixture-sha"

            try:
                with patch("fleet.recovery.prepare", side_effect=prepare), patch.object(
                    eng, "_head", return_value="fixture-sha"
                ), patch("fleet.isolation.new_direct_name",
                         return_value="fleet-opencode-test-" + secrets.token_hex(8)):
                    eng.step(store.thread(thread_id))
                attempt = store.current_attempt(thread_id)
                self.assertEqual(attempt["runtime"], "opencode")
                self.assertEqual(store.thread(thread_id)["state"], "running",
                                 (store.thread(thread_id)["reason"], attempt["detail"]))

                def session_messages():
                    async def fetch():
                        client = OpenCodeDockerWorker(attempt["container"], attempt["endpoint"],
                                                      attempt["key"]).client()
                        try:
                            return await client.messages(attempt["conversation"])
                        finally:
                            await client.aclose()

                    return asyncio.run(asyncio.wait_for(fetch(), 8))

                def history_summary():
                    try:
                        raw = session_messages()
                    except Exception as exc:
                        return {"read_error": f"{type(exc).__name__}: {exc}"}
                    return [{"id": m.get("info", {}).get("id"),
                             "role": m.get("info", {}).get("role"),
                             "parentID": m.get("info", {}).get("parentID"),
                             "finish": m.get("info", {}).get("finish"),
                             "error": m.get("info", {}).get("error"),
                             "text": [str(p.get("text", ""))[:1000] for p in m.get("parts", [])
                                      if p.get("type") == "text"]} for m in raw]

                def turn_summary():
                    async def inspect():
                        session = runtime._sessions.get(attempt["container"])
                        turn = session.harness._turn if session else None
                        return {"task_done": session.task.done() if session and session.task else None,
                                "task_stack": [f"{frame.f_code.co_name}:{frame.f_lineno}"
                                               for frame in session.task.get_stack(limit=3)]
                                if session and session.task else [],
                                "may_have_submitted": turn.may_have_submitted if turn else None,
                                "abort_requested": turn.abort_requested if turn else None,
                                "abort_done": turn.abort_done.is_set() if turn else None}

                    try:
                        return runtime._call(inspect(), timeout=5)
                    except Exception as exc:
                        return {"read_error": f"{type(exc).__name__}: {exc}"}

                # A steer should interrupt a submitted turn, not cancel before
                # OpenCode has received the original prompt.
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    if any(m.get("info", {}).get("role") == "user" and
                           any("Overall task: Write 200 numbered lines." in p.get("text", "")
                               for p in m.get("parts", []) if p.get("type") == "text")
                           for m in session_messages()):
                        break
                    time.sleep(0.1)
                else:
                    self.fail("initial OpenCode prompt was not submitted before steering")
                status, _, result = call("POST", f"/api/threads/{thread_id}/messages",
                                          {"text": "Stop the earlier task and change no files. "
                                           "Reply with only the word STEERED."}, cookie)
                self.assertEqual(status, 202)
                eng.step(store.thread(thread_id))
                delivered = store.messages(thread_id)
                self.assertEqual(len(delivered), 1)
                self.assertEqual(delivered[0]["attempt_id"], attempt["id"])
                deadline = time.monotonic() + TURN_TIMEOUT
                while time.monotonic() < deadline and not runtime.status(attempt):
                    time.sleep(0.1)
                if runtime.status(attempt) != "FINISHED":
                    logs = subprocess.run(["docker", "logs", "--tail", "25", attempt["container"]],
                                          capture_output=True, text=True)
                    self.fail(str({"events": [r["event"] for r in store.events(thread_id)
                                              if r["event"].get("type") in {"error", "execution_complete"}],
                                   "history": history_summary(), "turn": turn_summary(),
                                   "container": isolation.container_state(attempt["container"]),
                                   "logs": (logs.stdout + logs.stderr)[-2000:]}))
                status, _, body = call("GET", f"/api/threads/{thread_id}/events?after=0", cookie=cookie)
                self.assertEqual(status, 200)
                events = body["items"]
                self.assertTrue(any(row["event"].get("type") == "token" for row in events))
                self.assertEqual(sum(row["event"].get("type") == "execution_complete" for row in events), 2)
                self.assertTrue(any(row["event"].get("messageId") == f"messenger-{delivered[0]['id']}"
                                    for row in events))
                steered = any("STEERED" in str(row["event"].get("content", "")).upper()
                              for row in events if row["event"].get("type") == "token")
                if not steered:
                    self.fail(str({"history": history_summary(), "events": events}))
                last = events[-1]["seq"]
                status, _, page = call("GET", f"/api/threads/{thread_id}/events?after={last}", cookie=cookie)
                self.assertEqual(page["items"], [])
                # Settlement reclaims the checkout with sudo, which this host lacks.
                # If the worker wrote files anyway, hand them back first.
                _give_back_workspace(attempt["workspace"])
                eng.step(store.thread(thread_id))
                self.assertEqual(store.thread(thread_id)["state"], "publishing")
                self.assertEqual(isolation.container_state(attempt["container"]), "")
                self.assertTrue(store.events(thread_id))
            finally:
                attempt = store.current_attempt(thread_id)
                try:
                    if attempt and attempt["container"] and isolation.container_state(attempt["container"]):
                        runtime.stop(attempt)
                    if attempt and attempt["workspace"] and Path(attempt["workspace"]).exists():
                        _give_back_workspace(attempt["workspace"])
                        isolation.reclaim_candidate(attempt["workspace"])
                finally:
                    runtime.close()


class RuntimeModelTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "messenger.db")
        self.runtime = OpenCodeRuntime(self.store, model="default-model", base_url="http://127.0.0.1:1/v1")
        self.addCleanup(self.runtime.close)

    def test_without_env_the_runtime_has_no_built_in_endpoint(self):
        with patch.dict(os.environ):
            os.environ.pop("FLEET_OPENCODE_MODEL", None)
            os.environ.pop("FLEET_OPENCODE_BASE_URL", None)
            runtime = OpenCodeRuntime(self.store)
            self.addCleanup(runtime.close)
            self.assertEqual((runtime.model, runtime.base_url), ("", ""))
            with self.assertRaisesRegex(Exception, "FLEET_OPENCODE_BASE_URL is not set"):
                runtime._config()
            self.assertIn("http://agent.example/v1",
                          runtime._config(model="test-local-model", base_url="http://agent.example/v1"))

    def test_launch_uses_the_given_model_and_endpoint(self):
        worker = MagicMock(container="c", endpoint="http://e", password="pw")
        worker.client.return_value.aclose = AsyncMock()
        harness = MagicMock(session_id="ses_1")
        harness.create_session = AsyncMock()
        with patch("vapula.opencode_runtime.start_opencode_worker", AsyncMock(return_value=worker)) as start, \
             patch("vapula.opencode_runtime.OpenCodeHarness", return_value=harness) as make:
            self.runtime.launch("/w", "c", model="test-coder-model:30b", base_url="http://hosta:11434/v1")
        fleet = json.loads(start.call_args.args[1])["provider"]["fleet"]
        self.assertEqual(fleet["options"]["baseURL"], "http://hosta:11434/v1")
        self.assertIn("test-coder-model:30b", fleet["models"])
        self.assertEqual(make.call_args.kwargs["model"], "test-coder-model:30b")

    def test_launch_gives_a_team_worker_the_team_endpoint(self):
        worker = MagicMock(container="c", endpoint="http://e", password="pw")
        worker.client.return_value.aclose = AsyncMock()
        harness = MagicMock(session_id="ses_1")
        harness.create_session = AsyncMock()
        url = "http://172.17.0.1:8801/team-mcp"
        with patch.dict(os.environ, {"FLEET_TEAM_MCP_URL": url}), \
             patch("vapula.opencode_runtime.start_opencode_worker", AsyncMock(return_value=worker)) as start, \
             patch("vapula.opencode_runtime.OpenCodeHarness", return_value=harness):
            self.runtime.launch("/w", "c", team_token="team-token-0123456789")
            self.runtime.launch("/w", "c")
        team, plain = (json.loads(call.args[1])["mcp"] for call in start.call_args_list)
        self.assertEqual(team["team"], {"type": "remote", "url": url, "oauth": False, "enabled": True,
                                        "headers": {"Authorization": "Bearer team-token-0123456789"}})
        self.assertNotIn("team", plain)

    # -- urgent team pushes, against the real store
    def _push_setup(self, push_prompt):
        """A team job with an owner's urgent message to the live OpenCode builder of p1."""
        team = {"lead": "frontier", "builders": ["local"], "piece_reviewer": "local",
                "final_reviewer": "frontier", "max_parallel": 3}
        thread_id = self.store.create_team("o/r", "task", team, ["o/r"])
        piece = {"repo": "o/r", "title": "t", "description": "d", "acceptance": "a", "builder": "local",
                 "depends_on": []}
        self.store.add_pieces(thread_id, [dict(piece, id="p1")])
        attempt_id = self.store.new_attempt(thread_id, "team/p1", "/w", "local", runtime="opencode",
                                            piece_id="p1", role="builder")
        self.store.update_attempt(attempt_id, container="test-push")
        message_id = self.store.add_agent_message(thread_id, 0, "builder", "p1", "stop editing x",
                                                  urgent=True)["id"]
        harness = MagicMock()
        harness.push_prompt = push_prompt
        harness.client.aclose = AsyncMock()
        session = _Session(MagicMock(), harness, thread_id, attempt_id, 0, 0,
                           piece_id="p1", role="builder")
        session.accepting = True
        self.runtime._call(self._install_test_session(session))
        return thread_id, self.store.attempt(attempt_id), message_id, session

    def _row(self, thread_id, message_id):
        return next(m for m in self.store.agent_messages(thread_id) if m["id"] == message_id)

    def _unread(self, thread_id, attempt_id):
        return [m["id"] for m in self.store.inbox(thread_id, "builder", "p1", attempt_id)["messages"]]

    async def _install_test_session(self, session):
        self.runtime._sessions["test-push"] = session

    def test_seconds_since_activity_reads_the_live_harness(self):
        _, attempt, _, session = self._push_setup(AsyncMock(return_value=True))
        session.harness.last_activity_at = None
        self.assertIsNone(self.runtime.seconds_since_activity(attempt))
        session.harness.last_activity_at = time.monotonic() - 30
        self.assertGreaterEqual(self.runtime.seconds_since_activity(attempt), 30)
        self.assertLess(self.runtime.seconds_since_activity(attempt), 60)
        self.assertIsNone(self.runtime.seconds_since_activity(dict(attempt, container="gone")))

    def test_urgent_push_marks_delivered_only_after_live_harness_accepts(self):
        thread_id, attempt, message_id, session = self._push_setup(AsyncMock(return_value=False))
        self.assertFalse(self.runtime.push_urgent(attempt, message_id, "urgent", wait=5))
        row = self._row(thread_id, message_id)
        self.assertEqual((row["delivered_attempt"], row["push_attempt"]), (None, None))
        self.assertEqual(self._unread(thread_id, attempt["id"]), [message_id])  # refused: still unread
        self.assertFalse(self.runtime.push_urgent(attempt, message_id, "urgent", wait=5))  # backing off
        self.assertEqual(session.harness.push_prompt.await_count, 1)
        session.push_retry_at = 0
        session.harness.push_prompt = AsyncMock(return_value=True)
        self.assertTrue(self.runtime.push_urgent(attempt, message_id, "urgent", wait=5))
        row = self._row(thread_id, message_id)
        self.assertEqual((row["delivered_attempt"], row["delivered_by"], row["push_attempt"]),
                         (attempt["id"], "steered", None))
        self.assertEqual(self._unread(thread_id, attempt["id"]), [])
        push_id = session.harness.push_prompt.await_args.kwargs["user_id"]
        session.harness.finish_push.assert_called_with(push_id, accepted=True)
        # Steering ids are another table's: an accepted push never answers for an owner steer.
        self.assertEqual(session.accepted_message_ids, set())

    def test_slow_push_acceptance_keeps_the_reservation_without_failing_the_turn(self):
        async def slow(*_args, **_kwargs):
            await asyncio.sleep(30)
        thread_id, attempt, message_id, session = self._push_setup(AsyncMock(side_effect=slow))
        started = time.monotonic()
        with patch("vapula.opencode_runtime.PUSH_POST_TIMEOUT", 0.05):
            self.assertTrue(self.runtime.push_urgent(attempt, message_id, "urgent"))  # only scheduled
            self.assertLess(time.monotonic() - started, 5)
            self.assertFalse(self.runtime.push_urgent(attempt, message_id, "urgent", wait=5))
        self.assertFalse(session.delivery_uncertain)
        self.assertTrue(session.accepting)
        push_id = session.harness.push_prompt.await_args.kwargs["user_id"]
        session.harness.finish_push.assert_called_once_with(push_id)  # not accepted, not an error
        # OpenCode may have taken it: hidden from read_inbox and later pushes while the attempt runs.
        self.assertEqual(self._row(thread_id, message_id)["push_attempt"], attempt["id"])
        self.assertEqual(self._unread(thread_id, attempt["id"]), [])
        self.assertFalse(self.store.reserve_agent_push(message_id, attempt["id"], "msg_again"))
        # Settling releases it to the inbox for the address's next attempt.
        self.store.settle_opencode_attempt(attempt["id"], thread_id, {"id": "done", "type": "turn.done"},
                                           "FINISHED", piece_id="p1", role="builder")
        self.assertEqual(self._row(thread_id, message_id)["push_attempt"], None)
        later = self.store.new_attempt(thread_id, "team/p1", "/w", "local", runtime="opencode",
                                       piece_id="p1", role="builder")
        self.assertEqual(self._unread(thread_id, later), [message_id])
        self.assertEqual(self.store.mark_agent_delivered([message_id], later, "prompt"), [message_id])

    def test_push_finished_after_its_attempt_settled_leaves_the_message_unread(self):
        gate = threading.Event()

        async def gated(*_args, **_kwargs):
            while not gate.is_set():
                await asyncio.sleep(0.01)
            return True
        thread_id, attempt, message_id, session = self._push_setup(AsyncMock(side_effect=gated))
        self.assertTrue(self.runtime.push_urgent(attempt, message_id, "urgent"))
        self.store.settle_opencode_attempt(attempt["id"], thread_id, {"id": "done", "type": "turn.done"},
                                           "FINISHED", piece_id="p1", role="builder")
        gate.set()
        self.assertTrue(self.runtime.push_urgent(attempt, message_id, "urgent", wait=5))  # OpenCode took it
        push_id = session.harness.push_prompt.await_args.kwargs["user_id"]
        # The settled attempt's reservation is gone, so the acceptance cannot be recorded...
        self.assertFalse(self.store.finish_agent_push(message_id, attempt["id"], push_id, accepted=True))
        row = self._row(thread_id, message_id)
        self.assertEqual((row["delivered_attempt"], row["push_attempt"]), (None, None))
        self.assertNotIn(message_id, session.pushed_message_ids)
        # ...nor can a settled attempt reserve it again.
        self.assertFalse(self.store.reserve_agent_push(message_id, attempt["id"], "msg_late"))

    def test_reservation_left_by_a_crash_is_released_when_the_attempt_finishes(self):
        thread_id, attempt, message_id, _ = self._push_setup(AsyncMock(return_value=True))
        self.assertTrue(self.store.reserve_agent_push(message_id, attempt["id"], "msg_crashed"))
        self.store.update_attempt(attempt["id"], finished_at=store_now())
        self.assertEqual(self._row(thread_id, message_id)["push_attempt"], None)
        # One finished before release on settlement existed is swept on recovery.
        other = self.store.new_attempt(thread_id, "team/p1", "/w", "local", runtime="opencode",
                                       piece_id="p1", role="builder")
        self.assertTrue(self.store.reserve_agent_push(message_id, other, "msg_old"))
        with closing(self.store._connect()) as db, db:
            db.execute("UPDATE attempts SET finished_at = ? WHERE id = ?", (store_now(), other))
        self.assertEqual(self.store.release_ended_pushes(), 1)
        self.assertEqual(self._row(thread_id, message_id)["push_attempt"], None)

    def test_an_accepted_push_the_turn_never_answered_is_unread_again(self):
        thread_id, attempt, message_id, session = self._push_setup(AsyncMock(return_value=True))
        self.assertTrue(self.runtime.push_urgent(attempt, message_id, "urgent", wait=5))
        self.assertEqual(self._row(thread_id, message_id)["delivered_by"], "steered")
        push_id = session.harness.push_prompt.await_args.kwargs["user_id"]
        session.harness.run_prompt = AsyncMock(return_value=TurnOutcome(success=True))
        session.harness.take_unanswered_pushes = MagicMock(return_value=[push_id])
        self.runtime._call(self.runtime._work(session, ("m1", "prompt")))
        self.assertEqual(self.store.attempt(attempt["id"])["status"], "FINISHED")  # the turn still succeeded
        row = self._row(thread_id, message_id)
        self.assertEqual((row["delivered_attempt"], row["delivered_by"], row["push_attempt"]), (None, None, None))
        self.assertNotIn(message_id, session.pushed_message_ids)

    def _notices(self, thread_id):
        return [row["event"]["output"] for row in self.store.events(thread_id)
                if row["event"].get("tool") == "fleet: urgent message"]

    def _gated_push(self, result=True):
        """A push_prompt that waits for the returned asyncio.Event (set it on the runtime's loop)."""
        gate = asyncio.Event()

        async def push(*_args, **_kwargs):
            await gate.wait()
            return result
        return AsyncMock(side_effect=push), gate

    def test_a_failed_push_is_noted_in_the_attempts_timeline(self):
        thread_id, attempt, message_id, session = self._push_setup(
            AsyncMock(side_effect=RuntimeError("connection reset")))
        self.assertFalse(self.runtime.push_urgent(attempt, message_id, "urgent", wait=5))
        notes = self._notices(thread_id)
        self.assertEqual(len(notes), 1)
        self.assertIn(f"urgent message {message_id} failed or timed out", notes[0])
        self.assertIn("RuntimeError: connection reset", notes[0])
        self.assertIn("may see it twice", notes[0])
        # A controller notice, not a turn: the working indicator and tool-loop checks skip it.
        row = next(r for r in self.store.events(thread_id) if r["event"].get("tool") == "fleet: urgent message")
        self.assertEqual((row["event"]["type"], row["event"]["status"], row["role"], row["piece_id"]),
                         ("tool_call", "noted", "builder", "p1"))

    def test_an_unrecorded_push_outcome_is_noted(self):
        thread_id, attempt, message_id, session = self._push_setup(AsyncMock(return_value=True))
        with patch.object(self.store, "finish_agent_push", side_effect=OSError("disk full")):
            self.assertTrue(self.runtime.push_urgent(attempt, message_id, "urgent", wait=5))
        self.assertNotIn(message_id, session.pushed_message_ids)
        notes = self._notices(thread_id)
        self.assertEqual(len(notes), 1)
        self.assertIn("OpenCode took urgent message", notes[0])
        self.assertIn("OSError: disk full", notes[0])

    def test_stopping_the_worker_cancels_an_in_flight_push(self):
        push, _gate = self._gated_push()
        thread_id, attempt, message_id, session = self._push_setup(push)
        session.worker.stop = AsyncMock()
        self.assertTrue(self.runtime.push_urgent(attempt, message_id, "urgent"))

        async def started():
            while not push.await_count:
                await asyncio.sleep(0)
        self.runtime._call(started(), timeout=5)
        self.runtime._call(self.runtime._stop(attempt), timeout=10)
        self.assertEqual(session.pushes, {})
        push_id = push.await_args.kwargs["user_id"]
        session.harness.finish_push.assert_called_once_with(push_id)
        self.assertIn("the attempt ended before OpenCode took it", self._notices(thread_id)[0])
        # Reserved while the attempt runs; finishing it puts the message back in the inbox.
        self.assertEqual(self._row(thread_id, message_id)["push_attempt"], attempt["id"])
        self.store.update_attempt(attempt["id"], status="stopped", finished_at=store_now())
        later = self.store.new_attempt(thread_id, "team/p1", "/w", "local", runtime="opencode",
                                       piece_id="p1", role="builder")
        self.assertEqual(self._unread(thread_id, later), [message_id])

    def test_settling_waits_for_an_in_flight_push(self):
        # The turn ends while a push POST is in flight. Settling (which releases the attempt's
        # reservations) waits for it, so its acceptance is recorded before, not after; the turn
        # can no longer answer it, so it is unread again for the address's next attempt.
        push, gate = self._gated_push()
        thread_id, attempt, message_id, session = self._push_setup(push)
        session.harness.finish_push = MagicMock(return_value=False)  # the turn already ended
        session.harness.take_unanswered_pushes = MagicMock(return_value=[])
        self.assertTrue(self.runtime.push_urgent(attempt, message_id, "urgent"))
        recorded = []
        finish = self.store.finish_agent_push

        def finish_and_note(*args, **kwargs):
            recorded.append(self.store.attempt(attempt["id"])["status"])
            return finish(*args, **kwargs)

        async def turn(*_args, **_kwargs):
            asyncio.get_running_loop().call_soon(gate.set)  # resolves only once settling waits
            return TurnOutcome(success=True)
        session.harness.run_prompt = AsyncMock(side_effect=turn)
        with patch.object(self.store, "finish_agent_push", side_effect=finish_and_note):
            self.runtime._call(self.runtime._work(session, ("m1", "prompt")), timeout=10)
        self.assertEqual(len(recorded), 1)
        self.assertNotIn(recorded[0], {"FINISHED", "ERROR"})  # recorded before settling
        self.assertEqual(self.store.attempt(attempt["id"])["status"], "FINISHED")
        row = self._row(thread_id, message_id)
        self.assertEqual((row["delivered_attempt"], row["push_attempt"]), (None, None))
        self.assertEqual(self._notices(thread_id), [])

    def test_settling_cancels_a_push_that_does_not_resolve(self):
        push, _gate = self._gated_push()
        thread_id, attempt, message_id, session = self._push_setup(push)
        session.harness.run_prompt = AsyncMock(return_value=TurnOutcome(success=True))
        session.harness.take_unanswered_pushes = MagicMock(return_value=[])
        self.assertTrue(self.runtime.push_urgent(attempt, message_id, "urgent"))
        with patch("vapula.opencode_runtime.PUSH_DRAIN_SECONDS", 0):
            self.runtime._call(self.runtime._work(session, ("m1", "prompt")), timeout=10)
        self.assertEqual(session.pushes, {})
        self.assertIn("the attempt ended before OpenCode took it", self._notices(thread_id)[0])
        row = self._row(thread_id, message_id)
        self.assertEqual((row["delivered_attempt"], row["push_attempt"]), (None, None))

    def test_a_push_in_flight_when_a_turn_ends_resolves_before_the_next_steered_turn(self):
        push, gate = self._gated_push()
        thread_id, attempt, message_id, session = self._push_setup(push)
        session.harness.finish_push = MagicMock(return_value=False)  # the first turn already ended
        session.harness.take_unanswered_pushes = MagicMock(return_value=[])
        self.assertTrue(self.runtime.push_urgent(attempt, message_id, "urgent"))
        order = []
        finish = self.store.finish_agent_push

        def finish_and_note(*args, **kwargs):
            order.append("push recorded")
            return finish(*args, **kwargs)

        async def turn(prompt, _emit, **_kwargs):
            order.append(f"turn {prompt.message_id}")
            if prompt.message_id == "m1":
                session.messages.put_nowait(("m2", "steered"))  # the owner steered meanwhile
                asyncio.get_running_loop().call_soon(gate.set)  # resolves only once the turn ended
            return TurnOutcome(success=True)
        session.harness.run_prompt = AsyncMock(side_effect=turn)
        with patch.object(self.store, "finish_agent_push", side_effect=finish_and_note):
            self.runtime._call(self.runtime._work(session, ("m1", "prompt")), timeout=10)
        self.assertEqual(order, ["turn m1", "push recorded", "turn m2"])
        # Judged against the turn it joined (which ended first), not left for the next turn's end.
        self.assertEqual(session.late_pushes, [])
        row = self._row(thread_id, message_id)
        self.assertEqual((row["delivered_attempt"], row["push_attempt"]), (None, None))

    def test_a_refused_push_is_noted_once_per_message(self):
        thread_id, attempt, message_id, session = self._push_setup(AsyncMock(return_value=False))
        for _ in range(3):
            session.push_retry_at = 0
            self.assertFalse(self.runtime.push_urgent(attempt, message_id, "urgent", wait=5))
        self.assertEqual(session.harness.push_prompt.await_count, 3)
        notes = self._notices(thread_id)
        self.assertEqual(len(notes), 1)
        self.assertIn(f"OpenCode refused urgent message {message_id}", notes[0])
        self.assertIn("It stays unread", notes[0])

    def test_push_backing_off_reads_the_session_without_a_loop_call(self):
        thread_id, attempt, message_id, session = self._push_setup(AsyncMock(return_value=False))
        self.assertFalse(self.runtime.push_backing_off(attempt))
        self.assertFalse(self.runtime.push_urgent(attempt, message_id, "urgent", wait=5))
        with patch.object(self.runtime, "_call", side_effect=AssertionError("blocked on the loop")):
            self.assertTrue(self.runtime.push_backing_off(attempt))
            self.assertFalse(self.runtime.push_backing_off(dict(attempt, id=attempt["id"] + 1)))

    def test_a_failed_unsteer_is_retried_once_then_noted(self):
        for failures, noted in ((1, False), (2, True)):
            with self.subTest(failures=failures):
                thread_id, attempt, message_id, session = self._push_setup(AsyncMock(return_value=True))
                self.assertTrue(self.runtime.push_urgent(attempt, message_id, "urgent", wait=5))
                push_id = session.harness.push_prompt.await_args.kwargs["user_id"]
                session.harness.take_unanswered_pushes = MagicMock(return_value=[push_id])
                unsteer = self.store.unsteer_agent_message
                errors = [OSError("locked")] * failures
                def flaky(*args):
                    if errors:
                        raise errors.pop()
                    return unsteer(*args)
                with patch.object(self.store, "unsteer_agent_message", side_effect=flaky) as patched:
                    self.runtime._unsteer_unanswered(session)
                self.assertEqual(patched.call_count, 2)
                row = self._row(thread_id, message_id)
                self.assertEqual(row["delivered_by"], "steered" if noted else None)
                notes = self._notices(thread_id)
                self.assertEqual(bool(notes), noted)
                if noted:
                    self.assertIn("could not be marked unread again (OSError: locked)", notes[0])

    def test_a_turn_runs_the_model_its_attempt_recorded(self):
        harness = MagicMock()
        harness.resume_session = AsyncMock(return_value=False)
        harness_client = MagicMock(aclose=AsyncMock())
        attempt = {"container": "c", "endpoint": "http://e", "key": "k", "conversation": "ses_1",
                   "thread_id": "t", "id": 1, "bead_seq": 0, "series": 0, "model": "test-coder-model:30b"}
        with patch("vapula.opencode_runtime.OpenCodeDockerWorker") as docker, \
             patch("vapula.opencode_runtime.OpenCodeHarness", return_value=harness) as make:
            docker.return_value.client.return_value = harness_client
            with self.assertRaises(RuntimeError):  # the session vanished; the model was still chosen
                self.runtime.start_turn(attempt, "go")
            self.assertEqual(make.call_args.kwargs["model"], "test-coder-model:30b")
            with self.assertRaises(RuntimeError):
                self.runtime.start_turn(dict(attempt, model=""), "go")
            self.assertEqual(make.call_args.kwargs["model"], "default-model")


    def test_a_team_attempt_tags_its_events_and_settlement(self):
        thread_id = self.store.create_direct("local", "lab/repo", "task")
        attempt_id = self.store.new_attempt(thread_id, "b", "/w", "local", bead_seq=2, runtime="opencode",
                                            piece_id="p1", role="builder")
        self.store.update_attempt(attempt_id, container="fleet-direct-teamfixture", endpoint="http://e",
                                  key="k", conversation="ses_1")
        harness = MagicMock()
        harness.resume_session = AsyncMock(return_value=True)
        harness.client.aclose = AsyncMock()

        async def run_prompt(prompt, emit, **_kwargs):
            await emit({"id": "e1", "type": "token", "content": "work"})
            return TurnOutcome(success=True)

        harness.run_prompt = run_prompt
        with patch("vapula.opencode_runtime.OpenCodeDockerWorker"), \
             patch("vapula.opencode_runtime.OpenCodeHarness", return_value=harness), \
             patch.object(self.store, "add_events", wraps=self.store.add_events) as add_events, \
             patch.object(self.store, "settle_opencode_attempt",
                          wraps=self.store.settle_opencode_attempt) as settle:
            self.runtime.start_turn(self.store.attempt(attempt_id), "go")
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and self.store.attempt(attempt_id)["status"] != "FINISHED":
                time.sleep(0.01)
        self.assertEqual(self.store.attempt(attempt_id)["status"], "FINISHED")
        self.assertEqual((add_events.call_args.kwargs["piece_id"], add_events.call_args.kwargs["role"],
                          add_events.call_args.kwargs["bead_seq"]), ("p1", "builder", 2))
        self.assertEqual((settle.call_args.kwargs["piece_id"], settle.call_args.kwargs["role"]), ("p1", "builder"))
        self.assertEqual({(r["piece_id"], r["role"]) for r in self.store.events(thread_id)}, {("p1", "builder")})

if __name__ == "__main__":
    unittest.main()
