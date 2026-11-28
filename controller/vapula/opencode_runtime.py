"""Service-owned OpenCode sessions for Local Vapula execution attempts."""

from __future__ import annotations

import asyncio
import time
from concurrent.futures import Future
from dataclasses import dataclass, field
import os
import sys
import threading

from fleet.harness_contract import HarnessPrompt, TurnOutcome, TurnSettlement
from fleet import settings as fleet_settings
from fleet.opencode_config import local_model_config
from fleet.opencode_docker import REMOVE_LIMIT, OpenCodeDockerWorker, start_opencode_worker
from fleet.opencode_harness import OpenCodeHarness, reconcile_transcript
from fleet.opencode_identifier import OpenCodeIdentifier
from fleet import isolation
from vapula.store import now

PUSH_POST_TIMEOUT = 60  # an urgent push's own budget for OpenCode to accept its prompt
PUSH_RETRY_SECONDS = 30  # after a refused or uncertain push, the session starts none for this long
PUSH_DRAIN_SECONDS = PUSH_POST_TIMEOUT + 5  # how long settling waits for in-flight pushes
PUSH_NOTICE_TOOL = "fleet: urgent message"
EMPTY_TURN_GRACE_SECONDS = 30
MISSING_SESSION_GRACE_SECONDS = 30


