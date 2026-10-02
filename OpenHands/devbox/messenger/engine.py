"""Drive direct threads from a message to a merged pull request, without a timer.

Each step moves one thread at most one state and records every external
effect before the next one, so a restart resumes rather than repeats.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

from fleet import isolation, launch, recovery
from messenger.prompts import direct_prompt
from messenger.store import now

MAX_ITERATIONS = 100


class Engine:
    def __init__(self, store, cfg, gitea_client, capacity, *, workspace_root, token, clock=time.time):
        self.store, self.cfg, self.git, self.capacity = store, cfg, gitea_client, capacity
        self.workspace_root, self.token, self.clock = Path(workspace_root), token, clock

    def _clean(self, exc, limit=500):
        """Error text safe to store or log: the Gitea token never leaves the engine."""
        text = str(exc)
        if self.token:
            text = text.replace(self.token, "[redacted]")
        return text[-limit:]

    def running_count(self):
        return sum(1 for t in self.store.open_direct() if t["state"] in {"starting", "running"})

    def tick(self):
        for thread in self.store.open_direct():
            self.step(thread)

    def step(self, thread):
        handler = getattr(self, f"_on_{thread['state'].replace('-', '_')}", None)
        if handler is None:
            return
        try:
            handler(thread)
        except Exception as exc:  # noqa: BLE001 - a thread's failure is its own state
            detail = self._clean(exc)
            print(f"messenger: {thread['id']} {thread['state']}: {detail}", file=sys.stderr)
            try:
                self.store.set_state(thread["id"], thread["state"], detail)
            except Exception:  # noqa: BLE001 - step never raises
                pass

    # queued -> starting -> running
    def _on_queued(self, thread):
        contact = self.cfg.contact(thread["contact"])
        if contact is None or "direct" not in contact.modes:
            self.store.set_state(thread["id"], "failed", f"contact {thread['contact']} cannot take direct tasks")
            return
        previous = self.store.current_attempt(thread["id"])
        if (previous and previous["finished_at"] and previous["container"]
                and previous["container"] in isolation.running_containers("fleet-direct-")):
            self.store.set_state(thread["id"], "queued", f"waiting for cleanup of {previous['container']}")
            return
        if self.running_count() >= self.cfg.max_direct_workers:
            self.store.set_state(thread["id"], "queued",
                                 f"waiting: direct worker limit ({self.cfg.max_direct_workers}) reached")
            return
        provider, reason = self.capacity.decide(contact)
        if provider is None:
            self.store.set_state(thread["id"], "queued", reason)
            return
        self._launch(thread, provider)

    def _branch(self, thread):
        n = thread["followups"]
        return f"direct/{thread['id']}" if n == 0 else f"direct/{thread['id']}-{n + 1}"

    def _launch(self, thread, provider):
        repo = thread["repo"]
        settings = self.git.settings(repo)
        base = settings["integration_branch"]
        self.git.ensure_branch(repo, base)
        branch = self._branch(thread)
        workdir = self.workspace_root / f"{repo.replace('/', '-')}-{thread['id']}-{thread['followups'] + 1}"
        attempt_id = self.store.new_attempt(thread["id"], branch, str(workdir), provider)
        self.store.set_state(thread["id"], "starting")
        name = isolation.new_direct_name()
        try:
            _, starting_sha = recovery.prepare(workdir, self.git.clone_url(repo), branch,
                                               token=self.token, source=base)
            self.store.update_attempt(attempt_id, starting_sha=starting_sha)
            pending = self.store.pending_messages(thread["id"])
            prompt = direct_prompt(repo=repo, instruction=thread["instruction"],
                                   follow_ups=[m["text"] for m in self._delivered(thread)] +
                                              [m["text"] for m in pending],
                                   verify_command=settings["verify_command"])
            worker, _ = launch.start(str(workdir), prompt, provider, used=None,
                                     max_iterations=MAX_ITERATIONS, settings=settings, name=name,
                                     on_worker=lambda n: self.store.update_attempt(attempt_id, container=n))
        except Exception as exc:  # noqa: BLE001 - hand the thread back to the queue
            cleanup = ""
            try:
                launch.stop_and_revoke(name)
            except Exception as stop_exc:  # noqa: BLE001 - the container may still be running
                cleanup = f"; cleanup failed: {self._clean(stop_exc, 200)}"
            # Finished, with the name kept: the next tick waits for it and the reaper stops it.
            self.store.update_attempt(attempt_id, status="launch-failed", container=name,
                                      detail=self._clean(exc) + cleanup, finished_at=now())
            self.store.set_state(thread["id"], "queued",
                                 f"launch failed: {self._clean(exc, 300)}{cleanup}")
            return
        for message in pending:
            self.store.mark_delivered(message["id"], attempt_id)
        self.store.update_attempt(attempt_id, container=worker.container, endpoint=worker.endpoint,
                                  key=worker.key, conversation=worker.conversation, stage="launched")
        self.store.set_state(thread["id"], "running")

    def _delivered(self, thread):
        """Messages already given to earlier attempts; a follow-up repeats them."""
        return [m for m in self.store.messages(thread["id"]) if m["attempt_id"] is not None]
