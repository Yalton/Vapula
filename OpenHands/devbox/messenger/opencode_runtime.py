"""Service-owned OpenCode sessions for Local Messenger execution attempts."""

from __future__ import annotations

import asyncio
from concurrent.futures import Future
from dataclasses import dataclass, field
import os
import threading

from fleet.harness_contract import HarnessPrompt, TurnOutcome, TurnSettlement
from fleet import settings as fleet_settings
from fleet.opencode_config import local_model_config
from fleet.opencode_docker import OpenCodeDockerWorker, start_opencode_worker
from fleet.opencode_harness import OpenCodeHarness
from fleet.opencode_identifier import OpenCodeIdentifier
from messenger.store import now

PUSH_POST_TIMEOUT = 60  # an urgent push's own budget for OpenCode to accept its prompt
PUSH_RETRY_SECONDS = 30  # after a refused or uncertain push, the session starts none for this long


@dataclass(frozen=True)
class RuntimeWorker:
    container: str
    endpoint: str
    key: str
    conversation: str


@dataclass
class _Session:
    worker: OpenCodeDockerWorker
    harness: OpenCodeHarness
    thread_id: str
    attempt_id: int
    bead_seq: int
    series: int
    piece_id: str = ""
    role: str = ""
    messages: asyncio.Queue[tuple[str, str]] = field(default_factory=asyncio.Queue)
    accepted_message_ids: set[int] = field(default_factory=set)  # owner steering (messages ids)
    delivery_uncertain: bool = False
    # Urgent team pushes, by agent_messages id (a separate id space from steering's).
    pushed_message_ids: set[int] = field(default_factory=set)
    pushes: dict[int, asyncio.Task] = field(default_factory=dict)
    push_messages: dict[str, int] = field(default_factory=dict)  # OpenCode user ID -> message id
    push_retry_at: float = 0.0  # loop time before which no new push starts
    task: asyncio.Task | None = None
    accepting: bool = False