def _why(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {str(exc)[:200]}" if str(exc) else type(exc).__name__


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
    late_pushes: list[str] = field(default_factory=list)  # accepted after their turn ended
    refusal_noted: set[int] = field(default_factory=set)  # message ids with a refusal notice
    task: asyncio.Task | None = None
    accepting: bool = False
    recovered: bool = False


class OpenCodeRuntime:
    def __init__(self, store, *, wake=None, model=None, base_url=None, image=None, network=None):
        self.store = store
        self.wake = wake
        self.model = model or os.environ.get("FLEET_OPENCODE_MODEL", fleet_settings.DEFAULT_LOCAL_MODEL)
        self.base_url = base_url or os.environ.get("FLEET_OPENCODE_BASE_URL", "")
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

    def _config(self, model=None, base_url=None, team_token=None, agent_id=None) -> str:
        """*team_token* is a team worker's /team-mcp token; it adds the team MCP entry."""
        url = base_url or self.base_url or fleet_settings.default_endpoint()
        return local_model_config(
            model or self.model, url, context_tokens=131072, output_tokens=16384,
            api_key="headroom-local" if "8787" in url else None, team_token=team_token,
            agent_id=agent_id,
        )

    def launch(self, workspace: str, name: str, *, model=None, base_url=None, team_token=None,
               agent_id=None, compute_env=None) -> RuntimeWorker:
        """Return only after health and session creation; prompt submission is separate.

        *model* and *base_url* are the agent's settings; this runtime's defaults otherwise.
        *team_token* is a team worker's /team-mcp token for its configuration.
        *compute_env* carries VAPULA_URL and VAPULA_TOKEN for `vapula run`.
        """
        # The 45 s health budget, then a failed launch's bounded container removal.
        return self._call(self._launch(workspace, name, model, base_url, team_token, agent_id, compute_env),
                          timeout=45 + REMOVE_LIMIT + 15)

    async def _launch(self, workspace: str, name: str, model=None, base_url=None, team_token=None,
                      agent_id=None, compute_env=None) -> RuntimeWorker:
        extra = {"compute_env": compute_env} if compute_env else {}
        worker = await start_opencode_worker(
            workspace, self._config(model, base_url, team_token, agent_id), image=self.image, network=self.network, name=name,
            health_timeout=45, **extra,
        )
        client = worker.client()
        try:
            # No wall-clock cap here: the engine's per-role limits decide (vap-53ck).
            harness = OpenCodeHarness(client, provider="fleet", model=model or self.model,
                                      max_duration_seconds=None)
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
                                  max_duration_seconds=None)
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
                    # A restart must know which accepted OpenCode user and logical
                    # turn to observe. Commit this before posting the prompt.
                    user_id = OpenCodeIdentifier.ascending("message")
                    started_ms = int(time.time() * 1000)
                    self.store.update_attempt(session.attempt_id, opencode_turn_id=message_id,
                                              opencode_user_id=user_id, opencode_started_ms=started_ms)
                    outcome = await session.harness.run_prompt(HarnessPrompt(message_id, text), emit,
                                                               user_id=user_id, started_epoch_ms=started_ms)
                except Exception as exc:
                    outcome = TurnOutcome(success=False, error=f"OpenCode turn failed: {str(exc)[:300]}")
                if session.delivery_uncertain:
                    outcome = TurnOutcome(success=False, error="Steering delivery could not be confirmed")
                terminal = TurnSettlement(message_id).terminal_event(outcome)
                terminal["timestamp"] = now()
                # Every turn's end, before the next steered turn or settling (which releases
                # the attempt's reservations): a push still in flight resolves (or is
                # cancelled) now, so its acceptance is judged against the turn it joined.
                await self._drain_pushes(session)
                following = None
                if (outcome.success or outcome.cancelled) and not session.delivery_uncertain:
                    try:
                        following = session.messages.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                if following is not None:
                    self._unsteer_unanswered(session)
                    item = following
                    self._event(session, terminal)
                    continue
                if not outcome.success and not outcome.cancelled:
                    current = int(message_id.removeprefix("messenger-")) if message_id.startswith("messenger-") else 0
                    self.store.release_steered_messages(session.attempt_id, from_id=current + 1)
                session.accepting = False
                await self._drain_pushes(session)  # one may have started since
                self._unsteer_unanswered(session)
                self.store.settle_opencode_attempt(
                    session.attempt_id, session.thread_id, terminal,
                    "FINISHED" if outcome.success else "ERROR",
                    bead_seq=session.bead_seq, series=session.series,
                    piece_id=session.piece_id, role=session.role,
                    detail=(outcome.error or "")[:500] if not outcome.success else "",
                )
                break
        finally:
            session.accepting = False
            await session.harness.client.aclose()
            if self.wake is not None:
                self.wake.set()

    def recover_attempt(self, attempt) -> None:
        """Attach an observer to a persisted OpenCode attempt without submitting a prompt."""
        self._call(self._recover_attempt(attempt), timeout=10)

    async def _recover_attempt(self, attempt) -> None:
        name = attempt["container"]
        if name in self._sessions:
            return
        worker = OpenCodeDockerWorker(name, attempt["endpoint"], attempt["key"])
        harness = OpenCodeHarness(worker.client(), provider="fleet",
                                  model=attempt.get("model") or self.model,
                                  max_duration_seconds=None)
        session = _Session(worker, harness, attempt["thread_id"], attempt["id"],
                           attempt["bead_seq"], attempt["series"], attempt["piece_id"], attempt["role"])
        # Owner messages stay pending for a later turn. An observer never
        # acknowledges a message it cannot durably submit after a restart.
        session.accepting = False
        session.recovered = True
        self._sessions[name] = session
        session.task = asyncio.create_task(self._observe(session))

    async def _observe(self, session: _Session) -> None:
        """Reconcile durable parts until the existing session reaches an idle final answer."""
        attempt_id = session.attempt_id
        conversation = self.store.attempt(attempt_id)["conversation"]
        client = session.harness.client
        last_warning = 0.0
        empty_since: float | None = None
        ambiguous_since: float | None = None
        unanswered_since: float | None = None
        idle_incomplete_since: float | None = None
        missing_since: float | None = None
        unanswered: list[str] = []
        try:
            while True:
                try:
                    state = await asyncio.to_thread(isolation.container_state, session.worker.container)
                    if state != "running":
                        outcome = TurnOutcome(success=False, error="OpenCode container ended during recovery")
                        break
                    if not await session.harness.resume_session(conversation):
                        if missing_since is None:
                            missing_since = time.monotonic()
                        elif time.monotonic() - missing_since >= MISSING_SESSION_GRACE_SECONDS:
                            outcome = TurnOutcome(success=False, error="OpenCode session disappeared during recovery")
                            break
                        await asyncio.sleep(2)
                        continue
                    missing_since = None
                    messages = await client.messages(conversation)
                    attempt = self.store.attempt(attempt_id)
                    turn_id = attempt["opencode_turn_id"]
                    user_id = attempt["opencode_user_id"]
                    started_ms = attempt["opencode_started_ms"]
                    if not user_id:
                        # Legacy attempts predate the durable turn fields. Infer
                        # only an unambiguous initial prompt; never guess a
                        # steered turn's identity or resend it.
                        users = [entry["info"] for entry in messages if isinstance(entry, dict)
                                 and isinstance(entry.get("info"), dict)
                                 and entry["info"].get("role") == "user"
                                 and not any(part.get("type") == "compaction" or part.get("synthetic") is True
                                             for part in entry.get("parts") or [] if isinstance(part, dict))]
                        if len(users) == 1:
                            user_id = users[0]["id"]
                            started_ms = int((users[0].get("time") or {}).get("created") or 0) - 1
                            turn_id = f"attempt-{attempt_id}-initial"
                            self.store.update_attempt(attempt_id, opencode_turn_id=turn_id,
                                                      opencode_user_id=user_id,
                                                      opencode_started_ms=started_ms)
                        elif len(users) > 1:
                            if ambiguous_since is None:
                                ambiguous_since = time.monotonic()
                            elif time.monotonic() - ambiguous_since >= EMPTY_TURN_GRACE_SECONDS:
                                outcome = TurnOutcome(success=False,
                                                      error="Legacy OpenCode turn cannot be identified after restart")
                                break
                            await asyncio.sleep(2)
                            continue
                    pushes = self.store.attempt_pushes(attempt_id, turn_id)
                    known_pushes = {row["push_id"] for row in pushes}
                    present_users = {entry["info"].get("id") for entry in messages
                                     if isinstance(entry, dict) and isinstance(entry.get("info"), dict)
                                     and entry["info"].get("role") == "user"}
                    for push in pushes:
                        if push["push_attempt"] == attempt_id and push["push_id"] in present_users:
                            self.store.finish_agent_push(push["id"], attempt_id, push["push_id"], accepted=True)
                    recovered_events = []
                    async def emit(event):
                        recovered_events.append({**event, "timestamp": now()})
                    unanswered = []
                    last = (await reconcile_transcript(client, conversation,
                                                      user_id, turn_id, started_ms, messages, emit,
                                                      same_turn_users=known_pushes, unanswered=unanswered)
                            if user_id else None)
                    self.store.add_events(session.thread_id, recovered_events,
                                          bead_seq=session.bead_seq, series=session.series,
                                          piece_id=session.piece_id, role=session.role)
                    status = await client.session_status(conversation)
                    if status and status.get("type") != "idle":
                        session.harness.last_activity_at = time.monotonic()
                        unanswered_since = None
                        idle_incomplete_since = None
                    if status is None or status.get("type") == "idle":
                        if not user_id or user_id not in present_users:
                            if empty_since is None:
                                empty_since = time.monotonic()
                            elif time.monotonic() - empty_since >= EMPTY_TURN_GRACE_SECONDS:
                                current_id = (int(turn_id.removeprefix("messenger-"))
                                              if turn_id.startswith("messenger-") else 0)
                                self.store.release_steered_messages(attempt_id, from_id=current_id)
                                outcome = TurnOutcome(success=False, error="OpenCode prompt was not accepted before restart")
                                break
                            await asyncio.sleep(2)
                            continue
                        empty_since = None
                        current_message = int(turn_id.removeprefix("messenger-")) if turn_id.startswith("messenger-") else 0
                        queued = any(row["id"] > current_message
                                     for row in self.store.steered_messages(attempt_id))
                        if last is None and queued:
                            outcome = TurnOutcome(success=False, cancelled=True)
                            break
                        if last and last.get("error"):
                            error = last["error"]
                            if (queued and isinstance(error, dict)
                                    and error.get("name") == "MessageAbortedError"):
                                outcome = TurnOutcome(success=False, cancelled=True)
                            else:
                                outcome = TurnOutcome(success=False, error="OpenCode turn failed")
                            break
                        if (last and last.get("finish") == "stop"
                                and (last.get("time") or {}).get("completed")):
                            if unanswered:
                                if unanswered_since is None:
                                    unanswered_since = time.monotonic()
                                if time.monotonic() - unanswered_since < session.harness.push_grace_seconds:
                                    await asyncio.sleep(2)
                                    continue
                            # A second read closes the race between the last
                            # transcript snapshot and the busy->idle transition.
                            latest = await client.messages(conversation)
                            recovered_events.clear()
                            unanswered.clear()
                            last = await reconcile_transcript(client, conversation,
                                                              user_id, turn_id, started_ms, latest, emit,
                                                              same_turn_users=known_pushes, unanswered=unanswered)
                            self.store.add_events(session.thread_id, recovered_events,
                                                  bead_seq=session.bead_seq, series=session.series,
                                                  piece_id=session.piece_id, role=session.role)
                            latest_users = {entry["info"].get("id") for entry in latest
                                            if isinstance(entry, dict) and isinstance(entry.get("info"), dict)
                                            and entry["info"].get("role") == "user"}
                            if any(push_id in latest_users for push_id in unanswered):
                                # The accepted push was unanswered. Restore its inbox state;
                                # the answer to an earlier user is still a successful turn.
                                for push in pushes:
                                    if push["push_id"] in unanswered:
                                        self.store.unsteer_agent_message(push["id"], attempt_id)
                            for push in pushes:
                                if push["push_attempt"] == attempt_id and push["push_id"] not in latest_users:
                                    self.store.release_agent_push(push["id"], attempt_id, push["push_id"])
                            outcome = TurnOutcome(success=bool(last and last.get("finish") == "stop"))
                            break
                        if idle_incomplete_since is None:
                            idle_incomplete_since = time.monotonic()
                        elif time.monotonic() - idle_incomplete_since >= EMPTY_TURN_GRACE_SECONDS:
                            for push in pushes:
                                if push["delivered_attempt"] == attempt_id:
                                    self.store.unsteer_agent_message(push["id"], attempt_id)
                                elif push["push_attempt"] == attempt_id:
                                    self.store.release_agent_push(push["id"], attempt_id, push["push_id"])
                            outcome = TurnOutcome(success=False, error="OpenCode stayed idle without a completed answer")
                            break
                except Exception as exc:  # noqa: BLE001 - a transient API loss cannot kill the turn
                    missing_since = None
                    if time.monotonic() - last_warning > 60:
                        print(f"vapula: observing {session.worker.container}: {_why(exc)}", file=sys.stderr)
                        last_warning = time.monotonic()
                await asyncio.sleep(2)
            attempt = self.store.attempt(attempt_id)
            turn_id = attempt["opencode_turn_id"] or f"attempt-{attempt_id}-initial"
            if not outcome.success:
                for push in self.store.attempt_pushes(attempt_id, turn_id):
                    if push["push_id"] in unanswered and push["delivered_attempt"] == attempt_id:
                        self.store.unsteer_agent_message(push["id"], attempt_id)
            terminal = TurnSettlement(turn_id).terminal_event(outcome)
            terminal["timestamp"] = now()
            current = int(turn_id.removeprefix("messenger-")) if turn_id.startswith("messenger-") else 0
            next_messages = [row for row in self.store.steered_messages(attempt_id) if row["id"] > current]
            if outcome.success or outcome.cancelled:
                if next_messages:
                    # Steering may have aborted a model before its first streamed
                    # part. A fresh harness cannot remember that in-memory flag.
                    await client.dispose_instance()
                    self._event(session, terminal)
                    session.recovered = False
                    session.accepting = True
                    for row in next_messages[1:]:
                        session.messages.put_nowait((f"messenger-{row['id']}", row["text"]))
                    await self._work(session, (f"messenger-{next_messages[0]['id']}", next_messages[0]["text"]))
                    return
            elif next_messages:
                self.store.release_steered_messages(attempt_id, from_id=current + 1)
            self.store.settle_opencode_attempt(attempt_id, session.thread_id, terminal,
                                               "FINISHED" if outcome.success else "ERROR",
                                               bead_seq=session.bead_seq, series=session.series,
                                               piece_id=session.piece_id, role=session.role,
                                               detail=(outcome.error or "")[:500] if not outcome.success else "")
        finally:
            await client.aclose()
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
            if session.recovered:
                # A failed read or store write must not turn a still-running
                # container into a failed attempt. Rebuild its observer.
                self._sessions.pop(attempt["container"], None)
                self.recover_attempt(attempt)
                return None
            return "ERROR"  # Crash before durable settlement.
        return None

    def seconds_since_activity(self, attempt) -> float | None:
        """How long ago this attempt's OpenCode session last showed work (a streamed part, reasoning
        included, or a busy status), or None when it has not or the session is gone."""
        session = self._sessions.get(attempt["container"])
        at = session.harness.last_activity_at if session is not None else None
        return None if at is None else max(0.0, time.monotonic() - at)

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
            if not self.store.reserve_agent_push(message_id, attempt_id, push_id,
                                                 self.store.attempt(attempt_id)["opencode_turn_id"]):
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
            self._notice(session, f"{push_id}-cancelled",
                         f"Urgent message {message_id} was not pushed: the attempt ended before OpenCode "
                         "took it. It goes to the next attempt for this address.")
            raise
        except Exception as exc:  # noqa: BLE001 - uncertain, not an error: see above
            session.push_retry_at = loop.time() + PUSH_RETRY_SECONDS
            harness.finish_push(push_id)
            self._notice(session, f"{push_id}-uncertain",
                         f"Pushing urgent message {message_id} failed or timed out ({_why(exc)}). OpenCode "
                         "may still have taken it. It stays out of read_inbox until this attempt ends and "
                         "then goes to the next one, so the worker may see it twice.")
            return False
        try:
            recorded = self.store.finish_agent_push(message_id, session.attempt_id, push_id, accepted=accepted)
            problem = "" if recorded else "its reservation was gone"
        except Exception as exc:  # noqa: BLE001 - the reservation stays; see above
            recorded, problem = False, _why(exc)
        if accepted and recorded:
            session.pushed_message_ids.add(message_id)
        if not accepted:
            session.push_retry_at = loop.time() + PUSH_RETRY_SECONDS
            if recorded and message_id not in session.refusal_noted:  # once per message and attempt
                session.refusal_noted.add(message_id)
                self._notice(session, f"{push_id}-refused",
                             f"OpenCode refused urgent message {message_id} (no turn to queue it on, or it "
                             f"rejected the request). It stays unread; pushes pause for {PUSH_RETRY_SECONDS}"
                             " seconds, and the worker can still read it with read_inbox.")
        if problem:
            self._notice(session, f"{push_id}-unrecorded",
                         f"OpenCode {'took' if accepted else 'refused'} urgent message {message_id}, but "
                         f"recording that failed ({problem}). It goes to the next attempt for this address"
                         + (", which may see it again." if accepted else "."))
        # OpenCode has an accepted push either way, so the turn waits for its answer.
        if not harness.finish_push(push_id, accepted=accepted) and accepted:
            session.late_pushes.append(push_id)  # the turn ended first: nothing will answer it
        return accepted

    async def _drain_pushes(self, session: _Session) -> None:
        """Let in-flight pushes resolve, within PUSH_DRAIN_SECONDS; cancel the rest."""
        tasks = list(session.pushes.values())
        if not tasks:
            return
        _, pending = await asyncio.wait(tasks, timeout=PUSH_DRAIN_SECONDS)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.wait(pending)

    def push_backing_off(self, attempt) -> bool:
        """Whether the attempt's session is waiting out PUSH_RETRY_SECONDS after a refused or
        uncertain push, so the caller need not try one (push_urgent would refuse it).

        Read from the caller's thread without a loop call, so it never blocks: the loop thread
        only replaces a float, and loop.time() is time.monotonic() on asyncio's loops."""
        session = self._sessions.get(attempt["container"])
        return (session is not None and session.attempt_id == attempt["id"]
                and self._loop.time() < session.push_retry_at)

    def _notice(self, session: _Session, key: str, text: str) -> None:
        """A controller notice in the attempt's timeline (a "noted" tool call, not a turn)."""
        try:
            self._event(session, {"id": f"urgent-push-{key}", "type": "tool_call", "tool": PUSH_NOTICE_TOOL,
                                  "status": "noted", "args": {}, "output": text})
        except Exception as exc:  # noqa: BLE001 - the notice is best effort; say so where it can be seen
            print(f"vapula: attempt {session.attempt_id}: {text} (notice not stored: {_why(exc)})",
                  file=sys.stderr)

    def _unsteer_unanswered(self, session: _Session) -> None:
        """Accepted pushes the turn settled without answering are unread again."""
        for push_id in [*session.harness.take_unanswered_pushes(), *session.late_pushes]:
            message_id = session.push_messages.get(push_id)
            if message_id is None:
                continue
            session.pushed_message_ids.discard(message_id)
            problem = ""
            for _ in range(2):  # one retry
                try:
                    self.store.unsteer_agent_message(message_id, session.attempt_id)
                    problem = ""
                    break
                except Exception as exc:  # noqa: BLE001 - retried, then reported
                    problem = _why(exc)
            if problem:
                self._notice(session, f"{push_id}-unanswered",
                             f"Urgent message {message_id} was taken but never answered, and it could not "
                             f"be marked unread again ({problem}). It still shows as delivered; resend it.")
        session.late_pushes.clear()

    async def _steer(self, name: str, message_id: int, text: str) -> bool:
        session = self._sessions.get(name)
        if session is None:
            return False
        if message_id in session.accepted_message_ids:
            # Reconcile an interrupted or failed delivery write, even after
            # the accepted turn has finished. Never submit the prompt twice.
            self.store.mark_delivered(message_id, session.attempt_id, via="steered")
            return True
        if not session.accepting:
            return False
        try:
            self.store.mark_delivered(message_id, session.attempt_id, via="steered")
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
        # 10 s to stop execution, then the bounded container removal.
        self._call(self._stop(attempt), timeout=15 + REMOVE_LIMIT)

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
            pushes = list(session.pushes.values()) if session else []
            for push in pushes:
                push.cancel()  # its reservation goes back to the inbox when the attempt finishes
            if pushes:
                await asyncio.wait(pushes)  # each notes in the timeline that it was cut short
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
