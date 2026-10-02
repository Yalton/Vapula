"""Drive direct threads from a message to a merged pull request, without a timer.

Each step moves one thread at most one state and records every external
effect before the next one, so a restart resumes rather than repeats.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from fleet import isolation, launch, recovery
from messenger import worker_events
from messenger.prompts import direct_prompt
from messenger.store import now

MAX_ITERATIONS = 100
NO_CHECKS_SECONDS = 1800
MESSAGE_LIMIT = 8000
ASSUMPTIONS = ".fleet-assumptions.md"
ASSUMPTION_LIMIT = 4000


def extract_assumptions(workspace):
    """Take the agent's assumptions out of the candidate, quoted and capped.

    The file is worker-authored, so it is quoted line by line: it cannot add
    headings or break out of its section of the controller's PR body. Whatever
    sits at the path is removed, and anything but a regular file counts as none.
    """
    path = Path(workspace) / ASSUMPTIONS
    if path.is_symlink() or not path.exists():
        path.unlink(missing_ok=True)
        return ""
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
        return ""
    if not path.is_file():
        path.unlink(missing_ok=True)
        return ""
    with path.open("rb") as handle:
        raw = handle.read(ASSUMPTION_LIMIT * 4)
    path.unlink()
    text = raw.decode("utf-8", errors="replace")[:ASSUMPTION_LIMIT]
    return "\n".join(f"> {line}" for line in text.strip().splitlines())


def neutralize(text):
    """Quoted text that cannot reference an issue or mention a user.

    A zero-width space after every ``#`` and ``@`` keeps it readable while
    Gitea, and the scanner's ``#N`` matching, no longer see a reference: a
    direct task quoting "fixes #7" must never close or claim issue 7.
    """
    return text.replace("#", "#\u200b").replace("@", "@\u200b")


def pr_title(thread):
    return neutralize(thread["instruction"].splitlines()[0][:80])


def pr_body(thread, assumptions):
    parts = [f"Requested in Fleet Messenger thread `{thread['id']}`.", "", "**Task**", "",
             "\n".join(f"> {line}" for line in neutralize(thread["instruction"]).splitlines()), ""]
    if assumptions:
        parts += ["**Assumptions the agent made**", "", neutralize(assumptions), ""]
    parts.append("Verified by the fleet controller in an isolated, network-less container.")
    return "\n".join(parts)


def _no_change(workspace, starting_sha):
    """True when the trusted checkout, once staged, matches *starting_sha*."""
    subprocess.run(["git", "-C", str(workspace), "add", "-A"], capture_output=True, check=True)
    done = subprocess.run(["git", "-C", str(workspace), "diff", "--cached", "--quiet", starting_sha],
                          capture_output=True, check=False)
    if done.returncode > 1:
        raise RuntimeError(f"git diff failed: {done.stderr.decode(errors='replace')[-200:]}")
    return done.returncode == 0


class Engine:
    def __init__(self, store, cfg, gitea_client, capacity, *, workspace_root, token, clock=time.time):
        self.store, self.cfg, self.git, self.capacity = store, cfg, gitea_client, capacity
        self.workspace_root, self.token, self.clock = Path(workspace_root), token, clock
        self.lock = threading.RLock()  # serializes the engine thread with post_message/retry

    def _clean(self, exc, limit=500):
        """Error text safe to store or log: the Gitea token never leaves the engine."""
        text = str(exc)
        if self.token:
            text = text.replace(self.token, "[redacted]")
        return text[-limit:]

    def running_count(self):
        return sum(1 for t in self.store.open_direct() if t["state"] in {"starting", "running"})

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

    def worker(self, attempt):
        return isolation.Worker(attempt["container"], attempt["endpoint"], attempt["key"],
                                attempt["conversation"])

    # running -> publishing
    def _on_running(self, thread):
        attempt = self.store.current_attempt(thread["id"])
        status = isolation.terminal_status(self.worker(attempt))
        if not status:
            return
        # StopFailed propagates to step(): an unquiesced checkout is never imported.
        launch.stop_and_revoke(attempt["container"])
        isolation.reclaim_candidate(attempt["workspace"])
        self.store.update_attempt(attempt["id"], status=status, finished_at=now())
        if status != "FINISHED":
            return self._fail_attempt(thread, self.store.attempt(attempt["id"]), f"the agent ended {status}")
        self.store.set_state(thread["id"], "publishing")

    # publishing -> awaiting-ci (resumable by stage)
    def _on_publishing(self, thread):
        attempt = self.store.current_attempt(thread["id"])
        repo, branch = thread["repo"], attempt["branch"]
        settings = self.git.settings(repo)
        trusted = Path(attempt["workspace"] + "-controller")
        if attempt["stage"] == "launched":
            candidate = recovery.import_candidate(attempt["workspace"], trusted, self.git.clone_url(repo),
                                                  branch, token=self.token,
                                                  starting_sha=attempt["starting_sha"])
            if not candidate or not candidate.changed:
                return self._fail_attempt(thread, attempt, "the agent finished with no change")
            if recovery.publication_rejected(candidate):
                return self._fail_attempt(thread, attempt, self._clean(candidate.detail, 300))
            assumptions = extract_assumptions(candidate.workspace)
            if _no_change(candidate.workspace, attempt["starting_sha"]):
                return self._fail_attempt(thread, attempt, "the agent finished with no change")
            verification = recovery.verify(candidate, settings["verify_command"])
            if not verification.passed:
                return self._fail_attempt(thread, attempt, "verification failed: "
                                          + self._clean(verification.detail, 300))
            subject = neutralize(thread["instruction"].splitlines()[0][:60])
            sha = recovery.commit(candidate, f"{subject} (fleet {thread['id']})")
            (trusted / ".fleet-pr-body.md").write_text(pr_body(thread, assumptions))
            self.store.update_attempt(attempt["id"], stage="committed", commit_sha=sha)
            attempt = self.store.attempt(attempt["id"])
        if attempt["stage"] == "committed":
            recovery.push(trusted, branch, token=self.token)
            self.store.update_attempt(attempt["id"], stage="pushed")
            attempt = self.store.attempt(attempt["id"])
        if attempt["stage"] == "pushed":
            body_file = trusted / ".fleet-pr-body.md"
            body = body_file.read_text() if body_file.is_file() else pr_body(thread, "")
            pull = self.git.open_pull(repo, head=branch, base=settings["integration_branch"],
                                      title=pr_title(thread), body=body)
            self.store.update_attempt(attempt["id"], stage="pr")
            self.store.set_state(thread["id"], "awaiting-ci", pr_number=pull["number"],
                                 pr_url=pull.get("html_url") or "")

    def _fail_attempt(self, thread, attempt, reason):
        self.store.update_attempt(attempt["id"], detail=reason, finished_at=attempt["finished_at"] or now())
        if thread["retries_used"] < 1:
            self.store.set_state(thread["id"], "queued", f"retrying: {reason}",
                                 retries_used=thread["retries_used"] + 1)
        else:
            self.store.set_state(thread["id"], "stalled", reason)

    # awaiting-ci -> merged | stalled
    def _on_awaiting_ci(self, thread):
        repo, number = thread["repo"], thread["pr_number"]
        pull = self.git.pull(repo, number)
        if pull.get("merged"):
            # The scanner merges every green bot PR into integration and may win.
            self.store.set_state(thread["id"], "merged")
            return
        if pull.get("state") == "closed":
            self.store.set_state(thread["id"], "stalled", f"pull request #{number} was closed unmerged")
            return
        state = self.git.check_state(repo, (pull.get("head") or {}).get("sha"))
        if state == "red":
            self.store.set_state(thread["id"], "stalled", f"CI failed on pull request #{number}")
        elif state == "none":
            created = datetime.fromisoformat(pull["created_at"].replace("Z", "+00:00")).timestamp()
            if self.clock() - created > NO_CHECKS_SECONDS:
                self.store.set_state(thread["id"], "stalled",
                                     f"no CI checks reported on pull request #{number} after 30 minutes")
        elif state == "green":
            if pull.get("mergeable") is False:
                self.store.set_state(thread["id"], "stalled",
                                     f"pull request #{number} has a merge conflict with its base")
                return
            self.git.merge(repo, number)
            self.store.set_state(thread["id"], "merged")

    def post_message(self, thread_id, text):
        with self.lock:
            thread = self.store.thread(thread_id)
            if thread is None or thread["kind"] != "direct":
                raise PermissionError("ticket threads are read-only; use the Gitea issue")
            text = (text or "").strip()
            if not text or len(text) > MESSAGE_LIMIT:
                raise ValueError(f"message must be 1-{MESSAGE_LIMIT} characters")
            message_id = self.store.add_message(thread_id, text)
            if thread["state"] != "running":
                return "queued"
            attempt = self.store.current_attempt(thread_id)
            try:
                worker_events.send_message(self.worker(attempt), text)
            except Exception as exc:  # noqa: BLE001 - the message stays pending for the next attempt
                print(f"messenger: {thread_id} could not deliver a message: {self._clean(exc)}",
                      file=sys.stderr)
                return "queued"
            self.store.mark_delivered(message_id, attempt["id"])
            return "delivered"

    def retry(self, thread_id):
        with self.lock:
            thread = self.store.thread(thread_id)
            if thread and thread["kind"] == "direct" and thread["state"] == "stalled":
                self._requeue_stalled(thread, "retry requested")

    def _requeue_stalled(self, thread, reason):
        """Requeue a stalled thread; one that already has a PR gets a fresh branch."""
        if not thread["pr_number"]:
            self.store.set_state(thread["id"], "queued", reason)
            return
        try:
            self.git.close_pull(thread["repo"], thread["pr_number"],
                                f"Superseded by a new attempt in Fleet Messenger thread {thread['id']}.")
        except Exception as exc:  # noqa: BLE001 - never block the requeue
            print(f"messenger: {thread['id']} could not close pull request #{thread['pr_number']}: "
                  f"{self._clean(exc)}", file=sys.stderr)
        self.store.set_state(thread["id"], "queued", reason, followups=thread["followups"] + 1,
                             pr_number=None, pr_url=None)

    def _start_follow_ups(self):
        for thread in self.store.direct_threads_in({"merged", "stalled"}):
            if not self.store.pending_messages(thread["id"]):
                continue
            if thread["state"] == "merged":
                self.store.set_state(thread["id"], "queued", "follow-up requested",
                                     followups=thread["followups"] + 1, retries_used=0)
            else:
                self._requeue_stalled(thread, "new instructions received")

    def tick(self):
        with self.lock:
            self._start_follow_ups()
            for thread in self.store.open_direct():
                self.step(thread)

    def recover(self):
        """Resume every unfinished thread after a restart; never drop a candidate."""
        with self.lock:
            for thread in self.store.open_direct():
                attempt = self.store.current_attempt(thread["id"])
                if thread["state"] == "starting":
                    if attempt and attempt["container"] and attempt["endpoint"] and attempt["conversation"]:
                        self.store.set_state(thread["id"], "running")
                    else:
                        # Keep any container name: the reaper stops a half-started worker.
                        if attempt:
                            self.store.update_attempt(attempt["id"], status="interrupted",
                                                      finished_at=now())
                        self.store.set_state(thread["id"], "queued", "restarted before launch")

    def reap_orphans(self):
        owned = self.store.live_containers()
        stopped = []
        for name in sorted(isolation.running_containers("fleet-direct-") - owned):
            try:
                launch.stop_and_revoke(name)
                stopped.append(name)
            except Exception as exc:  # noqa: BLE001 - try again next minute
                print(f"messenger: could not stop orphan {name} ({exc})", file=sys.stderr)
        return stopped