class OpenCodeRuntime:
    def __init__(self, store, *, wake=None, model=None, base_url=None, image=None, network=None):
        self.store = store
        self.wake = wake
        self.model = model or os.environ.get("FLEET_OPENCODE_MODEL", fleet_settings.DEFAULT_LOCAL_MODEL)
        self.base_url = base_url or os.environ.get("FLEET_OPENCODE_BASE_URL", fleet_settings.DEFAULT_ENDPOINT)
        self.image = image or os.environ.get("FLEET_OPENCODE_IMAGE")
        self.network = network
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, name="messenger-opencode", daemon=True)
        self._sessions: dict[str, _Session] = {}
        self._thread.start()

    def _run_loop(self):
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _call(self, coroutine, timeout=75):
        future: Future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
        try:
            return future.result(timeout=timeout)
        except TimeoutError:
            future.cancel()
            raise

    def _config(self, model=None, base_url=None, team_token=None) -> str:
        """*team_token* is a team worker's /team-mcp token; it adds the team MCP entry."""
        url = base_url or self.base_url
        return local_model_config(
            model or self.model, url, context_tokens=131072, output_tokens=16384,
            api_key="headroom-local" if "8787" in url else None, team_token=team_token,
        )

    def launch(self, workspace: str, name: str, *, model=None, base_url=None, team_token=None) -> RuntimeWorker:
        """Return only after health and session creation; prompt submission is separate.

        *model* and *base_url* are the agent's settings; this runtime's defaults otherwise.
        *team_token* is a team worker's /team-mcp token for its configuration.
        """
        return self._call(self._launch(workspace, name, model, base_url, team_token), timeout=75)

    async def _launch(self, workspace: str, name: str, model=None, base_url=None, team_token=None) -> RuntimeWorker:
        worker = await start_opencode_worker(
            workspace, self._config(model, base_url, team_token), image=self.image, network=self.network, name=name,
            health_timeout=45,
        )
        client = worker.client()
        try:
            harness = OpenCodeHarness(client, provider="fleet", model=model or self.model,
                                      max_duration_seconds=1800)
            await harness.create_session()
            return RuntimeWorker(worker.container, worker.endpoint, worker.password, harness.session_id)
        except BaseException:
            await client.aclose()
            await worker.stop()
            raise
        finally:
            # The caller reconstructs its client from the persisted endpoint/key.
            await client.aclose()

    def start_turn(self, attempt, prompt: str) -> None:
        self._call(self._start_turn(attempt, prompt), timeout=10)

    async def _start_turn(self, attempt, prompt: str) -> None:
        name = attempt["container"]
        if name in self._sessions:
            raise RuntimeError("OpenCode attempt already running")
        worker = OpenCodeDockerWorker(name, attempt["endpoint"], attempt["key"])
        client = worker.client()
        # The model the attempt launched with, so a settings change never reaches a running job.
        harness = OpenCodeHarness(client, provider="fleet", model=attempt.get("model") or self.model,
                                  max_duration_seconds=1800)
        if not await harness.resume_session(attempt["conversation"]):
            await client.aclose()
            raise RuntimeError("OpenCode session vanished before prompt submission")
        session = _Session(worker, harness, attempt["thread_id"], attempt["id"],
                           attempt["bead_seq"], attempt["series"], attempt["piece_id"], attempt["role"])
        session.accepting = True
        self._sessions[name] = session
        session.task = asyncio.create_task(self._work(session, (f"attempt-{attempt['id']}-initial", prompt)))

    def _event(self, session: _Session, event: dict) -> None:
        self.store.add_events(session.thread_id, [{**event, "timestamp": now()}],
                              bead_seq=session.bead_seq, series=session.series,
                              piece_id=session.piece_id, role=session.role)

    async def _work(self, session: _Session, first: tuple[str, str]) -> None:
        item = first
        try:
            while True:
                message_id, text = item
                async def emit(event):
                    self._event(session, event)
                try:
                    outcome = await session.harness.run_prompt(HarnessPrompt(message_id, text), emit)
                except Exception as exc:
                    outcome = TurnOutcome(success=False, error=f"OpenCode turn failed: {str(exc)[:300]}")
                self._unsteer_unanswered(session)
                if session.delivery_uncertain:
                    outcome = TurnOutcome(success=False, error="Steering delivery could not be confirmed")
                terminal = TurnSettlement(message_id).terminal_event(outcome)
                terminal["timestamp"] = now()
                if outcome.success or outcome.cancelled:
                    try:
                        item = session.messages.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                    else:
                        self._event(session, terminal)
                        continue
                session.accepting = False
                self.store.settle_opencode_attempt(
                    session.attempt_id, session.thread_id, terminal,
                    "FINISHED" if outcome.success else "ERROR",
                    bead_seq=session.bead_seq, series=session.series,
                    piece_id=session.piece_id, role=session.role,
                )
                break
        finally:
            session.accepting = False
            await session.harness.client.aclose()
            if self.wake is not None:
                self.wake.set()

    def status(self, attempt) -> str | None:
        row = self.store.attempt(attempt["id"])
        if row["status"] in {"FINISHED", "ERROR"}:
            return row["status"]
        session = self._sessions.get(attempt["container"])
        if session is None:
            return "ERROR"  # Unsettled attempt after service restart.
        if session.task and session.task.done():
            return "ERROR"  # Crash before durable settlement.
        return None

    def interrupted_by_restart(self, attempt) -> bool:
        """An unfinished local turn whose in-process session disappeared on restart."""
        row = self.store.attempt(attempt["id"])
        return (row["status"] not in {"FINISHED", "ERROR"}
                and attempt["container"] not in self._sessions)

    def steer(self, attempt, message_id: int, text: str) -> bool:
        return self._call(self._steer(attempt["container"], message_id, text), timeout=15)

    def push_urgent(self, attempt, message_id: int, text: str, *, wait: float = 0) -> bool:
        """Start queueing urgent team message *message_id* (agent_messages) on a live OpenCode
        turn, as the user turn *text*, without interrupting it.

        The POST runs on the runtime's loop under its own PUSH_POST_TIMEOUT, never under this
        call's, so a slow acceptance can neither be cancelled half-way nor hold up the caller.
        Returns False when no push could start (no live turn, the message is not unread, or a
        recent push failed); else True, or with *wait*, the outcome if the push resolves
        within *wait* seconds: whether OpenCode accepted it.
        """
        return self._call(self._push_urgent(attempt["container"], attempt["id"], message_id, text, wait),
                          timeout=wait + 10)

    async def _push_urgent(self, name: str, attempt_id: int, message_id: int, text: str, wait: float) -> bool:
        # No await before the push task exists: a cancelled call either starts it or does nothing.
        session = self._sessions.get(name)
        if session is None or session.attempt_id != attempt_id:
            return False
        if message_id in session.pushed_message_ids:
            return True
        task = session.pushes.get(message_id)
        if task is None:
            if not session.accepting or asyncio.get_running_loop().time() < session.push_retry_at:
                return False
            push_id = OpenCodeIdentifier.ascending("message")
            if not self.store.reserve_agent_push(message_id, attempt_id, push_id):
                return False
            session.push_messages[push_id] = message_id
            task = asyncio.create_task(self._deliver_push(session, message_id, push_id, text))
            session.pushes[message_id] = task
            task.add_done_callback(lambda _done: session.pushes.pop(message_id, None))
        if wait <= 0:
            return True
        done, _ = await asyncio.wait({task}, timeout=wait)
        if not done:
            return True
        return not task.cancelled() and task.result()

    async def _deliver_push(self, session: _Session, message_id: int, push_id: str, text: str) -> bool:
        """Submit one reserved push and record how it went; never fails the turn.

        An uncertain submission (slow, failed, or its outcome not recorded) keeps the message
        reserved: OpenCode may have taken it, so neither read_inbox nor another push repeats
        it while this attempt runs. Settling the attempt releases it to the inbox
        (Store._release_pushes) for the address's next attempt.
        """
        loop = asyncio.get_running_loop()
        harness = session.harness
        try:
            async with asyncio.timeout(PUSH_POST_TIMEOUT):
                accepted = await harness.push_prompt(HarnessPrompt(f"messenger-{message_id}", text),
                                                     user_id=push_id)
        except asyncio.CancelledError:
            harness.finish_push(push_id)
            raise
        except Exception:  # noqa: BLE001 - uncertain, not an error: see above
            session.push_retry_at = loop.time() + PUSH_RETRY_SECONDS
            harness.finish_push(push_id)
            return False
        try:
            recorded = self.store.finish_agent_push(message_id, session.attempt_id, push_id, accepted=accepted)
        except Exception:  # noqa: BLE001 - the reservation stays; see above
            recorded = False
        if accepted and recorded:
            session.pushed_message_ids.add(message_id)
        if not accepted:
            session.push_retry_at = loop.time() + PUSH_RETRY_SECONDS
        # OpenCode has an accepted push either way, so the turn waits for its answer.
        harness.finish_push(push_id, accepted=accepted)
        return accepted

    def _unsteer_unanswered(self, session: _Session) -> None:
        """Accepted pushes the turn settled without answering are unread again."""
        for push_id in session.harness.take_unanswered_pushes():
            message_id = session.push_messages.get(push_id)
            if message_id is None:
                continue
            session.pushed_message_ids.discard(message_id)
            try:
                self.store.unsteer_agent_message(message_id, session.attempt_id)
            except Exception:  # noqa: BLE001 - it stays marked steered; the turn's outcome stands
                pass

    async def _steer(self, name: str, message_id: int, text: str) -> bool:
        session = self._sessions.get(name)
        if session is None:
            return False
        if message_id in session.accepted_message_ids:
            # Reconcile an interrupted or failed delivery write, even after
            # the accepted turn has finished. Never submit the prompt twice.
            self.store.mark_delivered(message_id, session.attempt_id)
            return True
        if not session.accepting:
            return False
        try:
            self.store.mark_delivered(message_id, session.attempt_id)
        except Exception:
            # The database commit may have happened despite its failed reply.
            # Never submit an unconfirmed instruction or publish this attempt.
            session.delivery_uncertain = True
            session.accepting = False
            raise
        session.accepted_message_ids.add(message_id)
        session.messages.put_nowait((f"messenger-{message_id}", text))
        try:
            await session.harness.stop_execution(10)
        except Exception:
            # The accepted message remains queued for the next turn after the
            # current prompt ends. Its delivery must not be retried.
            pass
        return True

    def stop(self, attempt) -> None:
        self._call(self._stop(attempt), timeout=45)

    async def _stop(self, attempt) -> None:
        name = attempt["container"]
        session = self._sessions.get(name)
        worker = session.worker if session else OpenCodeDockerWorker(name, attempt["endpoint"], attempt["key"])
        try:
            if session and session.task and not session.task.done():
                try:
                    await session.harness.stop_execution(10)
                except Exception:
                    pass
            await worker.stop()  # Must prove the checkout can no longer change.
        finally:
            for push in list(session.pushes.values()) if session else ():
                push.cancel()  # its reservation goes back to the inbox when the attempt finishes
            if session and session.task and not session.task.done():
                session.task.cancel()
                try:
                    await session.task
                except BaseException:
                    pass
            self._sessions.pop(name, None)

    def close(self):
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5)
        if self._thread.is_alive():
            raise RuntimeError("OpenCode runtime loop did not stop")
        self._loop.close()
