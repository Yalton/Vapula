"""Drive direct threads from a message to a merged pull request, without a timer.

Each step moves one thread at most one state and records every external
effect before the next one, so a restart resumes rather than repeats.
"""

from __future__ import annotations

import collections
from dataclasses import replace
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fleet import (bead_work, broker_client, evidence, isolation, try_it, launch, merge, project, recovery,
                   server_beads, usage, view_registry)
from fleet import settings as fleet_settings
from vapula import (agents, approvals, capacity, compute, goals, naming, plan, publication_review, review, tidy, track_record,
                    worker_events, workflow_lifecycle)
from vapula.config import Contact
from vapula.gitea import GiteaError, WORKER_EVIDENCE_PENDING, RISK_PENDING
from vapula.prompts import (CARRIED_WORK, PROJECT_CONTEXT_DIR, bead_prompt, direct_prompt, planning_prompt,
                            project_planning_prompt, screenshot_instruction)
from vapula import screenshots
from vapula.store import FINAL, TEAM_FINISHED, now

PROJECT_PLAN_BRANCH = "vapula-plan"  # a project planning turn's local checkout branch; never pushed
# Either subscription may plan: capacity.decide picks whichever the usage gate allows.
PLANNER_CONTACT = Contact("planner", "Planner", "frontier", None, ("direct",))
NO_CHECKS_SECONDS = 1800
MESSAGE_LIMIT = 8000
ASSUMPTIONS = ".fleet-assumptions.md"
ASSUMPTION_LIMIT = 4000
MAX_STEP_FAILURES = 5  # consecutive raising steps before a thread is given up...
GIVE_UP_AFTER_SECONDS = 1800  # ...and only once this long has passed since the first of them
WORKSPACE_RETENTION = timedelta(days=7)  # grace period before pruning stalled direct checkouts
FINISHED_WORKSPACE_RETENTION = timedelta(days=1)  # grace period for finished/stopped threads and planning chats
FINISHED_PRUNABLE = {"done", "merged", "failed", "stopped"}
PRUNABLE = FINISHED_PRUNABLE | {"stalled"}
# A project's planning chat: every turn clones afresh, so nothing in its checkouts is ever resumed.
PROJECT_PRUNABLE = {"stopped", "stalled", "planned"}
PRUNE_PER_PASS = 10  # threads whose checkouts one sweep removes; a backlog takes several sweeps
WORKSPACE_DISK_ALERT_PERCENT = 80  # alert before emergency pruning (85%) and well before disk full
WORKSPACE_DISK_PRUNE_PERCENT = 85  # start emergency pruning when workspace usage reaches this percent
WORKSPACE_DISK_TARGET_PERCENT = 75  # stop emergency pruning once usage falls below this percent
MERGEABILITY_CONFIRM_SECONDS = 120
MIRROR_LINKS_PER_PASS = 5  # beads whose missing bd dependency links one reconcile pass adds
REPO_REQUEST = ".fleet-repo-request.json"  # pre-upgrade location, inside the checkout
PR_BODY = ".fleet-pr-body.md"  # pre-upgrade location, inside the checkout
NAME_ATTEMPTS = 3
PUSH_REJECTED = ("[rejected]", "non-fast-forward", "fetch first")
RETRY_REQUESTED = "retry requested"
# Direct states the owner may release or hand off from: the chat waits on usage or on its owner.
RELEASABLE = {"usage-wait", "stalled", "stopped"}
# Released work goes to its own branch: never the PR branch, so no pull request or merge follows it.
RELEASE_PREFIX = "vapula/released"
# Earlier unpublished attempts an owner-requested relaunch looks through for work to carry over.
CARRY_LOOKBACK = 3
# Verifier output meaning the agent's tests were not where the verify command looks.
NO_TESTS_SIGNS = ("discovered zero tests", "Ran 0 tests", "NO TESTS RAN", "Start directory is not importable")
# git stderr meaning the remote was unreachable or failing, not that the repository is wrong.
GIT_NETWORK_SIGNS = ("Could not resolve host", "Failed to connect", "Connection refused", "Connection timed out",
                     "Operation timed out", "Connection reset", "unable to access", "RPC failed",
                     "early EOF", "returned error: 50", "remote end hung up")
# attempts.runtime for a worker from fleet.launch, by the worker's own runtime.
# "opencode" already names Vapula's in-process runtime, hence "opencode-worker".
ATTEMPT_RUNTIMES = {isolation.LEGACY: "openhands", isolation.OPENCODE: "opencode-worker",
                    isolation.CLAUDE_CODE: "claude-code", isolation.ANTIGRAVITY: "antigravity"}
WORKER_RUNTIMES = {name: runtime for runtime, name in ATTEMPT_RUNTIMES.items()}
# Wall-clock cap for direct in-process OpenCode attempts (vap-vorr): matches fleet/opencode_worker
# and fleet/claude_worker so a stuck polling loop never wedges the local slot indefinitely.
# Team builders are governed by team_engine.py's per-role limits instead.
DIRECT_OPENCODE_MAX_SECONDS = int(
    os.environ.get("VAPULA_DIRECT_OPENCODE_MAX_SECONDS",
                   os.environ.get("FLEET_OPENCODE_MAX_SECONDS", "3600"))
)
NO_CHANGE = "the agent finished with no change"
# What a finished worker's checkout gave: the verified candidate, what consume() read, and why it was refused.
# pending: the project's verification is still running off the engine thread; step again later.
# note: caveat to surface in the PR body when verification passed despite a pre-existing base failure or no tests/.
Gate = collections.namedtuple("Gate", "candidate consumed reason no_change pending note environment_fault", defaults=(False, "", ""))
VERIFYING = "verifying the candidate"
# Disposable checkouts of a job's starting commit (vap-v352), under the workspace root.
BASE_VERIFY_PREFIX = "vapula-base-verify-"
# Well beyond two verify timeouts; anything older was left by an interrupted controller.
BASE_VERIFY_MAX_AGE_SECONDS = 24 * 3600
MEASURING_BASELINE = "measuring the goal's baseline before iteration 1"
CLAUDE_QUEUED = "message queued: Claude takes it when its current turn ends"
ANTIGRAVITY_QUEUED = "message queued: Antigravity takes it when its current turn ends"
# An Antigravity attempt that ended on agy's expired sign-in: waiting will not help.
ANTIGRAVITY_SIGN_IN = ("antigravity sign-in expired; the owner must sign in again "
                       "(controller/scripts/antigravity-login.sh login)")
USAGE_CONTINUE = ("\n\nContinue where you left off. Your previous session stopped when its usage limit ran "
                  "out; the work so far is in this workspace.")
# Consecutive usage-limit pauses, while usage read as available, before a thread stalls instead.
USAGE_PAUSE_LIMIT = 3
# Google's shared model capacity refused an Antigravity worker (usage.capacity_error): its
# account quota may be untouched, so the attempt retries in place after a growing delay
# (60 s, doubling to 30 min), at most CAPACITY_RETRY_LIMIT times in a row, then fails.
CAPACITY_RETRY = "google model capacity exhausted; retrying"
CAPACITY_BACKOFF_SECONDS = 60
CAPACITY_BACKOFF_MAX = 1800
CAPACITY_RETRY_LIMIT = 6
CLAUDE_FOLLOW_UP = ("The owner sent these messages while you worked (newest last). "
                    "Apply them to the same task, then finish as before:\n")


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


# A plan bead whose worker found no safe assumption (vap-a8m5): handed to the owner as the scanner
# hands a repo bead (vap-a2dx.5), its work never committed, and the thread moves on to the next bead.
NEEDS_OWNER = "needs-owner"
NEEDS_OWNER_LEAD = "The agent found no safe assumption and needs the owner:"
ASSUMED_BEFORE = "The agent recorded these assumptions before it stopped:"
NEEDS_OWNER_HINT = ("Answer in the Vapula thread: a reply plans and builds the rest as a new series. "
                    "Nothing of this bead was committed.")


def read_needs_owner(workspace, starting_sha):
    """The worker's question in a controller-owned checkout; None when it left none.

    Only a file the repository does not track at *starting_sha* is the worker's: a
    tracked one is project content and stays. The caller removes it with
    drop_needs_owner once it has recorded what it read, so a crash in between
    replays rather than loses it.
    """
    path = Path(workspace) / bead_work.NEEDS_OWNER_FILE
    if (not (path.exists() or path.is_symlink()) or not (Path(workspace) / ".git").is_dir()
            or recovery.tracked(workspace, starting_sha, bead_work.NEEDS_OWNER_FILE)):
        return None
    text = publication_review.read_note(workspace, bead_work.NEEDS_OWNER_FILE)
    if not text:
        return text
    # Plan beads inside a Vapula thread run in series, so strip the scanner's structured
    # `fleet-reason: waits_for <ids>` header line from the owner-facing question (vap-o4nl).
    waits = bead_work.handback_waits(text)
    if waits:
        stripped = text.strip()
        body = stripped.split("\n", 1)[1].strip() if "\n" in stripped else ""
        return body or f"Waiting on {', '.join(waits)}."
    return text


def drop_needs_owner(workspace):
    publication_review.remove_note(workspace, bead_work.NEEDS_OWNER_FILE)


# How a needs-owner bead's note says where its unfinished work went; it follows the question.
WHERE_LEADS = ("The unfinished work ", "The agent made no changes.")
OWNER_ASKED = "the agent asked the owner: "


def needs_owner_parts(note):
    """(question, where its work went, assumptions) of a needs-owner bead's note."""
    head, _, assumed = note.partition(ASSUMED_BEFORE)
    head = head.strip()
    for lead in WHERE_LEADS:
        at = head.rfind("\n\n" + lead)
        if at >= 0:
            return head[:at].strip(), head[at + 2:].strip(), assumed.strip()
    return head, "", assumed.strip()


def needs_owner_note(question, where, assumed):
    return "\n\n".join(part for part in (question, where, f"{ASSUMED_BEFORE}\n{assumed}" if assumed else "")
                       if part)


def one_line(text, limit=300):
    return " ".join(text.split())[:limit]


def neutralize(text):
    """Quoted text that cannot reference an issue or mention a user.

    A zero-width space after every ``#`` and ``@`` keeps it readable while
    Gitea, and the scanner's ``#N`` matching, no longer see a reference: a
    direct task quoting "fixes #7" must never close or claim issue 7.
    """
    return text.replace("#", "#\u200b").replace("@", "@\u200b")


def pr_title(thread):
    title = neutralize(thread["instruction"].splitlines()[0][:80])
    outcome = thread.get("goal_outcome") or ""
    if outcome:  # a goal job's pull request says whether the loop reached its goal
        return f"Goal {'met' if outcome == 'met' else 'not met'}: {title}"
    return title


def _quote(text):
    return "\n".join(f"> {line}" for line in neutralize(text).splitlines())


def pr_body(thread, assumptions, messages=()):
    """*messages*: the owner's messages given to the run, which may have
    changed what it built, so a reviewer sees more than the original task."""
    parts = [f"Requested in Vapula thread `{thread['id']}`.", "", "**Task**", "",
             _quote(thread["instruction"]), ""]
    if messages:
        parts += ["**Messages from the owner during the run**", "",
                  "\n>\n".join(_quote(text) for text in messages), ""]
    if assumptions:
        parts += ["**Assumptions the agent made**", "", neutralize(assumptions), ""]
    parts.append("Verified by the fleet controller in an isolated, network-less container.")
    return "\n".join(parts)


def pr_body_path(trusted):
    """The controller's PR body for an attempt, kept beside its checkout.

    Never inside it: the checkout holds agent-committed files, and a committed
    symlink at a fixed name would redirect the controller's write.
    """
    trusted = Path(trusted)
    return trusted.parent / f"{trusted.name}.pr-body.md"


def worker_evidence_path(trusted, bead_seq=None):
    """Controller copy of worker proof, outside the candidate Git checkout."""
    trusted = Path(trusted)
    suffix = f".bead-{bead_seq}" if bead_seq is not None else ""
    return trusted.parent / f"{trusted.name}.worker-evidence{suffix}"


def repo_request_path(trusted):
    """The validated name request for an attempt, kept beside its checkout."""
    trusted = Path(trusted)
    return trusted.parent / f"{trusted.name}.repo-request.json"


def review_input_path(trusted):
    """Controller-owned reviewer inputs survive a restart and never enter Git."""
    trusted = Path(trusted)
    return trusted.parent / f"{trusted.name}.review-input.json"


def review_contracts_path(trusted):
    """The data contracts the latest publication review checked (vap-ec0r.8), by commit."""
    trusted = Path(trusted)
    return trusted.parent / f"{trusted.name}.review-contracts.json"


def _review_contracts(trusted, sha):
    """The PR line naming the contracts checked for *sha*, or ""."""
    try:
        saved = json.loads(_read_regular(review_contracts_path(trusted)) or "{}")
    except ValueError:
        return ""
    return saved.get("summary", "") if isinstance(saved, dict) and saved.get("sha") == sha else ""


def review_result_path(trusted, round_):
    trusted = Path(trusted)
    return trusted.parent / f"{trusted.name}.review-{round_}.json"


def _write_private(path, text):
    """Replace *path* with a new regular file; never follows a link there."""
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(text)


def _read_regular(path):
    """The text of a regular file at *path*, or None; a symlink counts as none."""
    try:  # O_NONBLOCK: a FIFO planted at the path must not hang the engine
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            return None
        return handle.read().decode("utf-8", errors="replace")


def read_bookkeeping(trusted, path, legacy):
    """Read controller bookkeeping beside the checkout, falling back to the
    pre-upgrade file inside it (never through a symlink) for threads that were
    mid-publish when Vapula was upgraded."""
    text = _read_regular(path)
    return text if text is not None or os.path.lexists(path) else _read_regular(Path(trusted) / legacy)


def assumptions_path(thread_repo):
    """Every bead's assumptions for one series, kept beside the thread repository."""
    thread_repo = Path(thread_repo)
    return thread_repo.parent / f"{thread_repo.name}.assumptions.md"


def goal_check_path(thread_repo, seq):
    """A goal iteration's check result, saved before its commit so a restart never checks it again."""
    thread_repo = Path(thread_repo)
    return thread_repo.parent / f"{thread_repo.name}.goal{seq}.json"


def bead_metadata_path(thread_repo, bead_seq):
    """Durable publication metadata for a verified bead, outside its Git tree."""
    thread_repo = Path(thread_repo)
    return thread_repo.parent / f"{thread_repo.name}.bead{bead_seq}.json"


def _git(path, *args):
    """Git in a controller-owned repository (never a worker checkout); raises with its stderr."""
    try:
        return subprocess.run(["git", "-c", "maintenance.auto=false", "-C", str(path), *args], capture_output=True, text=True,
                              check=True).stdout.strip()
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"git {args[0]} failed: {(exc.stderr or '')[-300:]}") from exc


def _remove_tree(path):
    """Remove whatever is at *path*, never following a link there."""
    path = Path(path)
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        recovery.make_writable(path)
        shutil.rmtree(path)


def release_branch(thread_id, sha):
    """The branch Release pushes *thread_id*'s work at *sha* to."""
    return f"{RELEASE_PREFIX}/{thread_id}-{sha[:8]}"


def _iso(epoch):
    """Epoch seconds as a stored UTC ISO time, as vapula.store.now() writes them."""
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds")


def _epoch(text):
    """A stored ISO time as epoch seconds; None when empty or unreadable."""
    try:
        return datetime.fromisoformat(text).timestamp() if text else None
    except (TypeError, ValueError):
        return None


def _no_change(workspace, starting_sha):
    """True when the trusted checkout, once staged, matches *starting_sha*."""
    subprocess.run(["git", "-C", str(workspace), "add", "-A"], capture_output=True, check=True)
    done = subprocess.run(["git", "-C", str(workspace), "diff", "--cached", "--quiet", starting_sha],
                          capture_output=True, check=False)
    if done.returncode > 1:
        raise RuntimeError(f"git diff failed: {done.stderr.decode(errors='replace')[-200:]}")
    return done.returncode == 0


class Verifications:
    """Project verifications, one per controller checkout, kept off the engine thread.

    A verify can take up to the project's verify_timeout_seconds (an hour), and
    the engine thread steps every chat and team job, so *background* runs each
    one on a daemon thread and a later step takes its result. Only the check
    runs there: the import before it and the commit, push and store writes
    after it stay on the engine thread, so publication happens once, as before.
    While a run is under way its checkout is never imported over or deleted.

    Memory only. A restart forgets every run while the thread is still at the
    step that started it, so the new process imports and verifies the
    candidate again. The old verifier container dies with its
    ``docker start --attach`` client or is reaped as stale.
    Without *background* (the tests) a run finishes before start() returns.

    Stopping a chat abandons its run: one still waiting for a slot never
    checks, the checkout no longer counts as busy, so the chat can be deleted,
    and the result is dropped when it arrives. A verifier already running is
    left to finish or time out; its snapshot is a private copy, so deleting
    the checkout under it is safe.
    """

    RUNNING = object()
    # Verifier containers at once; the rest wait their turn, still RUNNING.
    PARALLEL = 2

    def __init__(self, background=False, wake=lambda: None):
        self.background, self._wake = background, wake
        self._lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(self.PARALLEL)
        # str(trusted checkout) -> {"owner", "payload", "done", "abandoned", "result", "error"}
        self._runs = {}

    def busy(self, trusted):
        with self._lock:
            run = self._runs.get(str(trusted))
            return bool(run and not run["done"] and not run["abandoned"])

    def abandon(self, trusted):
        """Drop *trusted*'s run: it never checks if still queued, and its result is discarded."""
        with self._lock:
            run = self._runs.get(str(trusted))
            if run is not None:
                run["abandoned"] = True

    def poll(self, trusted, owner):
        """RUNNING while *trusted* is being verified; (payload, verification) once
        *owner*'s run finished, raising what the run raised; None when there is none."""
        with self._lock:
            run = self._runs.get(str(trusted))
            if run is None:
                return None
            if not run["done"]:
                return self.RUNNING
            del self._runs[str(trusted)]
        if run["owner"] != owner or run["abandoned"]:
            return None  # an earlier attempt's result, for a candidate that is gone
        if run["error"] is not None:
            raise run["error"]
        return run["payload"], run["result"]

    def start(self, trusted, owner, payload, check):
        """Run *check* on *owner*'s candidate in *trusted*; *payload* comes back with its result."""
        run = {"owner": owner, "payload": payload, "done": False, "abandoned": False,
               "result": None, "error": None}
        with self._lock:
            if str(trusted) in self._runs:
                raise RuntimeError(f"{trusted} is already being verified")
            self._runs[str(trusted)] = run

        def body():
            try:
                with self._slots:
                    with self._lock:
                        abandoned = run["abandoned"]
                    if not abandoned:  # a stopped chat's queued run never takes the verifier
                        run["result"] = check()
            except BaseException as exc:  # noqa: BLE001 - raised again on the engine thread by poll()
                run["error"] = exc
            with self._lock:
                run["done"] = True
            if self.background:
                self._wake()

        if self.background:
            threading.Thread(target=body, name=f"verify {Path(trusted).name}", daemon=True).start()
        else:
            body()

    def forget(self, trusted):
        with self._lock:
            self._runs.pop(str(trusted), None)


_VERIFICATION_NOTE = "> **Verification note:** "


def _same_verification_failure(candidate, base):
    """True only when the base commit failed the same verifier in exactly the same way.

    Compares the digest of each run's whole output (elapsed times masked), not the
    12000-character tail kept in detail, so a change that breaks a different test
    early in a long output still counts as a new failure. A run that printed
    nothing never matches: an empty failure says nothing about which check failed.
    """
    if base is None or base.passed or base.timed_out or candidate.exit_code != base.exit_code:
        return False
    if not candidate.detail.strip() or not base.detail.strip():
        return False
    return candidate.output_digest is not None and candidate.output_digest == base.output_digest


def _with_verification_note(body, note):
    if not note:
        return body
    return body.rstrip() + "\n\n" + _VERIFICATION_NOTE + note


class Engine(workflow_lifecycle.DirectLifecycle):
    def __init__(self, store, cfg, gitea_client, capacity, *, workspace_root, token, clock=time.time,
                 wake=None, mirror=None, beads=False, opencode_runtime=None, background_verify=False,
                 alert=view_registry.record_alert, disk_usage=shutil.disk_usage):
        self.store, self.cfg, self.git, self.capacity = store, cfg, gitea_client, capacity
        # beads: plan Local direct tasks into beads. mirror: a BeadsMirror, or None to skip mirroring.
        self.beads, self.mirror = beads, mirror
        self.opencode_runtime = opencode_runtime
        self.workspace_root, self.token, self.clock = Path(workspace_root), token, clock
        self.alert, self.disk_usage = alert, disk_usage
        # Serializes the engine's own passes (tick, recover). HTTP handlers never
        # take it: they only record a request and wake the engine.
        self.lock = threading.RLock()
        self.wake = wake  # an Event-like with set(); wakes the engine loop early
        self._failures = {}  # thread id -> (consecutive raising steps, first failure time)
        # attempt id -> the needs-owner question a run that cannot hand off left; memory only, since a
        # restart imports the candidate again and reads it again.
        self._asked = {}
        self._launch_failures = {}  # thread id -> (consecutive failed launches, first failure time)
        self._unmergeable = {}  # thread id -> (head sha, first seen unmergeable)
        self._mirror_linked = set()  # (bead, bead it depends on) seen in bd or linked by this controller
        self._mirror_links_at = 0  # when the next bd dependency link reconcile may run
        self._pulls_sync_at = 0  # when the next post-completion open-pull refresh may run (map-kmtf.10)
        # container -> broker token of a live Claude Code attempt, for its resumed
        # turns. Memory only: after a restart queued messages become a follow-up task.
        self._grants = {}
        # Per-worker compute tokens for `vapula run` over the port-8801 worker listener.
        self.worker_compute_tokens = compute.WorkerComputeTokens()
        # background_verify: run project verification off the engine thread (the service does).
        self.verifications = Verifications(background_verify, wake=self._wake)
        from vapula.team_engine import TeamRunner  # imports this module
        self.team = TeamRunner(self)

    def _clean(self, exc, limit=500):
        """Error text safe to store or log: the Gitea token never leaves the engine."""
        text = str(exc)
        if self.token:
            text = text.replace(self.token, "[redacted]")
        return text[-limit:]

    def running_count(self, agent_id=None):
        running = self.store.running_by_agent()
        return sum(running.values()) if agent_id is None else running.get(agent_id, 0)

    def worker_wait(self, agent_id):
        contact = self.cfg.contact(agent_id)
        return agents.worker_wait(contact, self.running_count(agent_id)) if contact is not None else ""

    def step(self, thread):
        handler = getattr(self, f"_on_{thread['state'].replace('-', '_')}", None)
        if handler is None:
            return
        try:
            handler(thread)
        except Exception as exc:  # noqa: BLE001 - a thread's failure is its own state
            try:
                self._step_failed(thread, exc)
            except Exception:  # noqa: BLE001 - step never raises
                pass
        else:
            self._failures.pop(thread["id"], None)

    @staticmethod
    def _transient(exc):
        """Errors that say the network or Gitea is briefly away, not that the thread is broken."""
        if isinstance(exc, GiteaError):
            return exc.status in (0, 429) or exc.status >= 500
        return isinstance(exc, OSError)

    @staticmethod
    def _network(exc):
        """Errors that say Gitea or the network is away; narrower than _transient.

        A worker-owned file the controller cannot read is an OSError too, but it
        is the candidate's fault, so only connection errors and git's own
        unreachable-remote messages count.
        """
        if isinstance(exc, GiteaError):
            return exc.status in (0, 429) or exc.status >= 500
        if isinstance(exc, subprocess.CalledProcessError):
            text = f"{exc.stderr or ''}{exc.output or ''}"
            if isinstance(text, bytes):
                text = text.decode(errors="replace")
            return any(sign in text for sign in GIT_NETWORK_SIGNS)
        return isinstance(exc, (ConnectionError, TimeoutError, socket.gaierror))

    def _step_failed(self, thread, exc):
        """Record one raising step; give the thread up after too many in a row."""
        detail = self._clean(exc)
        print(f"vapula: {thread['id']} {thread['state']}: {detail}", file=sys.stderr)
        current = self.store.thread(thread["id"])
        if current is None or current["state"] != thread["state"]:
            self._failures.pop(thread["id"], None)  # it moved on before failing
            return
        if (thread["state"] in {"queued", "awaiting-ci"} and self._transient(exc)
                or thread["state"] == "publishing" and self._network(exc)):
            # A network blip or Gitea restart: note it, but never count toward giving up.
            # A publishing thread keeps the agent's work until Gitea is back.
            self.store.set_state(thread["id"], thread["state"], detail)
            return
        count, first_at = self._failures.get(thread["id"], (0, self.clock()))
        count += 1
        self._failures[thread["id"]] = (count, first_at)
        if count < MAX_STEP_FAILURES or self.clock() - first_at < GIVE_UP_AFTER_SECONDS:
            self.store.set_state(thread["id"], thread["state"], detail)
            return
        reason = f"gave up after repeated errors: {self._clean(exc, 300)}"
        attempt = self.store.current_attempt(thread["id"])
        if attempt and not attempt["finished_at"]:
            if thread["state"] in {"starting", "planning", "running"} and attempt["container"]:
                try:
                    self._stop_attempt(attempt)
                except Exception as stop_exc:  # noqa: BLE001 - never abandon a live worker
                    self.store.set_state(thread["id"], thread["state"],
                                         f"{detail}; could not stop the worker to give up: "
                                         f"{self._clean(stop_exc, 200)}")
                    return
            self.store.update_attempt(attempt["id"], status="abandoned", detail=reason,
                                      finished_at=now())
        self._failures.pop(thread["id"], None)
        self.store.set_state(thread["id"], "stalled", reason)

    def _wait(self, thread, reason):
        """Keep a queued thread waiting (held); touch its row only when that changes."""
        if thread["reason"] != reason or not thread.get("held"):
            self.store.set_state(thread["id"], thread["state"], reason, held=True)

    def local_slot_wait(self, provider, resolved):
        """Admit a configured local engine before creating a worker attempt.

        Antigravity has a worker cap of its own (antigravity.MAX_WORKERS): a full cap, or a
        Docker that cannot count it, waits like a busy local model slot.
        """
        if provider == "antigravity":
            from fleet import antigravity
            try:
                busy = antigravity.running() >= antigravity.MAX_WORKERS
            except (OSError, RuntimeError, subprocess.SubprocessError):
                busy = True
            return capacity.LOCAL_SLOT_WAIT if busy else None
        if provider not in usage.LOCAL_TIERS or resolved is None:
            return None
        wait = self.capacity.local_wait(resolved.model, resolved.endpoint)
        return wait if isinstance(wait, str) and wait else None

    def _ensure_repo(self, thread, *, team=False):
        """Create the private repository of a thread that named none; idempotent.

        The description marks the repository as this thread's, so a restart after
        a lost response adopts it instead of creating a second one.
        """
        if thread["repo"]:
            return thread
        org = self.cfg.new_repo_org
        marker = f"fleet thread {thread['id']}"
        last = ""
        for attempt in range(NAME_ATTEMPTS):
            suffix = (thread["id"][2:6] if attempt == 0 else
                      hashlib.blake2s(f"{thread['id']}:{attempt}".encode(), digest_size=4).hexdigest())
            name = naming.provisional_name(thread["instruction"], suffix)
            try:
                self.git.create_org_repo(org, name, marker)
            except GiteaError as exc:
                if exc.status not in {409, 422}:
                    raise
                last = self._clean(exc, 200)
                existing = self.git.request(f"/repos/{org}/{name}")
                if not isinstance(existing, dict) or existing.get("description") != marker:
                    continue
            if team:
                self.store.set_team_repo(thread["id"], f"{org}/{name}")
            else:
                self.store.set_repo(thread["id"], f"{org}/{name}", created=True)
            return self.store.thread(thread["id"])
        raise RuntimeError(f"could not find a free repository name: {last}")

    # queued -> starting -> running
    def _on_queued(self, thread):
        contact = self._job_contact(thread)
        if contact is None or "direct" not in contact.modes:
            self.store.set_state(thread["id"], "failed", f"contact {thread['contact']} cannot take direct tasks")
            return
        thread = self._ensure_repo(thread)
        goal = self.goal(thread)
        if goal is not None:
            thread = self._goal_next(thread, goal)
            if thread is None:
                return  # the loop ended: it publishes or failed
        previous = self.store.current_attempt(thread["id"])
        if (previous and previous["finished_at"] and previous["container"]
                and previous["container"] in isolation.running_containers("fleet-direct-")):
            self._wait(thread, f"waiting for cleanup of {previous['container']}")
            return
        planning = self.beaded(thread) and thread["bead_seq"] == 0
        if not planning and (wait := self.worker_wait(contact.id)):
            self._wait(thread, wait)
            return
        help_reservation = self.store.coordination_help_reservation(thread["id"])
        if help_reservation and help_reservation["released_at"] is not None:
            self.store.set_state(thread["id"], "failed", "help reservation is no longer active")
            return
        quota_prior = (None if help_reservation else
                       self.store.continuation_source(thread["id"], thread["followups"], thread["bead_seq"]))
        if help_reservation:
            self.capacity.refresh()
            current, reason = self.capacity.decide(contact)
            if current != help_reservation["provider"]:
                self.store.set_state(thread["id"], "failed",
                                     f"help capacity changed before launch: {reason or 'provider changed'}")
                return
            provider = current
        else:
            # A local continuation takes the local model; a usage pause resumes on the provider it paused on.
            provider, reason = (("local", "") if quota_prior and quota_prior["status"] != "usage-wait"
                                else self._decide_capacity(self._usage_contact(thread, contact), thread))
        if provider is None:
            until = (None if contact.tier in usage.LOCAL_TIERS
                     else self._blocked_until(self._usage_contact(thread, contact)))
            if until is not None:
                self.store.set_state(thread["id"], "usage-wait", reason, resume_at=self._recheck_at(until))
                return
            self._wait(thread, reason)
            return
        if thread.get("project_id"):
            self._start_project_plan(thread, provider)
            return
        if planning:
            self._start_planning(thread)
            return
        self._launch(thread, provider)

    def beaded(self, thread):
        """True for a direct task that is planned into beads: every direct contact, Local or frontier.

        Only the model differs: a frontier thread's planner and beads run the
        same planning, per-bead worker, verification and landing path.
        A project's planning chat is not: its turns plan a project, they never build.
        """
        return bool(self.beads and self.cfg.contact(thread["contact"]) is not None
                    and not thread.get("project_id") and not thread.get("goal_json")
                    and self.store.coordination_help_reservation(thread["id"]) is None)

    @staticmethod
    def goal(thread):
        """A goal job's spec (vapula.goals), or None for every other chat."""
        return goals.load(thread)

    def series_repo(self, thread):
        """True when the thread lands its work through the thread repository: beads or goal iterations."""
        return self.beaded(thread) or bool(thread.get("goal_json"))

    def _settings(self, thread):
        """The repository's settings, with a created repository held to the defaults.

        A created repository's .fleet.json is agent-authored: its work lands on
        main unreviewed, so it may never raise later attempts' spend caps or
        replace the controller's verification command.
        """
        repo, base = thread["repo"], thread.get("base_branch")
        settings = dict(self.git.settings(repo, base=base) if base else self.git.settings(repo))
        if base:
            settings["integration_branch"] = base
        if thread["repo_created"]:
            # A token cap the repository sets can only lower spend, so it is kept as is.
            settings["broker_deadline_seconds"] = min(
                settings.get("broker_deadline_seconds", project.DEFAULTS["broker_deadline_seconds"]),
                project.DEFAULTS["broker_deadline_seconds"])
            settings["verify_command"] = project.DEFAULTS["verify_command"]
            settings["verify_timeout_seconds"] = project.DEFAULTS["verify_timeout_seconds"]
            settings["e2e_command"] = project.DEFAULTS["e2e_command"]
            settings["e2e_timeout_seconds"] = project.DEFAULTS["e2e_timeout_seconds"]
            settings["publication_review"] = project.DEFAULTS["publication_review"]
        return settings

    def verify_command(self, thread):
        """The command publishing runs to check the thread's work (the same one _on_publishing uses)."""
        return self._settings(thread)["verify_command"]

    def _branch(self, thread):
        if thread["repo_created"]:
            return "main"
        n = thread["followups"]
        return f"direct/{thread['id']}" if n == 0 else f"direct/{thread['id']}-{n + 1}"

    def _live_agent(self, agent_id):
        """Return an active fleet agent when this config is backed by fleet settings."""
        settings = getattr(self.cfg, "settings", None)
        if not callable(settings):
            return None, False
        document = settings()
        agent = document.agent(agent_id)
        return (agent if agent is not None and not agent.archived else None), True

    def _planner_agent(self, provider, contact_id, resolved):
        """Identify the fleet agent selected by planner_engine's precedence."""
        settings_method = getattr(self.cfg, "settings", None)
        if not callable(settings_method):
            return contact_id
        settings = settings_method()
        own = settings.agent(contact_id) if contact_id else None

        def runs(agent):
            if agent.engine.runtime == "auto":
                from fleet import settings as fleet_settings
                return (provider in fleet_settings.AUTO_PROVIDERS
                        or (provider == "local" and bool(agent.engine.fallback_model)))
            return agent.engine.provider == provider

        candidates = ([own] if own is not None else [])
        candidates.extend(a for a in settings.active() if a.engine.runtime == "auto")
        candidates.extend(a for a in settings.active() if a.engine.provider == provider)
        for agent in candidates:
            if not agent.archived and runs(agent) and settings.engine_for(agent, provider) == resolved:
                return agent.id
        return ""

    def _target(self, thread):
        """(settings, base, branch) for a launch, or None once a vanished repository failed the thread."""
        repo = thread["repo"]
        try:
            settings = self._settings(thread)
            base = "main" if thread["repo_created"] else settings["integration_branch"]
            # For a created repository this is also the existence check: its
            # settings read falls back to defaults when the repository is gone.
            if thread.get("base_branch"):
                if not self.git.branch_exists(repo, base):
                    self.store.set_state(thread["id"], "failed", f"base branch {base!r} no longer exists in {repo}")
                    return None
            else:
                self.git.ensure_branch(repo, base)
        except Exception as exc:
            if getattr(exc, "status", None) == 404 and not self.git.repo_exists(repo):
                self.store.set_state(thread["id"], "failed", f"repository {repo} no longer exists in Gitea")
                return None
            raise
        source = f"refs/remotes/origin/{base}" if thread.get("base_branch") else base
        return settings, source, self._branch(thread)

    def _launch(self, thread, provider):
        repo = thread["repo"]
        created = bool(thread["repo_created"])
        target = self._target(thread)
        if target is None:
            return
        settings, base, branch = target
        previous = self.store.current_attempt(thread["id"])
        is_help = self.store.coordination_help_reservation(thread["id"]) is not None
        quota_source = (None if is_help else
                        self.store.continuation_source(thread["id"], thread["followups"], thread["bead_seq"]))
        usage_resume = quota_source is not None and quota_source["status"] == "usage-wait"
        if quota_source is not None and not usage_resume:
            provider = "local"
        # Tell a retry why its predecessor was refused; launch failures say nothing useful to an agent.
        previous_failure = (previous["detail"] if previous and previous["detail"] and not previous["commit_sha"]
                            and previous["status"] != "launch-failed" else "")
        bead = self._current_bead(thread)
        goal = self.goal(thread)
        agent = thread["contact"]
        # The owner replied to, or retried, a stopped or stalled thread: continue its unpublished work.
        owner_relaunch = (quota_source is None and previous is not None
                          and (thread["reason"] == RETRY_REQUESTED or self.store.pending_messages(thread["id"])))
        if goal is not None:
            # A fresh worker per iteration, on the thread repository's latest committed iteration.
            n = thread["bead_seq"]
            count = self.store.attempt_count(thread["id"], n) + 1
            workdir = self.workspace_root / f"{thread['id']}-{thread['followups'] + 1}-iter{n}-{count}"
            thread_repo = self.thread_repo(thread)
            clone, source = str(thread_repo), self._ensure_thread_repo(thread, base, branch)
            previous_failure = ""  # the goal prompt's iteration log says why earlier iterations failed
        elif bead is None:
            n = 0
            workdir = self.workspace_root / f"{repo.replace('/', '-')}-{thread['id']}-{thread['followups'] + 1}"
            if quota_source is not None:
                workdir = self.workspace_root / (f"{repo.replace('/', '-')}-{thread['id']}-{thread['followups'] + 1}"
                                                 f"-{'resume' if usage_resume else 'local'}-"
                                                 f"{self.store.attempt_count(thread['id'], 0) + 1}")
            clone, source = self.git.clone_url(repo), base
        else:
            # A fresh worker per bead, on the thread repository's latest verified commit.
            n, beads = bead
            count = self.store.attempt_count(thread["id"], n) + 1
            workdir = self.workspace_root / f"{thread['id']}-{thread['followups'] + 1}-bead{n}-{count}"
            thread_repo = self.thread_repo(thread)
            clone, source = str(thread_repo), self._ensure_thread_repo(thread, base, branch)
            if previous and previous["bead_seq"] != n:
                previous_failure = ""  # another bead's (or the planner's) outcome
        # The service-owned OpenCode runtime has no read-only launch contract;
        # fleet.launch does, so helpers must take that restricted worker path.
        use_opencode = provider in usage.LOCAL_TIERS and self.opencode_runtime is not None and not is_help
        # The agent's engine from the fleet settings. Without one nothing runs: the owner sees why and
        # retries once the agent is back (a runtime's default model never stands in for an agent).
        live_agent, live_settings = self._live_agent(agent)
        resolved, refused = None, ""
        if live_settings and live_agent is None:
            refused = f"no active agent {agent} is available to launch this task"
        else:
            try:
                resolved = self.cfg.engine_for(agent, provider)
            except ValueError as exc:
                refused = f"agent {agent} cannot run {provider}: {exc}"
            if resolved is None and not refused:
                refused = f"no active agent {agent} resolves for {provider}"
        if refused:
            self.store.set_state(thread["id"], "stalled", f"{refused}; restore the agent, then retry")
            return
        model = resolved.model
        if self.store.coordination_help_reservation(thread["id"]) and provider in usage.LOCAL_TIERS:
            try:
                if self.capacity.strict_local_free(model, resolved.endpoint) <= 0:
                    raise capacity.CapacityUnavailable("local model is busy")
            except capacity.CapacityUnavailable as exc:
                self.store.set_state(thread["id"], "failed", f"help capacity changed before launch: {exc}")
                return
        wait = self.local_slot_wait(provider, resolved)
        if wait:
            self._wait(thread, wait)
            return
        attempt_id = self.store.new_attempt(thread["id"], branch, str(workdir), provider,
                                            bead_seq=n, runtime="opencode" if use_opencode else "openhands",
                                            model=model, agent=agent,
                                            continuation_of=quota_source["id"] if quota_source else 0)
        self.store.set_state(thread["id"], "starting")
        name = isolation.new_direct_name()
        # Recorded before Docker can run it: the reaper stops only containers this store knows.
        self.store.update_attempt(attempt_id, container=name)
        spawn_settings = settings
        if goal is not None:
            # The broker refuses this worker past the goal's remaining budget and wall clock.
            spawn_settings = self._goal_grant(thread, goal, settings)
            # Only broker-metered providers spend the goal's tokens; local and Antigravity are charged 0.
            # 0 when the goal sets no token limit: the grant then has none either.
            self.store.update_attempt(attempt_id, token_budget=(spawn_settings["broker_budget"] or 0)
                                      if provider in usage.METERED else 0)
            self.store.goal_iteration_start(thread["id"], thread["followups"], n, attempt_id)
        carried = None
        try:
            paused = (self._paused_with_wip(quota_source)
                      if usage_resume and not Path(quota_source["workspace"]).is_dir() else None)
            if paused is not None:
                # The paused checkout is gone from this machine; its work was pushed to a WIP ref.
                recovery.prepare(workdir, self.git.clone_url(repo), branch, token=self.token,
                                 source=paused["wip_sha"],
                                 fetch_ref=recovery.wip_ref(thread["id"], paused["id"]))
                starting_sha = paused["starting_sha"]
            elif quota_source is not None:
                if not Path(quota_source["workspace"]).is_dir():
                    raise RuntimeError("quota handoff workspace is missing")
                recovery.import_candidate(quota_source["workspace"], workdir, clone, branch,
                                          token=self.token, starting_sha=quota_source["starting_sha"])
                starting_sha = quota_source["starting_sha"]
            elif carried := (owner_relaunch and self._carry_over(thread, n, workdir, clone, branch)):
                starting_sha = carried["starting_sha"]
            else:
                _, starting_sha = recovery.prepare(workdir, clone, branch, token=self.token, source=source)
            self.store.update_attempt(attempt_id, starting_sha=starting_sha)
            pending = self.store.pending_messages(thread["id"])
            follow_ups = [m["text"] for m in self._delivered(thread)] + [m["text"] for m in pending]
            if goal is not None:
                iterations = self.store.goal_iterations(thread["id"], thread["followups"])
                prompt = goals.prompt(repo=repo, instruction=thread["instruction"], goal=goal, n=n,
                                      iterations=iterations, last_check=goals.last_check(iterations),
                                      follow_ups=follow_ups, verify_command=settings["verify_command"])
            elif bead is None:
                prompt = direct_prompt(repo=repo, instruction=thread["instruction"], follow_ups=follow_ups,
                                       verify_command=settings["verify_command"], new_repo=created,
                                       existing_work=self._existing_work(thread),
                                       previous_failure=previous_failure, workspace=workdir,
                                       compute_enabled=self.cfg.compute.enabled)
                if self.store.coordination_help_reservation(thread["id"]):
                    prompt = (f"You are assisting another agent in {repo}. Read the repository and answer "
                              "the request with concrete evidence. Do not edit files, commit, push, or open "
                              f"a pull request.\n\n{thread['instruction']}")
            else:
                prompt = bead_prompt(repo=repo, task_line=thread["instruction"].splitlines()[0],
                                     bead=beads[n - 1], n=n, total=len(beads),
                                     done_titles=[b["title"] for b in beads if b["state"] == "done"],
                                     skipped=[(b["title"], needs_owner_parts(b["note"])[0])
                                              for b in beads if b["state"] == NEEDS_OWNER],
                                     verify_command=settings["verify_command"], new_repo=created,
                                     follow_ups=follow_ups, previous_failure=previous_failure,
                                     workspace=workdir, compute_enabled=self.cfg.compute.enabled)
            if not is_help:
                prompt += screenshot_instruction(attempt_id)
                prompt += try_it.instruction(try_it.start_command(settings))
            if usage_resume:
                prompt += USAGE_CONTINUE
            elif quota_source is not None:
                prompt += ("\n\nThe frontier subscription reached its usage limit. Continue this same task "
                           "from the files already present in this workspace. Check the existing edits and "
                           "finish the unfinished work; do not repeat completed beads.")
            elif carried:
                prompt += CARRIED_WORK
            worker = self.spawn(attempt_id, workdir, name, prompt, provider, resolved, spawn_settings,
                                use_opencode=use_opencode, resumable=True, read_only=is_help,
                                agent_id=agent)
        except Exception as exc:  # noqa: BLE001 - hand the thread back to the queue
            reason = self.abort_spawn(attempt_id, name, exc, use_opencode=use_opencode)
            if reason == capacity.LOCAL_SLOT_WAIT and not self.store.coordination_help_reservation(thread["id"]):
                self.store.set_state(thread["id"], "queued", reason, held=True)
                return
            reason = f"launch failed: {reason}"
            if self.store.coordination_help_reservation(thread["id"]):
                self.store.set_state(thread["id"], "failed", reason)
                return
            # step() never sees this failure, so count it here: a launch that
            # always fails (bad clone, broken image) must not relaunch forever.
            count, first_at = self._launch_failures.get(thread["id"], (0, self.clock()))
            count += 1
            if count >= MAX_STEP_FAILURES and self.clock() - first_at >= GIVE_UP_AFTER_SECONDS:
                self._launch_failures.pop(thread["id"], None)
                self.store.set_state(thread["id"], "stalled", f"gave up after {count} failed launches; {reason}")
                return
            self._launch_failures[thread["id"]] = (count, first_at)
            self.store.set_state(thread["id"], "queued", reason)
            return
        self._launch_failures.pop(thread["id"], None)
        for message in pending:
            self.store.mark_delivered(message["id"], attempt_id, via="prompt")
        if not use_opencode:
            self.record_worker(attempt_id, worker)
        if usage_resume:
            self.store.update_attempt(quota_source["id"], status="continued",
                                      detail=f"continued on {provider} after its usage reset")
            self.store.add_events(thread["id"], [{"id": f"usage-resume-{attempt_id}", "timestamp": now(),
                                                   "type": "fleet.say",
                                                   "text": f"Usage available again; {provider} continues where "
                                                           "the paused session stopped."}],
                                  bead_seq=n, series=thread["followups"])
        elif quota_source is not None:
            self.store.update_attempt(quota_source["id"], status="continued",
                                      detail=f"continued on local model {model}")
            self.store.add_events(thread["id"], [{"id": f"quota-switch-{attempt_id}", "timestamp": now(),
                                                   "type": "fleet.say",
                                                   "text": f"Frontier usage exhausted; continuing this task on local model {model}."}],
                                  bead_seq=n, series=thread["followups"])
        elif carried:
            self.store.add_events(thread["id"], [{"id": f"carry-over-{attempt_id}", "timestamp": now(),
                                                   "type": "fleet.say",
                                                   "text": "Continuing from the unpublished work of the "
                                                           "previous run instead of starting over."}],
                                  bead_seq=n, series=thread["followups"])
        self.store.set_state(thread["id"], "running")

    def _paused_with_wip(self, attempt):
        """The attempt, or its nearest continuation ancestor, whose paused work was pushed to a WIP ref."""
        seen = set()
        while attempt is not None and attempt["id"] not in seen:
            if attempt["wip_sha"]:
                return attempt
            seen.add(attempt["id"])
            attempt = self.store.attempt(attempt["continuation_of"]) if attempt["continuation_of"] else None
        return None

    def _carry_over(self, thread, n, workdir, clone, branch):
        """Import the newest unpublished work of this series and bead into *workdir*.

        Returns the attempt it came from, or None when no earlier attempt left
        changes; *workdir* is then absent, for recovery.prepare to clone afresh.
        """
        sources = [a for a in reversed(self.store.attempts(thread["id"]))
                   if a["series"] == thread["followups"] and a["bead_seq"] == n and not a["role"]
                   and not a["commit_sha"] and a["starting_sha"]
                   and a["status"] not in {"launch-failed", "continued", "released"}
                   and Path(a["workspace"]).is_dir()]
        for source in sources[:CARRY_LOOKBACK]:
            try:
                candidate = recovery.import_candidate(source["workspace"], workdir, clone, branch,
                                                      token=self.token, starting_sha=source["starting_sha"])
            except Exception as exc:  # noqa: BLE001 - an unimportable leftover is skipped, not fatal
                if self._network(exc):
                    raise
                print(f"vapula: {thread['id']} could not carry over attempt {source['id']}: "
                      f"{self._clean(exc)}", file=sys.stderr)
                candidate = None
            if candidate and candidate.changed:
                return source
            if workdir.exists() or workdir.is_symlink():
                _remove_tree(workdir)
        return None

    def _decide_capacity(self, contact, thread):
        """Call capacity.decide with thread context when supported (fake/mock capacities may take 1 arg)."""
        try:
            return self.capacity.decide(contact, work=thread)
        except TypeError:
            return self.capacity.decide(contact)

    def quota_fallback(self, thread, attempt, agent=None):
        """A terminal frontier attempt may continue locally only after an explicit usage-limit error."""
        contact = agents.job_contact(self.cfg.contact(agent or thread["contact"]), thread.get("past_gate"))
        if (attempt["provider"] not in usage.AUTO_PROVIDERS or contact is None
                or not contact.local_fallback):
            return False
        if usage.requires_frontier_model(thread):
            return False
        if not self.usage_limit_hit(attempt):
            return False
        self.capacity.refresh()
        provider, _ = self._decide_capacity(contact, thread)
        return provider == "local"

    def usage_limit_hit(self, attempt):
        """True when the attempt's own events or recorded error detail carry a subscription usage-limit error."""
        events = [event for word in usage.LIMIT_SEARCH for event in self.store.attempt_events_saying(attempt, word)]
        if usage.limit_hit(events):
            return True
        return bool(attempt.get("detail") and usage.limit_error(attempt["detail"]))

    def sign_in_expired(self, attempt):
        """True when an Antigravity attempt ended on agy's expired sign-in."""
        if attempt["provider"] != "antigravity":
            return False
        return usage.auth_expired([event for sign in usage.AUTH_SIGNS
                                   for event in self.store.attempt_events_saying(attempt, sign)])

    def _job_contact(self, thread):
        """The thread's agent as its usage gate sees it: the job's past_gate override wins."""
        return agents.job_contact(self.cfg.contact(thread["contact"]), thread.get("past_gate"))

    def _planner_contact(self, thread):
        """The planner's Auto contact, with its job's usage gate allowance: the planner spends
        frontier usage for that job, so a past-gate job's planner waits only at the vendor limit."""
        job = self._job_contact(thread)
        return replace(PLANNER_CONTACT, past_gate=bool(job and job.past_gate))

    def _blocked_until(self, contact):
        """capacity.blocked_until as a finite epoch, or None (unknown, unblocked, or not a number)."""
        until = self.capacity.blocked_until(contact)
        if isinstance(until, bool) or not isinstance(until, (int, float)) or not math.isfinite(until):
            return None
        return float(until)

    def _recheck_at(self, until):
        """*until* as a stored time, or a recheck interval from now when it is unknown or already past.

        A vendor's stale reset time must not make every tick poll usage again."""
        now_ = self.clock()
        return _iso(until if until is not None and until > now_ else now_ + capacity.USAGE_RECHECK_SECONDS)

    def _resume_at(self, contact):
        """When a usage-wait thread should next check usage: the reset, else a recheck interval from now."""
        return self._recheck_at(self._blocked_until(contact) if contact is not None else None)

    def _merged(self, thread, reason="", **fields):
        """Mark *thread* merged, then delete the WIP refs its paused attempts left on Gitea."""
        self.store.set_state(thread["id"], "merged", reason, **fields)
        self._drop_wip_refs(thread)

    def _drop_wip_refs(self, thread):
        """Delete the WIP refs of *thread*'s attempts that saved one, and forget their wip_sha.

        Only for threads that will not resume from them (merged, deleted, released): a cleared
        wip_sha keeps a later launch from fetching a ref that is gone. Without WIP attempts
        there is no network call. A failure is logged and never raised: the refs only waste
        space, and the next drop for this thread tries again."""
        saved = [a for a in self.store.attempts(thread["id"]) if a["wip_sha"]]
        if not saved:
            return False
        by_repo = {}
        for attempt in saved:
            by_repo.setdefault(self.wip_repo(thread, attempt), []).append(attempt)
        dropped = True
        for repo, attempts in by_repo.items():
            refs = [recovery.wip_ref(thread["id"], a["id"]) for a in attempts]
            try:
                # The same remote the pause saved to, also for beaded threads and team pieces.
                recovery.delete_wip_refs(self.git.clone_url(repo), refs, token=self.token)
            except Exception as exc:  # noqa: BLE001 - cleanup never blocks the state change
                print(f"vapula: {thread['id']} could not delete {len(refs)} WIP ref(s) on {repo}: "
                      f"{self._clean(exc)}", file=sys.stderr)
                dropped = False
                continue
            for attempt in attempts:
                self.store.update_attempt(attempt["id"], wip_sha="")
        return dropped

    def wip_repo(self, thread, attempt):
        """The repository a paused attempt's WIP ref lives in: a team piece's own, else the thread's."""
        if thread["kind"] == "team" and attempt["piece_id"]:
            piece = self.store.piece(thread["id"], attempt["piece_id"])
            if piece is not None:
                return piece["repo"]
        return thread["repo"]

    def _pause_for_usage(self, thread, attempt, contact=None, save=True):
        """Save a frontier attempt that hit its usage limit to its WIP ref and wait for the reset.

        The worker checkout stays on disk for the resume; the WIP ref is the copy off this machine.
        A failed save is reported as an event and the job still pauses. *contact* overrides the
        thread's (a planner waits on the planner's Auto contact); *save* False keeps only the local checkout."""
        contact = contact or self._job_contact(thread)
        sha = self._save_usage_wip(thread, attempt) if save else ""
        self.forget_usage(attempt["provider"])
        self.capacity.refresh()
        available, why = self.capacity.decide(contact) if contact is not None else (None, "")
        # Admission ignores Codex's five_hour window, so decide can admit a provider that a full
        # window still blocks; blocked_until sees every blocking window.
        blocked = (self._blocked_until(replace(contact, provider=attempt["provider"]))
                   if contact is not None and attempt["provider"] in usage.PROVIDERS else None)
        # A job past the gate is admitted until 100%, so a refusal while a window reads just under
        # it (rounding, poll lag) is the vendor limit, not a mystery: wait for that window's reset
        # as the fleet gate sees it, and do not count it toward the stall.
        near_limit = (contact is not None and contact.past_gate and attempt["provider"] in usage.PROVIDERS
                      and available == attempt["provider"] and blocked is None
                      and self.capacity.over_fleet_gate(attempt["provider"]))
        if near_limit:
            self.store.update_attempt(attempt["id"], status="usage-wait", wip_sha=sha, finished_at=now())
            until = self._blocked_until(replace(contact, provider=attempt["provider"], past_gate=False))
            self.store.set_state(thread["id"], "usage-wait",
                                 f"{attempt['provider']} hit its usage limit; waiting for usage reset",
                                 resume_at=self._recheck_at(until), usage_pauses=thread["usage_pauses"])
            return
        # The provider refused with a limit error although no window blocks it: a few of these
        # in a row mean waiting will not help, so the owner is asked instead.
        pauses = thread["usage_pauses"] + (1 if available == attempt["provider"] and blocked is None else 0)
        if pauses >= USAGE_PAUSE_LIMIT:
            reason = (f"{attempt['provider']} kept refusing with a usage-limit error while its usage read "
                      "as available")
            self.store.update_attempt(attempt["id"], status="usage-wait", wip_sha=sha, detail=reason,
                                      finished_at=now())
            self.store.set_state(thread["id"], "stalled", reason, resume_at="", usage_pauses=0)
            return
        self.store.update_attempt(attempt["id"], status="usage-wait", wip_sha=sha, finished_at=now())
        reason = f"{attempt['provider']} hit its usage limit; waiting for usage reset"
        if isinstance(why, str) and why:
            reason += f" ({why})"
        if (contact is not None and not contact.provider and available in usage.PROVIDERS
                and not (available == attempt["provider"] and blocked is not None)):
            resume_at = ""  # an Auto contact resumes at once on whichever provider is free
        elif contact is not None and not contact.provider and available == attempt["provider"]:
            resume_at = self._recheck_at(blocked)  # the only pick is the provider still blocked
        else:
            resume_at = self._resume_at(contact)
        self.store.set_state(thread["id"], "usage-wait", reason, resume_at=resume_at, usage_pauses=pauses)

    @staticmethod
    def forget_usage(provider):
        """Have the broker poll *provider*'s usage afresh after its worker hit the limit; only
        Antigravity's is cached there (two minutes). Best effort: the cache expires anyway."""
        if provider != "antigravity":
            return
        try:
            broker_client.forget_usage(provider)
        except Exception as exc:  # noqa: BLE001 - a broker that is down reports no usage anyway
            print(f"vapula: could not drop the broker's {provider} usage ({type(exc).__name__})", file=sys.stderr)

    @staticmethod
    def _capacity_delay(retries):
        """Seconds before capacity retry number *retries* + 1, or None once the retries are spent."""
        if retries >= CAPACITY_RETRY_LIMIT:
            return None
        return min(CAPACITY_BACKOFF_SECONDS * 2 ** retries, CAPACITY_BACKOFF_MAX)

    def _capacity_retries(self, attempt):
        """How many of *attempt*'s continuation predecessors were capacity retries, in a row."""
        count, seen, prior_id = 0, set(), attempt["continuation_of"]
        while prior_id and prior_id not in seen:
            seen.add(prior_id)
            prior = self.store.attempt(prior_id)
            if prior is None or prior["detail"] != CAPACITY_RETRY:
                break
            count += 1
            prior_id = prior["continuation_of"]
        return count

    def _retry_capacity(self, thread, attempt):
        """Retry an Antigravity attempt that Google refused for capacity; False when it is not
        one, or its retries are spent (then it fails as usual). Not a usage pause: no usage is
        read, nothing counts toward the usage-limit stall, and the broker's usage stays."""
        if attempt["provider"] != "antigravity":
            return False
        if not usage.capacity_hit([event for sign in usage.CAPACITY_SIGNS
                                   for event in self.store.attempt_events_saying(attempt, sign)]):
            return False
        delay = self._capacity_delay(self._capacity_retries(attempt))
        if delay is None:
            return False
        sha = self._save_usage_wip(thread, attempt)
        # Status usage-wait: the resume continues this attempt's checkout, as after a usage pause.
        self.store.update_attempt(attempt["id"], status="usage-wait", wip_sha=sha, detail=CAPACITY_RETRY,
                                  finished_at=now())
        self.store.set_state(thread["id"], "usage-wait",
                             f"Google's model capacity is exhausted; retrying in {delay // 60 or 1} min",
                             resume_at=_iso(self.clock() + delay), usage_pauses=thread["usage_pauses"])
        return True

    def _save_usage_wip(self, thread, attempt):
        """Push a paused attempt's work to its WIP ref; its sha, or "" when it could not be saved."""
        ref = recovery.wip_ref(thread["id"], attempt["id"])
        wip_dir = Path(attempt["workspace"] + "-wip")
        sha = ""
        try:
            clone = (str(self.thread_repo(thread)) if self.series_repo(thread) and attempt["bead_seq"] >= 1
                     else self.git.clone_url(thread["repo"]))
            candidate = recovery.import_candidate(attempt["workspace"], wip_dir, clone, attempt["branch"],
                                                  token=self.token, starting_sha=attempt["starting_sha"])
            if candidate is None:
                raise RuntimeError("the worker checkout is missing")
            sha = recovery.save_wip(Path(candidate.workspace), ref,
                                    f"Vapula: work paused at a usage limit (attempt {attempt['id']})",
                                    token=self.token, remote_url=self.git.clone_url(thread["repo"]))
        except (RuntimeError, subprocess.CalledProcessError, OSError) as exc:
            self.store.add_events(thread["id"], [{"id": f"wip-unsaved-{attempt['id']}", "timestamp": now(),
                                                   "type": "fleet.say",
                                                   "text": "The paused work was not saved off this machine "
                                                           f"({self._clean(exc, 200)}); it stays in the local "
                                                           "workspace."}],
                                  bead_seq=attempt["bead_seq"], series=attempt["series"])
        finally:
            try:
                _remove_tree(wip_dir)  # the ref holds the commit; the worker checkout is what resumes
            except OSError as exc:
                print(f"vapula: {thread['id']} could not remove {wip_dir}: {self._clean(exc)}", file=sys.stderr)
        return sha

    def _usage_contact(self, thread, contact):
        """The contact whose usage a paused thread waits on: the planner's for a paused planner."""
        if self.beaded(thread) and thread["bead_seq"] == 0:
            source = self.store.continuation_source(thread["id"], thread["followups"], 0)
            if source is not None and source["status"] == "usage-wait":
                return self._planner_contact(thread)
        return contact

    # usage-wait -> queued
    def _on_usage_wait(self, thread):
        due = _epoch(thread["resume_at"])
        if due is not None and due > self.clock():
            return
        contact = self._job_contact(thread)
        if contact is None:
            self.store.set_state(thread["id"], "queued", "usage wait ended", resume_at="")
            return  # _on_queued fails a thread whose contact is gone
        contact = self._usage_contact(thread, contact)
        self.capacity.refresh()
        provider, _ = self._decide_capacity(contact, thread)
        # A local pick (an Auto contact that falls back) never waits for frontier usage.
        blocked = self._blocked_until(contact) if provider in usage.PROVIDERS else None
        if provider is not None and (blocked is None or blocked <= self.clock()):
            attempts = self.store.attempts(thread["id"])
            latest = attempts[-1] if attempts else None
            target = ("publishing" if latest and latest["status"] == "usage-wait"
                      and latest["role"] in {"publication-review", "publication-repair"} else "queued")
            self.store.set_state(thread["id"], target, "usage available again; resuming", resume_at="")
            return
        resume_at = self._recheck_at(blocked) if provider is not None else self._resume_at(contact)
        if resume_at != thread["resume_at"]:
            self.store.set_state(thread["id"], "usage-wait", thread["reason"], resume_at=resume_at)

    def _existing_work(self, thread):
        """True for a created repository whose main holds more than its initial commit:
        earlier work of this thread, or whatever moved main and refused its push."""
        tid = thread["id"]
        return bool(thread["repo_created"]) and (thread["followups"] > 0 or self.store.has_pushed_attempt(tid)
                                                 or self.store.has_rejected_push(tid))

    def _delivered(self, thread):
        """Messages already given to earlier attempts; a follow-up repeats them."""
        return [m for m in self.store.messages(thread["id"]) if m["attempt_id"] is not None]

    def _steering(self, thread):
        return [m["text"] for m in self._delivered(thread)]

    def _builder_summary(self, attempt):
        """Only the last top-level assistant text, never the worker conversation."""
        last = ""
        after = attempt["event_seq"]
        while True:
            batch = self.store.events(attempt["thread_id"], after=after)
            for row in batch:
                after = row["seq"]
                event = row["event"]
                if (row["role"] == attempt["role"] and row["piece_id"] == attempt["piece_id"]
                        # A bead's builder: its own bead's events, never a later bead's worker.
                        and (attempt["bead_seq"] < 1 or (row["bead_seq"], row["series"])
                             == (attempt["bead_seq"], attempt["series"]))
                        and event.get("type") == "token" and not event.get("childSessionId")
                        and isinstance(event.get("content"), str)):
                    last = event["content"]
            if len(batch) < 500:
                return last[-publication_review.SUMMARY_LIMIT:]

    def _final_assistant_text(self, attempt):
        """Last top-level assistant text from this attempt's cached events, or None."""
        after, last = attempt["event_seq"], None
        while True:
            batch = self.store.events(attempt["thread_id"], after=after)
            if not batch:
                return last
            for row in batch:
                after = row["seq"]
                event = row["event"]
                if (row["role"] == attempt["role"] and row["piece_id"] == attempt["piece_id"]
                        and (attempt["bead_seq"] < 1 or (row["bead_seq"], row["series"])
                             == (attempt["bead_seq"], attempt["series"]))
                        and event.get("type") == "token" and not event.get("childSessionId")
                        and isinstance(event.get("content"), str)):
                    last = event["content"]
            if len(batch) < 500:
                return last

    def worker(self, attempt):
        return isolation.Worker(attempt["container"], attempt["endpoint"], attempt["key"],
                                attempt["conversation"],
                                WORKER_RUNTIMES.get(attempt.get("runtime"), isolation.LEGACY))

    def _record_spend(self, attempt, spent):
        """Keep what the broker said a revoked grant spent (input plus output tokens).

        A record still counting open requests is charged the whole grant: they settle later."""
        if not isinstance(spent, dict):
            return
        tokens = [spent.get("input_tokens"), spent.get("output_tokens")]
        if not all(isinstance(t, int) and not isinstance(t, bool) and t >= 0 for t in tokens):
            return
        total = sum(tokens)
        if spent.get("pending_requests"):
            total = max(total, attempt.get("token_budget") or 0)
        self.store.update_attempt(attempt["id"], tokens_spent=total)

    def _save_worker_transcript(self, container, *, work="", attempt=None):
        """Save *container*'s Docker log before stopping it; failures only log one line."""
        from fleet import worker_transcript
        secrets = tuple(s for s in (self.token, self._grants.get(container)) if s)
        details = {"attempt": attempt["id"], "runtime": attempt["runtime"]} if attempt else None
        try:
            worker_transcript.save(
                self.workspace_root.parent / worker_transcript.DIRECTORY,
                container, work=work, details=details, secrets=secrets,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"vapula: could not save transcript for {container}: {self._clean(exc)}", file=sys.stderr)

    def _stop_attempt(self, attempt):
        self.worker_compute_tokens.revoke(attempt["container"])
        if attempt["runtime"] == "opencode" and self.opencode_runtime is not None:
            self.opencode_runtime.stop(attempt)
        else:
            self._save_worker_transcript(attempt["container"], work=attempt.get("thread_id", ""), attempt=attempt)
            self._record_spend(attempt, launch.stop_and_revoke(attempt["container"]))
        self._grants.pop(attempt["container"], None)
        if attempt["runtime"] in ("claude-code", "antigravity"):
            self._drop_claude_state(attempt)

    def _quiesce_attempt(self, attempt, states=None):
        """Prove a worker stopped and its grant was revoked before finishing it.

        *states* (isolation.container_states) answers for many attempts from one Docker call."""
        if attempt["cleanup_done"]:
            return
        name = attempt["container"]
        if name:
            self.worker_compute_tokens.revoke(name)
            # A failed launch can be marked finished while its container survives.
            # Inspect each such name directly; running_containers hides Docker errors.
            if not attempt["finished_at"]:
                state = "running"
            elif states is not None:
                state = states.get(name, "")
            else:
                state = isolation.container_state(name)
            if attempt["runtime"] == "opencode":
                if state:
                    self._stop_attempt(attempt)
            else:
                if state:
                    self._save_worker_transcript(name, work=attempt.get("thread_id", ""), attempt=attempt)
                stop = isolation.stop_worker if state else lambda _name: None
                self._record_spend(attempt, launch.stop_and_revoke(name, stop=stop, require_revoke=True))
                self._grants.pop(name, None)
                if attempt["runtime"] in ("claude-code", "antigravity"):
                    self._drop_claude_state(attempt)
        self.store.update_attempt(attempt["id"], cleanup_done=1)

    def _drop_claude_state(self, attempt):
        """Remove a stopped Claude Code or agy attempt's session directory; never blocks the thread."""
        from fleet import antigravity_worker, claude_worker
        worker = antigravity_worker if attempt["runtime"] == "antigravity" else claude_worker
        state = worker.state_dir(attempt["workspace"])
        try:
            if os.path.lexists(state):
                if state.is_dir() and not state.is_symlink():
                    isolation.reclaim_candidate(state)  # worker-written, possibly mode 0600
                _remove_tree(state)
        except Exception as exc:  # noqa: BLE001
            print(f"vapula: could not remove {state}: {self._clean(exc)}", file=sys.stderr)

    # Beaded threads: queued -> planning -> queued at bead 1
    def thread_repo(self, thread):
        """The controller's repository for one series of a beaded thread; beads land here in order."""
        return self.workspace_root / f"{thread['id']}-{thread['followups'] + 1}-thread"

    @staticmethod
    def _head(path):
        return subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"], capture_output=True,
                              text=True, check=True).stdout.strip()

    def _current_bead(self, thread):
        """(n, the series' beads) for a beaded thread building bead n, else None."""
        if not self.beaded(thread) or thread["bead_seq"] < 1:
            return None
        beads = self.store.plan(thread["id"], thread["followups"])
        if thread["bead_seq"] > len(beads):
            raise RuntimeError(f"bead {thread['bead_seq']} is not in the plan of {len(beads)}")
        return thread["bead_seq"], beads

    def _ensure_thread_repo(self, thread, base, branch):
        """Clone the thread repository from Gitea once per series; return its HEAD.

        The clone is made beside its final path and renamed into place only once
        complete, so a failed or interrupted clone never passes for the thread
        repository; the next call starts it afresh.
        """
        path = self.thread_repo(thread)
        if not (path / ".git").exists():
            tmp = Path(f"{path}.tmp")
            _remove_tree(tmp)
            recovery.prepare(tmp, self.git.clone_url(thread["repo"]), branch, token=self.token, source=base)
            _remove_tree(path)  # a leftover without .git
            os.rename(tmp, path)
        return self._head(path)

    def _start_planning(self, thread):
        quota_source = self.store.continuation_source(thread["id"], thread["followups"], 0)
        usage_resume = quota_source is not None and quota_source["status"] == "usage-wait"
        planner_contact = self._planner_contact(thread)
        if usage_resume:
            # A paused planner resumes on whichever frontier provider is free, as an Auto build does.
            planner, why = self.capacity.decide(planner_contact)
            if planner is None:
                blocked = self._blocked_until(planner_contact)
            elif planner == quota_source["provider"]:
                # Admission ignores Codex's five_hour window: wait for the reset that still blocks it.
                blocked = self._blocked_until(replace(planner_contact, provider=planner))
                blocked = blocked if blocked is not None and blocked > self.clock() else None
            else:
                blocked = None
            if planner is None or blocked is not None:
                self.store.set_state(thread["id"], "usage-wait",
                                     f"{quota_source['provider']} hit its usage limit; waiting for usage reset"
                                     + (f" ({why})" if isinstance(why, str) and why else ""),
                                     resume_at=self._recheck_at(blocked))
                return
        else:
            provider, _ = ("local", "") if quota_source else self.capacity.decide(planner_contact)
            planner = provider or "local"
        resolved = self.cfg.planner_engine(planner, thread["contact"])
        planner_agent = self._planner_agent(planner, thread["contact"], resolved)
        if resolved is None or (callable(getattr(self.cfg, "settings", None)) and not planner_agent):
            self.store.set_state(thread["id"], "stalled", f"planner could not start: no active agent resolves "
                                                          f"for {planner}; restore one, then retry")
            return
        wait = self.worker_wait(planner_agent) or self.local_slot_wait(planner, resolved)
        if wait:
            self._wait(thread, wait)
            return
        target = self._target(thread)
        if target is None:
            return
        settings, base, branch = target
        sha = self._ensure_thread_repo(thread, base, branch)
        workdir = self.workspace_root / f"{thread['id']}-{thread['followups'] + 1}-plan"
        if quota_source is not None:
            workdir = self.workspace_root / (f"{thread['id']}-{thread['followups'] + 1}-plan-"
                                             f"{'resume' if usage_resume else 'local'}-"
                                             f"{self.store.attempt_count(thread['id'], 0) + 1}")
        attempt_id = self.store.new_attempt(thread["id"], branch, str(workdir), planner, bead_seq=0,
                                            model=launch.launched_model(planner, resolved),
                                            agent=planner_agent,
                                            continuation_of=quota_source["id"] if quota_source else 0)
        self.store.set_state(thread["id"], "planning")
        name = isolation.new_direct_name()
        self.store.update_attempt(attempt_id, container=name)  # before Docker can run it, as in _launch
        try:
            if usage_resume and not Path(quota_source["workspace"]).is_dir():
                # Only a partial plan file is lost; the planner starts the plan again.
                recovery.prepare(workdir, str(self.thread_repo(thread)), branch, token=self.token, source=sha)
            elif quota_source is not None:
                if not Path(quota_source["workspace"]).is_dir():
                    raise RuntimeError("quota handoff workspace is missing")
                recovery.import_candidate(quota_source["workspace"], workdir,
                                          str(self.thread_repo(thread)), branch, token=self.token,
                                          starting_sha=quota_source["starting_sha"])
                sha = quota_source["starting_sha"]
            else:
                recovery.prepare(workdir, str(self.thread_repo(thread)), branch, token=self.token, source=sha)
            self.store.update_attempt(attempt_id, starting_sha=sha)
            # Messages stay pending: the beads get them, the planner only reads them.
            contact = self.cfg.contact(thread["contact"])
            prompt = planning_prompt(
                repo=thread["repo"], instruction=thread["instruction"],
                follow_ups=self._planning_messages(thread),
                existing_work=self._existing_work(thread),
                local=contact is not None and contact.tier in usage.LOCAL_TIERS)
            if usage_resume:
                prompt += USAGE_CONTINUE
            elif quota_source is not None:
                prompt += ("\n\nContinue the unfinished plan from the files in this workspace after "
                           "frontier usage was exhausted. Preserve completed planning work.")
            # Read-only, enforced by the agent's permissions: a planner that
            # implements the task instead of planning it does the work twice.
            worker = self.spawn(attempt_id, workdir, name, prompt, planner, resolved,
                                settings, use_opencode=False,
                                read_only=True, writable=(plan.PLAN_FILE,), agent_id=planner_agent)
        except Exception as exc:  # noqa: BLE001 - a planner that cannot start means one bead
            reason = self.abort_spawn(attempt_id, name, exc)
            if quota_source is not None and not usage_resume:
                self.store.set_state(thread["id"], "queued", f"local planner handoff could not start: {reason}")
                return
            self._store_plan(thread, self._fallback_plan(thread), "fallback", f"planner could not start: {reason}")
            return
        self.record_worker(attempt_id, worker, starting_sha=sha)
        if usage_resume:
            self.store.update_attempt(quota_source["id"], status="continued",
                                      detail=f"planner resumed on {planner} after its usage reset")
        elif quota_source is not None:
            self.store.update_attempt(quota_source["id"], status="continued",
                                      detail=f"planner continued on local model {resolved.model if resolved else 'local'}")
            model = resolved.model if resolved else "local"
            self.store.add_events(thread["id"], [{"id": f"quota-switch-{attempt_id}", "timestamp": now(),
                                                   "type": "fleet.say",
                                                   "text": f"Frontier usage exhausted; continuing the plan on local model {model}."}],
                                  series=thread["followups"])

    def _planning_messages(self, thread):
        """The owner's messages a planner reads: delivered ones, then pending ones."""
        return ([m["text"] for m in self._delivered(thread)] +
                [m["text"] for m in self.store.pending_messages(thread["id"])])

    def _fallback_plan(self, thread):
        """One bead when the planner gives none; a follow-up series' bead is its messages."""
        if thread["followups"] > 0:
            follow_ups = self._planning_messages(thread)
            if follow_ups:
                return plan.fallback_plan(thread["instruction"], follow_ups)
        return plan.fallback_plan(thread["instruction"])

    def _on_planning(self, thread):
        if thread.get("project_id"):
            return self._on_project_plan(thread)
        attempt = self.store.current_attempt(thread["id"])
        if not attempt or attempt["finished_at"] or not (attempt["container"] and attempt["endpoint"]
                                                        and attempt["conversation"]):
            # A restart before the planner launched, or after its result was read
            # but before the plan was stored: plan again (bead_seq stays 0).
            # Keep any container name: the reaper stops a half-started worker.
            if attempt and not attempt["finished_at"]:
                if attempt["container"]:
                    self._stop_attempt(attempt)
                self.store.update_attempt(attempt["id"], status=self._restart_status(attempt), finished_at=now())
            self.store.set_state(thread["id"], "queued", "restarted while planning")
            return
        status = self._worker_outcome(self.worker(attempt))
        if not status:
            return  # still planning; owner messages stay pending for the beads
        self._cache_final_events(thread, attempt)
        switched = status != "FINISHED" and self.quota_fallback(thread, attempt)
        launch.stop_and_revoke(attempt["container"])
        isolation.reclaim_candidate(attempt["workspace"])
        contact = self.cfg.contact(thread["contact"])
        if (status != "FINISHED" and not switched and attempt["provider"] in usage.PROVIDERS
                and contact is not None and contact.tier not in usage.LOCAL_TIERS
                and self.usage_limit_hit(attempt)):
            # The planner's Auto contact decides when it resumes. Its checkout holds at most a
            # partial plan file and stays on disk for the resume, so no WIP ref is pushed.
            return self._pause_for_usage(thread, attempt, contact=self._planner_contact(thread), save=False)
        self.store.update_attempt(attempt["id"], status="quota-switch" if switched else status,
                                  detail="frontier usage exhausted; continuing planner locally" if switched
                                  else attempt["detail"], finished_at=now())
        if switched:
            self.store.set_state(thread["id"], "queued", "frontier usage exhausted; continuing planner locally")
            return
        if status == "FINISHED":
            beads, note = plan.read_plan(attempt["workspace"])
            note = note or (f"the planner wrote no {plan.PLAN_FILE}" if beads is None else "")
        else:
            beads, note = None, f"planner ended {status}"
        if beads is None:
            self._store_plan(thread, self._fallback_plan(thread), "fallback",
                             f"planned as one bead: {note}")
            return
        self._store_plan(thread, beads, attempt["provider"], note)

    # Project planning chats (vap-a2dx.6 E1): queued -> planning -> planned, and back to
    # queued when the owner replies. A turn runs the project's agent read-only on a fresh
    # controller clone: no branch is pushed, no pull request opened, no bead written, and the
    # worker holds no Gitea or beads credential (only its model grant). The breakdown it writes
    # is read once, validated as data, and kept on the project.
    def _start_project_plan(self, thread, provider):
        project_row = self.store.project(thread["project_id"])
        if project_row is None or project_row["state"] != "planning":
            self.store.set_state(thread["id"], "stopped", "the project is no longer planning")
            return
        target = self._target(thread)
        if target is None:
            return
        settings, base, _ = target
        agent = thread["contact"]
        live_agent, live_settings = self._live_agent(agent)
        resolved, refused = None, ""
        if live_settings and live_agent is None:
            refused = f"no active agent {agent} is available to plan this project"
        else:
            try:
                resolved = self.cfg.engine_for(agent, provider)
            except ValueError as exc:
                refused = f"agent {agent} cannot run {provider}: {exc}"
            if resolved is None and not refused:
                refused = f"no active agent {agent} resolves for {provider}"
        if refused:
            self.store.set_state(thread["id"], "stalled", f"{refused}; restore the agent, then retry")
            return
        wait = self.local_slot_wait(provider, resolved)
        if wait:
            self._wait(thread, wait)
            return
        paused = self.store.continuation_source(thread["id"], thread["followups"], 0)
        turn = thread["followups"] + 1
        workdir = self.workspace_root / (f"{thread['id']}-{turn}-projectplan-"
                                         f"{self.store.attempt_count(thread['id'], 0) + 1}")
        attempt_id = self.store.new_attempt(thread["id"], PROJECT_PLAN_BRANCH, str(workdir), provider, bead_seq=0,
                                            model=launch.launched_model(provider, resolved), agent=agent,
                                            continuation_of=paused["id"] if paused else 0)
        self.store.set_state(thread["id"], "planning")
        name = isolation.new_direct_name()
        self.store.update_attempt(attempt_id, container=name)  # before Docker can run it, as in _launch
        try:
            _, sha = recovery.prepare(workdir, self.git.clone_url(thread["repo"]), PROJECT_PLAN_BRANCH,
                                      token=self.token, source=base)
            self.store.update_attempt(attempt_id, starting_sha=sha)
            # Only what the planner writes this turn counts: never files committed under those names.
            for name in (plan.BREAKDOWN_FILE, plan.SPEC_FILE, PROJECT_CONTEXT_DIR):
                _remove_tree(workdir / name)
            pending = self.store.pending_messages(thread["id"])
            files = self._write_plan_context(workdir, project_row,
                                             self._plan_conversation(thread, project_row, pending))
            prompt = project_planning_prompt(repo=thread["repo"], kind=project_row["source"],
                                             brief=project_row["brief"], latest=[m["text"] for m in pending],
                                             files=files)
            worker = self.spawn(attempt_id, workdir, name, prompt, provider, resolved,
                                settings, use_opencode=False, read_only=True,
                                writable=(plan.BREAKDOWN_FILE, plan.SPEC_FILE), agent_id=agent)
        except Exception as exc:  # noqa: BLE001 - the owner sees why and retries
            reason = self.abort_spawn(attempt_id, name, exc)
            self._drop_plan_checkout(thread, self.store.attempt(attempt_id))
            self.store.set_state(thread["id"], "stalled", f"planning could not start: {reason}")
            return
        for message in pending:
            self.store.mark_delivered(message["id"], attempt_id, via="prompt")
        self.record_worker(attempt_id, worker, starting_sha=sha)
        if paused is not None:
            self.store.update_attempt(paused["id"], status="continued",
                                      detail=f"planning turn started again on {provider}")

    @staticmethod
    def _write_plan_context(workdir, project_row, conversation):
        """Write a turn's context into the checkout, beside the repository: the brief, the spec
        and breakdown so far, and the conversation. They grow with the chat, so they never go
        in the prompt. Returns the file names written, in the order the prompt lists them."""
        context = Path(workdir) / PROJECT_CONTEXT_DIR
        context.mkdir()
        files = {"brief.md": project_row["brief"] + "\n"}
        if project_row["source"] == "concept" and project_row["spec"]:
            files["spec.md"] = project_row["spec"] + "\n"
        if project_row["breakdown"]:
            files["breakdown.json"] = json.dumps({"epics": project_row["breakdown"]["epics"]}, indent=1) + "\n"
        if conversation:
            files["conversation.md"] = "".join(f"## {who}\n\n{said}\n\n" for who, said in conversation)
        for name, text in files.items():
            (context / name).write_text(text, encoding="utf-8")
        return list(files)

    def _plan_conversation(self, thread, project_row, pending):
        """The planning chat so far, oldest first: each turn's owner messages, then the planner's reply."""
        replies = {reply["turn"]: reply for reply in project_row["plan_replies"]}
        by_turn = {}
        for message in self._delivered(thread):
            attempt = self.store.attempt(message["attempt_id"])
            by_turn.setdefault(attempt["series"] + 1 if attempt else 0, []).append(message["text"])
        talk = []
        for turn in range(1, thread["followups"] + 2):
            talk += [("owner", text) for text in by_turn.get(turn, [])]
            reply = replies.get(turn)
            if reply:
                said = " ".join(filter(None, [reply["summary"], *reply["questions"],
                                              f"({reply['note']})" if reply["note"] else ""]))
                if said:
                    talk.append(("planner", said))
        return talk + [("owner", message["text"]) for message in pending]

    def _on_project_plan(self, thread):
        attempt = self.store.current_attempt(thread["id"])
        if not attempt or attempt["finished_at"] or not (attempt["container"] and attempt["endpoint"]
                                                        and attempt["conversation"]):
            # A restart before the turn launched, or after its result was read.
            if attempt and not attempt["finished_at"]:
                if attempt["container"]:
                    self._stop_attempt(attempt)
                self.store.update_attempt(attempt["id"], status="interrupted", finished_at=now())
            if attempt:
                self._drop_plan_checkout(thread, attempt)
            project_row = self.store.project(thread["project_id"])
            turn = thread["followups"] + 1
            reply = next((r for r in (project_row or {}).get("plan_replies", []) if r["turn"] == turn), None)
            if reply is not None:  # its outcome was recorded: the turn is done
                self.store.set_state(thread["id"], "planned", self._planned_reason(reply))
                return
            self.store.set_state(thread["id"], "queued", "restarted while planning")
            return
        status = self._worker_outcome(self.worker(attempt))
        if not status:
            return  # the owner's new messages wait for the next turn
        self._cache_final_events(thread, attempt)
        launch.stop_and_revoke(attempt["container"])
        isolation.reclaim_candidate(attempt["workspace"])
        contact = self._job_contact(thread)
        if (status != "FINISHED" and attempt["provider"] in usage.PROVIDERS and contact is not None
                and contact.tier not in usage.LOCAL_TIERS and self.usage_limit_hit(attempt)):
            # The same pause as any direct job, on the chat's own usage override; the next
            # turn plans again from a fresh clone, so nothing is saved.
            self._drop_plan_checkout(thread, attempt)
            return self._pause_for_usage(thread, attempt, save=False)
        self.store.update_attempt(attempt["id"], status=status, finished_at=now())
        project_row = self.store.project(thread["project_id"])
        concept = project_row is not None and project_row["source"] == "concept"
        breakdown, note = (plan.read_breakdown(attempt["workspace"]) if status == "FINISHED"
                           else (None, f"the planner ended {status}"))
        spec, spec_note = plan.read_spec(attempt["workspace"])  # read even for a spec: it is removed
        notes = [n for n in (note, spec_note if concept else "") if n]
        recorded = self.store.record_project_plan(thread["project_id"], breakdown=breakdown,
                                                  spec=spec if concept else None, note="; ".join(notes),
                                                  turn=thread["followups"] + 1)
        self._drop_plan_checkout(thread, attempt)
        if not recorded:
            self.store.set_state(thread["id"], "stopped", "the project is no longer planning")
            return
        reason = self._planned_reason({"note": "; ".join(notes), "questions": (breakdown or {}).get("questions", []),
                                       "new_breakdown": breakdown is not None})
        self.store.set_state(thread["id"], "planned", reason)

    @staticmethod
    def _planned_reason(reply):
        """What a planned chat waits for, from its turn's recorded reply."""
        if reply["questions"]:
            return "the planner has questions for you"
        if reply.get("new_breakdown", not reply["note"]):
            return "breakdown ready; reply to revise it"
        return f"no new breakdown ({reply['note']}); reply to plan again"

    def _drop_plan_checkout(self, thread, attempt):
        """A planning turn's checkout is never reused: the next turn clones afresh. A failed
        removal is logged; prune_workspaces removes it once the chat has been idle a while
        (PROJECT_PRUNABLE), and delete removes it at once."""
        try:
            isolation.reclaim_candidate(attempt["workspace"])
            _remove_tree(attempt["workspace"])
        except (OSError, subprocess.CalledProcessError) as exc:
            print(f"vapula: {thread['id']} could not remove {attempt['workspace']}: {self._clean(exc)}",
                  file=sys.stderr)

    def _store_plan(self, thread, beads, planner, note):
        """Store the plan, then mirror it into bd; a mirror failure never loses the plan."""
        series = thread["followups"]
        self.store.set_plan(thread["id"], series, beads, planner)
        notes = [note] if note else []
        if self.mirror is not None:
            try:
                self.mirror.ensure()
                lines = [line for line in (thread["instruction"] or "").splitlines() if line.strip()]
                parent = self.mirror.create_parent(lines[0].strip() if lines else thread["id"], thread["id"])
                previous = None
                for seq, bead in enumerate(beads, 1):
                    bd_id = self.mirror.create_child(bead["title"], bead["description"], parent, None)
                    # Record the bead before linking it, so a failed dep add never orphans it.
                    self.store.update_bead(thread["id"], series, seq, bd_id=bd_id)
                    if previous:
                        try:
                            self.mirror.depend(bd_id, [previous])
                        except Exception as exc:  # noqa: BLE001 - a missing link must not stop the rest of the plan
                            notes.append(f"beads mirror link {seq} failed, retried later: {self._clean(exc, 200)}")
                    previous = bd_id
            except Exception as exc:  # noqa: BLE001 - the store is the source of truth; bd is a mirror
                notes.append(f"beads mirror failed: {self._clean(exc, 200)}")
        self.store.set_state(thread["id"], "queued", "; ".join(notes), bead_seq=1, retries_used=0,
                             usage_pauses=0)

    # starting -> running | queued (only after a crash inside _launch)
    def _on_starting(self, thread):
        self._resume_starting(thread, self.store.current_attempt(thread["id"]))

    def _resume_starting(self, thread, attempt):
        if attempt and attempt["runtime"] == "opencode":
            if (attempt["container"] and attempt["endpoint"] and attempt["conversation"]
                    and self.opencode_runtime is not None):
                # recover() attached the observer before touching state. The
                # prompt may already have been accepted when the old process died.
                self.store.set_state(thread["id"], "running")
                return
            if attempt["container"]:
                self._stop_attempt(attempt)
            self.store.update_attempt(attempt["id"], status=self._restart_status(attempt), finished_at=now())
            self.store.set_state(thread["id"], "queued", "restarted before OpenCode prompt settled")
            return
        if attempt and attempt["container"] and attempt["endpoint"] and attempt["conversation"]:
            self.store.set_state(thread["id"], "running")
            return
        # Keep any container name: the reaper stops a half-started worker.
        if attempt:
            if attempt["container"]:
                self._stop_attempt(attempt)
            self.store.update_attempt(attempt["id"], status=self._restart_status(attempt), finished_at=now())
        self.store.set_state(thread["id"], "queued", "restarted before launch")

    def _restart_status(self, attempt):
        """A durable imported checkout can continue; an incomplete import falls back to its parent."""
        imported = bool(attempt["starting_sha"]) and Path(attempt["workspace"]).is_dir()
        if attempt["continuation_of"] and attempt["provider"] == "local":
            return "quota-resume" if imported else "launch-failed"
        if attempt["continuation_of"] and attempt["provider"] in usage.PROVIDERS:
            source = self.store.attempt(attempt["continuation_of"])
            if source is not None and source["status"] == "usage-wait":
                # The parent still holds its own checkout and WIP ref, so a failed import resumes from it.
                return "usage-wait" if imported else "launch-failed"
        return "interrupted"

    def _worker_outcome(self, worker):
        """The worker's terminal status, or None while it still runs.

        OpenCode and Claude Code workers report through fleet's own readers;
        a LEGACY (agent-server) worker reads as ERROR, so its attempt fails
        and the thread retries on a current runtime.
        """
        return isolation.terminal_status(worker)

    def worker_status(self, attempt):
        """The attempt's terminal status, or None while its worker runs."""
        if attempt["finished_at"] is None and attempt["status"] in {"FINISHED", "ERROR", "TIMED_OUT"}:
            return attempt["status"]  # Cleanup failed after the terminal result was observed.
        if attempt["runtime"] == "opencode":
            if self.opencode_runtime is None:
                return "ERROR"
            return self.opencode_runtime.status(attempt)
        return self._worker_outcome(self.worker(attempt))

    def _direct_opencode_timed_out(self, attempt) -> bool:
        """Whether a direct in-process OpenCode attempt has exceeded its wall-clock cap."""
        if attempt.get("runtime") != "opencode" or DIRECT_OPENCODE_MAX_SECONDS <= 0:
            return False
        created = attempt.get("created_at")
        if not created:
            return False
        try:
            started = datetime.fromisoformat(created).timestamp()
        except ValueError:
            return False
        return self.clock() - started >= DIRECT_OPENCODE_MAX_SECONDS

    def continuation_interrupted(self, attempt):
        return (bool(attempt["continuation_of"]) and attempt["provider"] == "local"
                and attempt["runtime"] == "opencode" and self.opencode_runtime is not None
                and self.opencode_runtime.interrupted_by_restart(attempt))

    def spawn(self, attempt_id, workdir, name, prompt, provider, resolved, settings, *, use_opencode,
              resumable=False, read_only=False, writable=(), team_token=None, agent_id=None):
        """Start one worker in a prepared checkout. An OpenCode worker is recorded here;
        a fleet worker is returned for record_worker once the caller is ready.

        *team_token* is a team worker's bearer token for /team-mcp, handed to its
        configuration; it is never stored and is redacted from the recorded prompt.
        Other workers get none."""
        # Taken before the launch, so the prompt sorts ahead of the worker's first event.
        prompt_at = now()
        if resolved is None:
            raise launch.MissingAgentEngine(f"no agent engine for {provider}; no worker runs on a model "
                                            "without an agent")
        compute_token = None
        compute_env = None
        if self.cfg.compute.enabled and not read_only:
            compute_token = self.worker_compute_tokens.issue(name)
            compute_env = {"VAPULA_URL": compute.worker_compute_url(), "VAPULA_TOKEN": compute_token}
        if use_opencode:
            models = {"model": resolved.model, "base_url": resolved.endpoint}
            if agent_id:
                models["agent_id"] = agent_id
            if team_token:  # passed only when set, so other launches call the runtime as before
                models["team_token"] = team_token
            if compute_env:
                models["compute_env"] = compute_env
            try:
                worker = self.opencode_runtime.launch(str(workdir), name, **models)
                self.store.update_attempt(attempt_id, endpoint=worker.endpoint,
                                          key=worker.key, conversation=worker.conversation, stage="launched")
                self.opencode_runtime.start_turn(self.store.attempt(attempt_id), prompt)
            except BaseException:
                self.worker_compute_tokens.revoke(name)
                raise
            self._record_prompt(attempt_id, prompt, prompt_at, worker.key, team_token, compute_token)
            return worker
        options = {"read_only": True, "writable": tuple(writable)} if read_only else {}
        if resumable:
            # Only a resumable Claude Code or agy worker keeps a session directory for its next turn.
            claude_state = None
            if provider == "claude":
                from fleet import claude_worker
                claude_state = claude_worker.ensure_state_dir(claude_worker.state_dir(workdir))
            elif provider == "antigravity" and not read_only:
                from fleet import antigravity_worker, claude_worker
                claude_state = claude_worker.ensure_state_dir(antigravity_worker.state_dir(workdir))
            options["claude_state"] = claude_state
        options["engine"] = resolved
        if agent_id:
            options["agent_id"] = agent_id
        if team_token:
            options["team_token"] = team_token
        if compute_env:
            options["compute_env"] = compute_env
        try:
            worker, token = launch.start(str(workdir), prompt, provider, settings=settings, name=name,
                                         on_worker=lambda n: self.store.update_attempt(attempt_id, container=n),
                                         **options)
        except BaseException:
            self.worker_compute_tokens.revoke(name)
            raise
        # The grant is kept only to resume a session; a one-turn worker's is revoked on its stop.
        if resumable and worker.runtime == isolation.CLAUDE_CODE and token:
            self._grants[worker.container] = token
        self._record_prompt(attempt_id, prompt, prompt_at, worker.key, token, team_token, compute_token)
        return worker

    def _record_prompt(self, attempt_id, prompt, at, *secrets):
        """Show the prompt a started worker was given as its attempt's first message; never fails a launch."""
        try:
            attempt = self.store.attempt(attempt_id)
            self.store.add_events(attempt["thread_id"], [worker_events.prompt_event(
                f"prompt-{attempt_id}", prompt, at, (self.token, *secrets))],
                bead_seq=attempt["bead_seq"], series=attempt["series"],
                piece_id=attempt["piece_id"], role=attempt["role"])
        except Exception as exc:  # noqa: BLE001 - the prompt is decoration; the worker already runs
            print(f"vapula: could not record the prompt of attempt {attempt_id} ({type(exc).__name__})",
                  file=sys.stderr)

    def record_worker(self, attempt_id, worker, **fields):
        self.store.update_attempt(attempt_id, container=worker.container, endpoint=worker.endpoint,
                                  key=worker.key, conversation=worker.conversation, stage="launched",
                                  runtime=ATTEMPT_RUNTIMES.get(worker.runtime, "openhands"), **fields)

    def abort_spawn(self, attempt_id, name, exc, *, use_opencode=False):
        """Stop a worker whose launch raised and finish its attempt; returns why, for the thread."""
        cleanup = ""
        self.store.set_team_token(attempt_id, "")  # before the stop, which may fail
        self.worker_compute_tokens.revoke(name)
        try:
            if use_opencode:
                self._stop_attempt(self.store.attempt(attempt_id))
            else:
                self._record_spend(self.store.attempt(attempt_id), launch.stop_and_revoke(name))
        except Exception as stop_exc:  # noqa: BLE001 - the container may still be running
            cleanup = f"; cleanup failed: {self._clean(stop_exc, 200)}"
        # Finished, with the name kept: the next tick waits for it and the reaper stops it.
        self.store.update_attempt(attempt_id, status="launch-failed", container=name,
                                  detail=self._clean(exc) + cleanup, finished_at=now())
        if isinstance(exc, launch.ProviderBusy) and not cleanup:
            # Another launcher took the last Antigravity slot first: a wait, never a failure.
            return capacity.LOCAL_SLOT_WAIT
        return f"{self._clean(exc, 300)}{cleanup}"

    def _last_error_detail(self, attempt):
        """Last top-level error message recorded for *attempt*, or '' when none exists (vap-7isd)."""
        last = ""
        after = attempt["event_seq"]
        while True:
            batch = self.store.events(attempt["thread_id"], after=after)
            for row in batch:
                after = row["seq"]
                event = row["event"]
                if (row["role"] == attempt["role"] and row["piece_id"] == attempt["piece_id"]
                        and (attempt["bead_seq"] < 1 or (row["bead_seq"], row["series"])
                             == (attempt["bead_seq"], attempt["series"]))
                        and event.get("type") == "error" and not event.get("childSessionId")):
                    text = event.get("error") or event.get("detail")
                    if isinstance(text, str) and text.strip():
                        last = text.strip()
            if len(batch) < 500:
                return self._clean(last, 500) if last else ""

    def finish_worker(self, thread, attempt, status, *, fallback_agent=None):
        """Stop a worker and durably record an eligible quota handoff; StopFailed propagates."""
        if attempt["runtime"] != "opencode":
            self._cache_final_events(thread, attempt)
        fallback_detail = "frontier usage exhausted; continuing on local fallback"
        switched = (attempt["detail"] == fallback_detail or
                    status != "FINISHED" and fallback_agent is not None and self.quota_fallback(
                        thread, attempt, fallback_agent))
        error_detail = attempt["detail"]
        if status != "FINISHED" and not switched and not error_detail:
            error_detail = self._last_error_detail(attempt)
        if (status != "FINISHED" and not switched and not error_detail
                and attempt.get("container")
                and attempt.get("runtime") not in ("openhands", isolation.LEGACY)):
            error_detail = self._clean(isolation.container_error_detail(attempt["container"]), 500)
        # A failed Docker stop leaves this attempt live for retry. Persist the
        # observed result first so a later poll cannot replace an approval.
        self.store.update_attempt(attempt["id"], status=status,
                                  detail=fallback_detail if switched else error_detail)
        self._stop_attempt(attempt)
        if not self.store.coordination_help_reservation(thread["id"]):
            isolation.reclaim_candidate(attempt["workspace"])
        try:
            captured = screenshots.read(attempt["workspace"], attempt["id"])
        except screenshots.ScreenshotError as exc:
            self.store.add_events(thread["id"], [{"id": f"screenshot-error-{attempt['id']}",
                                                  "type": "error", "timestamp": now(),
                                                  "error": f"Screenshot could not be displayed: {exc}"}],
                                  bead_seq=attempt["bead_seq"], series=attempt["series"])
        else:
            if captured:
                png, width, height = captured
                self.store.add_screenshot(attempt["id"], png, width, height)
        self.store.update_attempt(attempt["id"], status="quota-switch" if switched else status,
                                  detail=fallback_detail if switched else error_detail, finished_at=now())
        return switched

    def gate(self, attempt, trusted, clone, settings, consume=lambda workspace: None, *,
             verify_repos=(), verification_base=None):
        """Import a finished worker's checkout into *trusted* and run every publication check.

        The verify itself may run off the engine thread: until it finishes the
        Gate is pending, and a later call with the same attempt takes its result.
        """
        polled = self.verifications.poll(trusted, attempt.get("id"))
        if polled is Verifications.RUNNING:
            return Gate(None, None, VERIFYING, False, True)
        if polled is not None:
            (candidate, consumed), verification = polled
            return self._verified(candidate, consumed, verification, settings, attempt)
        start = attempt["starting_sha"]
        try:
            candidate = recovery.import_candidate(attempt["workspace"], trusted, clone, attempt["branch"],
                                                  token=self.token, starting_sha=start)
            if candidate and candidate.changed and candidate.detail.startswith(tidy.CHECK_PREFIX):
                # Whitespace the agent left behind is fixed here, not held against it.
                tidy.strip_whitespace(candidate.workspace, start)
                candidate = recovery.inspect_trusted(candidate.workspace)
            rejected = bool(candidate and candidate.changed and recovery.publication_rejected(candidate))
        except Exception as exc:  # noqa: BLE001 - an unimportable candidate is a failed attempt
            if self._network(exc):
                raise  # the clone from Gitea failed: step() keeps the thread waiting
            return Gate(None, None, f"the candidate could not be imported: {self._clean(exc, 300)}", False)
        self._take_needs_owner(attempt, candidate.workspace if candidate else trusted)
        if not candidate or not candidate.changed:
            return Gate(candidate, None, self._asked_reason(attempt, NO_CHANGE), True)
        if rejected:
            return Gate(candidate, None, self._asked_reason(
                attempt, tidy.summarize(self._clean(candidate.detail, 4000))), False)
        consumed = consume(candidate.workspace)
        if _no_change(candidate.workspace, start):
            return Gate(candidate, consumed, self._asked_reason(attempt, NO_CHANGE), True)
        if verify_repos:
            fixture_root = candidate.workspace / ".fleet-repos"
            if fixture_root.exists() or fixture_root.is_symlink():
                return Gate(candidate, consumed,
                            "verification fixture path .fleet-repos already exists in the repository", False)
            # These controller-cloned fixtures enter only the disposable
            # verifier. Git ignores them, so neither inspection nor the later
            # publication commit can include sibling repository files.
            with (candidate.workspace / ".git/info/exclude").open("a") as exclude:
                exclude.write("\n/.fleet-repos/\n")
            for destination, repo_url, source in verify_repos:
                if not re.fullmatch(r"\.fleet-repos/[A-Za-z0-9_.-]+__[A-Za-z0-9_.-]+", destination):
                    raise ValueError("invalid verification repository destination")
                recovery.prepare(candidate.workspace / destination, repo_url, source,
                                 token=self.token, source=source)
        polled = self._verify(trusted, attempt, (candidate, consumed), candidate, settings,
                              verification_base=verification_base)
        if polled is Verifications.RUNNING:
            return Gate(candidate, consumed, VERIFYING, False, True)
        return self._verified(candidate, consumed, polled[1], settings, attempt)

    def _verified(self, candidate, consumed, verification, settings, attempt=None):
        if not verification.passed:
            env_fault = getattr(verification, "environment_fault", "")
            if env_fault:
                reason = f"environment fault: {env_fault} (verify_command: {settings['verify_command']})"
                return Gate(candidate, consumed, self._asked_reason(attempt, reason), False, False, "", env_fault)
            return Gate(candidate, consumed, self._asked_reason(
                attempt, self._verification_reason(verification.detail, settings)), False)
        return Gate(candidate, consumed, "", False, False, verification.note)

    def _take_needs_owner(self, attempt, workspace):
        """Remove a needs-owner note from a run that has no bead to hand off (a direct task, a goal
        iteration, a team piece), so it is never committed. The question goes on the thread as a
        controller message and, through _asked_reason, onto the reason if the run is not published."""
        question = read_needs_owner(workspace, attempt["starting_sha"])
        if question is None:
            return
        drop_needs_owner(workspace)
        if not question:
            return
        self._asked[attempt.get("id")] = question
        if attempt.get("thread_id"):
            self.store.add_events(attempt["thread_id"], [{
                "id": f"needs-owner-{attempt.get('id')}", "timestamp": now(), "type": "fleet.say",
                "text": f"The agent stopped to ask the owner: {one_line(question, 1000)}\n"
                        "Only plan beads can wait for the owner, so this run is judged as usual. "
                        "Reply with the answer to continue."}],
                bead_seq=attempt.get("bead_seq") or 0, series=attempt.get("series") or 0,
                piece_id=attempt.get("piece_id") or "", role=attempt.get("role") or "")

    def _asked_reason(self, attempt, reason):
        """*reason*, with the needs-owner question the attempt's run asked, if any."""
        question = self._asked.get(attempt.get("id")) if attempt else None
        return f"{reason}; {OWNER_ASKED}{one_line(question)}" if question else reason

    def _reap_base_checkouts(self, max_age_seconds=BASE_VERIFY_MAX_AGE_SECONDS):
        """Remove base checkouts a controller restart left behind mid-verification."""
        cutoff = time.time() - max_age_seconds
        for leftover in self.workspace_root.glob(BASE_VERIFY_PREFIX + "*"):
            try:
                if leftover.is_dir() and not leftover.is_symlink() and leftover.stat().st_mtime < cutoff:
                    shutil.rmtree(leftover, ignore_errors=True)
            except OSError:
                pass

    def _verify_base(self, workspace, starting_sha, command, timeout):
        """Run the same verifier on a disposable standalone checkout of the starting commit."""
        try:
            self._reap_base_checkouts()
            with tempfile.TemporaryDirectory(prefix=BASE_VERIFY_PREFIX, dir=self.workspace_root) as directory:
                # The verifier copies the checkout into its container. A linked worktree's
                # .git file would point outside that mount and break git-based commands.
                base = Path(directory) / "repo"
                base.mkdir()
                shutil.copytree(workspace / ".git", base / ".git", symlinks=True)
                recovery._git(base, "reset", "--hard", starting_sha)
                cache = workspace / recovery.TOOL_CACHE
                base_cache = base / recovery.TOOL_CACHE
                if (cache.is_dir() and not cache.is_symlink()
                        and not base_cache.exists() and not base_cache.is_symlink()):
                    shutil.copytree(cache, base_cache, symlinks=True)
                return recovery.verify(recovery.Candidate(base, starting_sha, False, "base"), command,
                                       timeout_seconds=timeout, capture_exit_code=True)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"vapula: base verification unavailable ({self._clean(exc, 200)})", file=sys.stderr)
            return None

    @staticmethod
    def _default_tests_absent(workspace, starting_sha, command):
        if command != project.DEFAULT_VERIFY_COMMAND or (workspace / "tests").is_dir():
            return False
        # The default command must be the repository's choice, not project.config's fallback
        # for a .fleet.json it could not read: a broken file must not waive verification.
        shown = recovery._git(workspace, "show", f"{starting_sha}:.fleet.json", check=False)
        if shown.returncode == 0:
            try:
                declared = json.loads(shown.stdout)
            except ValueError:
                return False
            if not isinstance(declared, dict) or "verify_command" in declared:
                return False
        # Removing the base tree's tests must still fail verification.
        entry = recovery._git(workspace, "ls-tree", starting_sha, "--", "tests", check=False)
        return entry.returncode == 0 and not entry.stdout

    def _verify(self, trusted, attempt, payload, candidate, settings, *, verification_base=None):
        """Start the project's verification of *candidate*; poll() it at once (inline runs are done)."""
        command, timeout = settings["verify_command"], settings.get("verify_timeout_seconds")
        e2e_kwargs = ({"e2e_command": settings["e2e_command"],
                       "e2e_timeout_seconds": settings.get("e2e_timeout_seconds")}
                      if settings.get("e2e_command") else {})

        def accept_with_note(note):
            if e2e_kwargs:
                result = recovery.verify(candidate, command, timeout_seconds=timeout,
                                         skip_tests=True, **e2e_kwargs)
                if not result.passed:
                    return result
            return recovery.Verification(True, "", note=note)

        def run():
            if not verification_base:
                return recovery.verify(candidate, command, timeout_seconds=timeout, **e2e_kwargs)
            workspace = Path(candidate.workspace)
            if self._default_tests_absent(workspace, verification_base, command):
                return accept_with_note("nothing to verify: repository has no `tests/` directory "
                                        f"for default command `{command}`")
            result = recovery.verify(candidate, command, timeout_seconds=timeout,
                                     capture_exit_code=True, **e2e_kwargs)
            if result.passed or result.timed_out or result.exit_code in (None, 0):
                return result
            if command == project.DEFAULT_VERIFY_COMMAND and any(sign in result.detail for sign in NO_TESTS_SIGNS):
                return result
            base = self._verify_base(workspace, verification_base, command, timeout)
            if not _same_verification_failure(result, base):
                return result
            detail = self._clean(base.detail, len(base.detail) + 200)
            lines = [line.strip() for line in detail.splitlines() if line.strip()]
            snippet = " | ".join(lines[:3])
            snippet = neutralize(re.sub(r"([\\`*_\[\]<>])", r"\\\1", snippet[:300]))
            return accept_with_note(f"verification fails on base too: {snippet or f'exit {base.exit_code}'}")

        self.verifications.start(trusted, attempt.get("id"), payload, run)
        return self.verifications.poll(trusted, attempt.get("id"))

    def _deliver_pending(self, thread, attempt):
        """Send the owner's queued messages to the live worker, oldest first."""
        if attempt["runtime"] == "claude-code":
            # Headless Claude Code takes no input mid-turn: say so, and resume later.
            if self.store.pending_messages(thread["id"]):
                self._wait(thread, CLAUDE_QUEUED)
            return True
        if attempt["runtime"] == "antigravity":
            # Headless agy takes no input mid-turn either: resume its conversation later.
            if self.store.pending_messages(thread["id"]):
                self._wait(thread, ANTIGRAVITY_QUEUED)
            return True
        for message in self.store.pending_messages(thread["id"]):
            try:
                if attempt["runtime"] == "opencode":
                    if not self.opencode_runtime.steer(attempt, message["id"], message["text"]):
                        return True  # The finished turn leaves this for a follow-up.
                else:
                    # The attempt's own model: a settings change never reaches a running job.
                    extra = {"model": attempt["model"]} if attempt["model"] else {}
                    worker_events.send_message(self.worker(attempt), message["text"],
                                               provider=attempt["provider"], **extra)
            except Exception as exc:  # noqa: BLE001 - stays pending: next tick or a follow-up
                print(f"vapula: {thread['id']} could not deliver a message: {self._clean(exc)}",
                      file=sys.stderr)
                return False
            if attempt["runtime"] != "opencode":
                self.store.mark_delivered(message["id"], attempt["id"])
        return True

    def _cache_final_events(self, thread, attempt):
        """The poller may not have read the last events; read them before the stop."""
        # A team worker's events are tagged with its piece and role; a direct thread's are not.
        tags = {"piece_id": attempt["piece_id"], "role": attempt["role"]} if attempt.get("role") else {}
        try:
            self.store.add_events(thread["id"], worker_events.fetch_events(
                self.worker(attempt), self.store.last_event_timestamp(thread["id"], **tags)),
                bead_seq=attempt["bead_seq"], series=attempt["series"], **tags)
        except Exception as exc:  # noqa: BLE001 - never blocks the stop
            print(f"vapula: {thread['id']} final events unavailable: {self._clean(exc)}",
                  file=sys.stderr)

    # running -> publishing
    def _on_running(self, thread):
        attempt = self.store.current_attempt(thread["id"])
        if attempt is None:
            # No worker was ever recorded, so there is nothing to watch or stop:
            # launch again, as a restart before launch does.
            self.store.set_state(thread["id"], "queued", "running with no worker attempt; relaunching")
            return
        goal = self.goal(thread)
        if goal is not None and not attempt["finished_at"] and self._goal_out_of_time(thread, goal):
            return self._goal_stop_running(thread, attempt, goal)
        if attempt["status"] == "quota-switch" and attempt["finished_at"]:
            self.store.set_state(thread["id"], "queued",
                                 "frontier usage exhausted; continuing on local fallback")
            return
        if attempt["status"] == "usage-wait" and attempt["finished_at"]:
            # Paused before a restart could move the thread: finish the move.
            contact = self._job_contact(thread)
            self.store.set_state(thread["id"], "usage-wait",
                                 f"{attempt['provider']} hit its usage limit; waiting for usage reset",
                                 resume_at=self._resume_at(contact))
            return
        if attempt["finished_at"] and attempt["status"] == "FINISHED":
            self.store.set_state(thread["id"], "publishing", usage_pauses=0)
            return
        if self.continuation_interrupted(attempt):
            self.finish_worker(thread, attempt, "quota-resume")
            self.store.set_state(thread["id"], "queued",
                                 "local continuation interrupted by restart; resuming saved workspace")
            return
        status = self.worker_status(attempt)
        if not status and self._direct_opencode_timed_out(attempt):
            if not attempt.get("detail"):
                self.store.update_attempt(
                    attempt["id"],
                    detail=f"direct worker exceeded wall-clock limit ({DIRECT_OPENCODE_MAX_SECONDS}s)",
                )
                attempt = self.store.attempt(attempt["id"])
            status = "TIMED_OUT"
        if not status:
            # Still working: steer it now. A terminal worker never gets a message
            # (it would be lost); it stays pending and becomes a follow-up.
            self._deliver_pending(thread, attempt)
            return
        if status != "TIMED_OUT" and attempt["runtime"] == "opencode" and not self._deliver_pending(thread, attempt):
            return  # An accepted turn still needs its durable delivery mark.
        if (status == "FINISHED" and attempt["runtime"] == "claude-code" and attempt["status"] != "FINISHED"
                and self._resume_claude(thread, attempt)):
            return
        if (status == "FINISHED" and attempt["runtime"] == "antigravity" and attempt["status"] != "FINISHED"
                and self._resume_antigravity(thread, attempt)):
            return
        # StopFailed propagates to step(): an unquiesced checkout is never imported.
        switched = self.finish_worker(
            thread, attempt, status,
            fallback_agent=None if self.store.coordination_help_reservation(thread["id"]) else thread["contact"])
        if status != "FINISHED":
            if self.store.coordination_help_reservation(thread["id"]):
                self.store.set_state(thread["id"], "failed", f"managed helper ended {status}")
                return
            if switched:
                self.store.set_state(thread["id"], "queued",
                                     "frontier usage exhausted; continuing on local fallback")
                return
            if self.sign_in_expired(attempt):
                self.store.update_attempt(attempt["id"], detail=ANTIGRAVITY_SIGN_IN)
                self.store.set_state(thread["id"], "stalled", ANTIGRAVITY_SIGN_IN, resume_at="")
                return
            if self._retry_capacity(thread, self.store.attempt(attempt["id"])):
                return
            finished = self.store.attempt(attempt["id"])
            if finished["provider"] in usage.PROVIDERS and self.usage_limit_hit(finished):
                return self._pause_for_usage(thread, finished)
            reason = (f"the agent ended {status}: {self._clean(finished['detail'], 200)}"
                      if finished["detail"] else f"the agent ended {status}")
            return self._fail_attempt(thread, finished, reason)
        self.store.set_state(thread["id"], "publishing", usage_pauses=0)

    def _resume_claude(self, thread, attempt):
        """Run the owner's queued messages as the next turn of a finished Claude Code session.

        A fresh container under the same name, grant and checkout resumes the
        session from its controller-owned state directory. Without the grant
        (a Vapula restart) or on any failure, the finished turn is published
        and the messages stay pending, becoming a follow-up task as before.
        """
        from fleet import claude_worker
        if self.store.coordination_help_reservation(thread["id"]):
            return False  # a helper is one read-only turn; no unrestricted resume
        pending = self.store.pending_messages(thread["id"])
        token = self._grants.get(attempt["container"])
        state = claude_worker.state_dir(attempt["workspace"])
        if not pending or not token or state.is_symlink() or not state.is_dir():
            return False
        self._cache_final_events(thread, attempt)
        text = CLAUDE_FOLLOW_UP + "\n".join(f"- {m['text']}" for m in pending)
        try:
            self._save_worker_transcript(attempt["container"], work=f"{thread['repo']} {thread['id']}", attempt=attempt)
            isolation.stop_worker(attempt["container"])  # the grant stays: same worker, next turn
            extra = {"model": attempt["model"]} if attempt["model"] else {}
            if self.cfg.compute.enabled:
                compute_token = self.worker_compute_tokens.issue(attempt["container"])
                extra["compute_env"] = {"VAPULA_URL": compute.worker_compute_url(), "VAPULA_TOKEN": compute_token}
            claude_worker.start(attempt["workspace"], text, name=attempt["container"], token=token,
                                state=state, resume=attempt["conversation"], **extra)
        except Exception as exc:  # noqa: BLE001 - publish the finished turn instead
            print(f"vapula: {thread['id']} could not resume Claude Code: {self._clean(exc)}",
                  file=sys.stderr)
            return False
        for message in pending:
            self.store.mark_delivered(message["id"], attempt["id"])
        self.store.set_state(thread["id"], "running", "")
        return True

    def _resume_antigravity(self, thread, attempt):
        """Run the owner's queued messages as the next turn of a finished agy conversation.

        As for Claude Code (_resume_claude), but agy needs no grant: a fresh container
        under the same name continues the conversation its log names, from the attempt's
        state directory (antigravity_worker.state_dir). When the conversation id is not
        in the log, or on any failure, the finished turn is published and the messages
        stay pending, becoming a follow-up task as before.
        """
        from fleet import antigravity_worker
        if self.store.coordination_help_reservation(thread["id"]):
            return False
        pending = self.store.pending_messages(thread["id"])
        state = antigravity_worker.state_dir(attempt["workspace"])
        if not pending or state.is_symlink() or not state.is_dir():
            return False
        try:
            conversation = antigravity_worker.conversation_id(attempt["container"])
        except Exception as exc:  # noqa: BLE001 - publish the finished turn instead
            print(f"vapula: {thread['id']} could not read the agy conversation: {self._clean(exc)}",
                  file=sys.stderr)
            return False
        if not conversation:
            return False
        self._cache_final_events(thread, attempt)
        text = CLAUDE_FOLLOW_UP + "\n".join(f"- {m['text']}" for m in pending)
        try:
            self._save_worker_transcript(attempt["container"], work=f"{thread['repo']} {thread['id']}", attempt=attempt)
            isolation.stop_worker(attempt["container"])
            extra = {"model": attempt["model"]} if attempt["model"] else {}
            if attempt["agent"]:  # the agent's remote MCP servers, as its first turn had
                extra["agent_id"] = attempt["agent"]
            if self.cfg.compute.enabled:
                compute_token = self.worker_compute_tokens.issue(attempt["container"])
                extra["compute_env"] = {"VAPULA_URL": compute.worker_compute_url(), "VAPULA_TOKEN": compute_token}
            antigravity_worker.start(attempt["workspace"], text, name=attempt["container"], state=state,
                                     resume=conversation, **extra)
        except Exception as exc:  # noqa: BLE001 - publish the finished turn instead
            print(f"vapula: {thread['id']} could not resume Antigravity: {self._clean(exc)}",
                  file=sys.stderr)
            return False
        for message in pending:
            self.store.mark_delivered(message["id"], attempt["id"])
        self.store.set_state(thread["id"], "running", "")
        return True

    # publishing -> awaiting-ci (resumable by stage)
    def _on_publishing(self, thread):
        attempt = self._landing_attempt(thread, self.store.current_attempt(thread["id"]))
        if self.store.coordination_help_reservation(thread["id"]):
            answer = self.store.coordination_help_answer(thread["id"], attempt["event_seq"])
            if not answer:
                self.store.set_state(thread["id"], "failed", "managed helper returned no answer")
                return
            self.store.update_attempt(attempt["id"], stage="help-complete")
            self._merged(thread, "managed help complete", completion_summary=answer)
            return
        repo, branch = thread["repo"], attempt["branch"]
        settings = self._settings(thread)
        beaded = self.series_repo(thread) and attempt["bead_seq"] >= 1
        # A beaded thread lands from its thread repository, which holds one commit per bead
        # (a goal job's: one per committed iteration).
        trusted = self.thread_repo(thread) if beaded else Path(attempt["workspace"] + "-controller")
        if attempt["stage"] == "launched" and beaded and thread.get("goal_json"):
            return self._goal_iteration(thread, attempt, settings)
        if attempt["stage"] == "launched" and beaded:
            return self._publish_bead(thread, attempt, settings)
        if attempt["stage"] == "launched":
            def consume(workspace):
                return (extract_assumptions(workspace),
                        naming.read_request(workspace) if thread["repo_created"] else None)
            verification_base = None if thread["repo_created"] else attempt["starting_sha"]
            gated = self.gate(attempt, trusted, self.git.clone_url(repo), settings, consume,
                              verification_base=verification_base)
            if gated.pending:
                return self._verifying(thread)
            if gated.reason:
                if gated.environment_fault:
                    return self._fail_environment(thread, attempt, gated.reason)
                return self._fail_attempt(thread, attempt, gated.reason)
            candidate, (assumptions, request) = gated.candidate, gated.consumed
            evidence.capture_worker(Path(attempt["workspace"]), worker_evidence_path(trusted))
            subject = neutralize(thread["instruction"].splitlines()[0][:60])
            sha = recovery.commit(candidate, f"{subject} (fleet {thread['id']})")
            body = pr_body(thread, assumptions, self._steering(thread))
            summary = evidence.render(trusted)
            _write_private(pr_body_path(trusted), body + ("\n\n" + summary if summary else ""))
            _write_private(review_input_path(trusted), json.dumps({
                "intent": body, "assumptions": assumptions,
                "summary": self._builder_summary(attempt), "verification": settings["verify_command"],
                "verification_note": gated.note,
                "tried_it": try_it.read(worker_evidence_path(trusted))}))
            if request is not None:
                name, description, note = request
                _write_private(repo_request_path(trusted), json.dumps(
                    {"name": name, "description": description, "note": note}))
            else:  # a retry reuses the checkout's name: drop an earlier attempt's request
                repo_request_path(trusted).unlink(missing_ok=True)
            self.store.update_attempt(attempt["id"], stage="committed", commit_sha=sha)
            attempt = self.store.attempt(attempt["id"])
        if attempt["stage"] == "committed":
            if settings.get("publication_review") and not self._publication_gate(
                    thread, attempt, trusted, settings):
                return
            try:
                recovery.push(trusted, branch, token=self.token,
                              remote_url=self.git.clone_url(thread["repo"]),
                              sha=attempt["commit_sha"])
            except subprocess.CalledProcessError as exc:
                text = f"{exc.stderr or ''}{exc.output or ''}"
                if thread["repo_created"] and any(word in text for word in PUSH_REJECTED):
                    reason = ("main changed while the agent worked; "
                              "retry to start again from the current main")
                    self.store.update_attempt(attempt["id"], stage="push-rejected", detail=reason)
                    self.store.set_state(thread["id"], "stalled", reason)
                    return
                raise
            self.store.update_attempt(attempt["id"], stage="pushed")
            attempt = self.store.attempt(attempt["id"])
        if thread["repo_created"] and attempt["stage"] == "pushed":
            self._merged(thread, self._apply_name(thread, trusted))
            return
        # "pr" with the state still publishing: the state write after open_pull
        # failed. open_pull returns the existing pull request.
        if attempt["stage"] in {"pushed", "pr"}:
            body = read_bookkeeping(trusted, pr_body_path(trusted), PR_BODY) or pr_body(thread, "", self._steering(thread))
            raw = _read_regular(review_input_path(trusted))
            try:
                note = json.loads(raw).get("verification_note") if raw else None
            except (ValueError, AttributeError):
                note = None  # a torn or foreign review input: publish without the note
            body = _with_verification_note(body, note)
            risk_review = next((row for row in reversed(self.store.reviews(thread["id"]))
                                if row["kind"] == "publication"
                                and row["piece_id"] == str(attempt["id"])
                                and row["scope_hash"] == attempt["commit_sha"]), None)
            if risk_review:
                body = body.rstrip() + "\n\n" + RISK_PENDING
            archives = ([worker_evidence_path(trusted, n) for n in range(1, attempt["bead_seq"] + 1)]
                        if beaded else [worker_evidence_path(trusted)])
            has_worker_evidence = any(evidence.render_worker(archive) for archive in archives)
            if has_worker_evidence:
                body = body.rstrip() + "\n\n" + WORKER_EVIDENCE_PENDING
            pull = self.git.open_pull(repo, head=branch, base=settings["integration_branch"],
                                      title=pr_title(thread), body=body)
            if risk_review:
                if RISK_PENDING not in (pull.get("body") or ""):
                    self.git.request(f"/repos/{repo}/pulls/{pull['number']}", "PATCH",
                                     {"body": (pull.get("body") or "").rstrip() + "\n\n" + RISK_PENDING})
                self.git.set_risk_label(repo, pull["number"], risk_review["risk"])
                if review.split_notes(risk_review.get("notes") or [])[0]:
                    self.git.add_label(repo, pull["number"], review.OWNER_CHECK_LABEL)
            try:
                self.store.note_fleet_pull(repo, pull["number"], source="vapula-direct", work_ref=thread["id"],
                                           risk=risk_review["risk"] if risk_review else "unrated",
                                           tier=track_record.fleet_tier(attempt["provider"]),
                                           model=attempt["model"], agent=attempt["agent"] or thread["contact"] or "",
                                           fleet_sha=attempt["commit_sha"])
            except Exception as exc:  # noqa: BLE001 - bookkeeping never holds back a published pull request
                print(f"vapula: {thread['id']} track record note failed: {self._clean(exc)}", file=sys.stderr)
            if has_worker_evidence:
                if WORKER_EVIDENCE_PENDING not in (pull.get("body") or ""):
                    self.git.request(f"/repos/{repo}/pulls/{pull['number']}", "PATCH",
                                     {"body": (pull.get("body") or "").rstrip() + "\n\n"
                                      + WORKER_EVIDENCE_PENDING})
                self.git.attach_worker_evidence(repo, pull["number"], archives)
            self.store.update_attempt(attempt["id"], stage="pr")
            self.store.set_state(thread["id"], "awaiting-ci", pr_number=pull["number"],
                                 pr_url=pull.get("html_url") or "")

    def _publication_attempt(self, thread, builder, role):
        for row in reversed(self.store.attempts(thread["id"])):
            if row["role"] != role or row["continuation_of"] != builder["id"]:
                continue
            if row["status"] in {"launch-failed", "usage-wait", "verdict-retry"}:
                continue
            if not row["finished_at"] and row["stage"] != "launched":
                # A restart between recording the container name and its worker
                # identity cannot safely poll that incomplete attempt. Stop it
                # before launching a fresh reviewer from the same commit.
                self.abort_spawn(row["id"], row["container"],
                                 RuntimeError("publication worker launch interrupted"))
                return None
            return row
        return None

    def _publication_engine(self, thread, builder):
        """Recheck the selected provider and local slot; never reroute the model."""
        agent_id = builder["agent"] or thread["contact"]
        if wait := self.worker_wait(agent_id):
            if thread["reason"] != wait:
                self.store.set_state(thread["id"], "publishing", wait)
            return None
        contact = self._job_contact(thread)
        self.capacity.refresh()
        provider, reason = self.capacity.decide(contact)
        if provider != builder["provider"]:
            self.store.set_state(thread["id"], "publishing",
                                 f"waiting for {builder['provider']} review capacity: {reason}")
            return None
        resolved = self.cfg.engine_for(agent_id, provider)
        if resolved is None:
            self.store.set_state(thread["id"], "stalled", "review model is no longer configured")
            return None
        wait = self.local_slot_wait(provider, resolved)
        if wait:
            self.store.set_state(thread["id"], "publishing", wait)
            return None
        return replace(resolved, model=builder["model"] or resolved.model)

    def _goal_review_left(self, thread, builder):
        """For a goal job's frontier reviewer or repair: the goal tokens left, or None when the
        budget does not apply (not a goal job, or a local model, which is charged nothing)."""
        if not thread.get("goal_json") or builder["provider"] not in usage.METERED:
            return None
        goal = self.goal(thread)
        if goal.get("token_budget") is None:
            return None
        return goal["token_budget"] - self.store.goal_tokens_charged(thread["id"], thread["followups"])

    def _goal_review_spent(self, thread, builder):
        """Why a goal job's review or repair cannot start for lack of budget, or ''.

        The loop leaves goals.review_reserve; less than that left means the reserve is gone, and a
        reviewer on a smaller grant would only run out mid-review."""
        left = self._goal_review_left(thread, builder)
        goal = self.goal(thread)
        if left is None or left >= max(1, goals.review_reserve(goal)):
            return ""
        return (f"the goal's token budget is spent ({goal['token_budget'] - left:,} of "
                f"{goal['token_budget']:,} tokens)")

    def _publication_start(self, thread, builder, trusted, role, round_, prompt, settings):
        resolved = self._publication_engine(thread, builder)
        if resolved is None:
            return False
        agent = builder["agent"] or thread["contact"]
        left = self._goal_review_left(thread, builder)
        if left is not None:
            # Charged to the goal (Store.goal_tokens_charged); the broker refuses it past what is left.
            settings = dict(settings, broker_budget=max(1, project.capped_budget(
                settings.get("broker_budget", project.DEFAULTS["broker_budget"]), int(left))))
        workspace = Path(f"{trusted}-{role}-{round_}")
        sha = builder["commit_sha"]
        worker_id = self.store.new_attempt(
            thread["id"], builder["branch"], str(workspace), builder["provider"],
            bead_seq=builder["bead_seq"], model=resolved.model,
            agent=agent, role=role,
            piece_id=str(round_), continuation_of=builder["id"])
        name = isolation.new_direct_name()
        self.store.update_attempt(worker_id, container=name, starting_sha=sha, commit_sha=sha,
                                  **({"token_budget": settings["broker_budget"]} if left is not None else {}))
        try:
            recovery.prepare(workspace, str(trusted), builder["branch"], token="", source=sha)
            if role == "publication-review":
                verdict_path = workspace / review.PIECE_FILE
                if verdict_path.is_dir() and not verdict_path.is_symlink():
                    shutil.rmtree(verdict_path)
                else:
                    verdict_path.unlink(missing_ok=True)
            else:
                # The repair worker's Git metadata is untrusted. Keep a frozen
                # controller clone as import source before it can edit anything.
                recovery.prepare(Path(f"{trusted}-repair-base"), str(trusted),
                                 builder["branch"], token="", source=sha)
            worker = self.spawn(worker_id, workspace, name, prompt, builder["provider"], resolved,
                                settings, use_opencode=False, read_only=role == "publication-review",
                                writable=(review.PIECE_FILE,) if role == "publication-review" else ())
            self.record_worker(worker_id, worker)
        except Exception as exc:
            problem = self.abort_spawn(worker_id, name, exc)
            if problem == capacity.LOCAL_SLOT_WAIT:
                self.store.set_state(thread["id"], "publishing", problem)
                return False
            self.store.set_state(thread["id"], "stalled", f"{role} could not start: {problem}")
            return False
        self.store.set_state(thread["id"], "publishing", f"{role} running")
        return False

    def _publication_gate(self, thread, builder, trusted, settings):
        """Review the exact verified commit, repair once, then retain the final verdict."""
        sha = builder["commit_sha"]
        history = [row for row in self.store.reviews(thread["id"])
                   if row["kind"] == "publication" and row["piece_id"] == str(builder["id"])]
        current = next((row for row in reversed(history) if row["scope_hash"] == sha), None)
        if current is not None:
            repair_attempt = self._publication_attempt(thread, builder, "publication-repair")
            # A goal job's budget may not pay for a repair: publish the verdict as it is.
            unpaid = "" if repair_attempt else self._goal_review_spent(thread, builder)
            if current["verdict"] == "changes" and current["round"] == 1 and not unpaid and not (
                    repair_attempt and repair_attempt["status"] == "no-change"):
                return self._publication_repair(thread, builder, trusted, current, settings)
            body_path = pr_body_path(trusted)
            body = _read_regular(body_path) or pr_body(thread, "", self._steering(thread))
            if "**Fresh-context review**" not in body:
                verdict = {"verdict": current["verdict"], "notes": current["notes"],
                           "risk": current["risk"], "risk_reasons": current["risk_reasons"]}
                repair = ("one repair attempted" if repair_attempt
                          else f"skipped, {unpaid}" if unpaid and current["verdict"] == "changes" else "")
                section = publication_review.section(sha, current["agent"], current["model"],
                                                     verdict, repair, _review_contracts(trusted, sha))
                _write_private(body_path, publication_review.with_risk(body, current["risk"])
                               + "\n\n" + section)
            return True
        if len(history) >= 2:
            self.store.set_state(thread["id"], "stalled", "reviewed head changed after the final review")
            return False
        reviewing = self._publication_attempt(thread, builder, "publication-review")
        unpaid = ("" if reviewing and reviewing["starting_sha"] == sha  # a reviewer of this commit started
                  else self._goal_review_spent(thread, builder))
        if unpaid:
            # Like a loop that ran out of budget: no reviewer starts, and the pull request says so.
            return self._publication_skipped(thread, trusted, sha, unpaid, history[-1] if history else None)
        return self._publication_review(thread, builder, trusted, settings, len(history) + 1)

    def _publication_skipped(self, thread, trusted, sha, why, earlier=None):
        """Publish without a (further) review, saying why: a goal job's budget cannot pay for it.

        *earlier*: the review of the commit before a repair changed it, kept as the verdict."""
        body_path = pr_body_path(trusted)
        body = _read_regular(body_path) or pr_body(thread, "", self._steering(thread))
        if "**Fresh-context review**" not in body:
            if earlier is None:
                section = publication_review.skipped_section(sha, why)
            else:
                verdict = {"verdict": earlier["verdict"], "notes": earlier["notes"],
                           "risk": earlier["risk"], "risk_reasons": earlier["risk_reasons"]}
                section = publication_review.section(
                    earlier["scope_hash"], earlier["agent"], earlier["model"], verdict,
                    f"one repair attempted (now `{sha[:40]}`); re-review skipped, {why}",
                    _review_contracts(trusted, earlier["scope_hash"]))
                body = publication_review.with_risk(body, earlier["risk"])
            _write_private(body_path, body + "\n\n" + section)
        return True

    def _publication_verdict_retries(self, thread, builder):
        return sum(
            1 for row in self.store.attempts(thread["id"])
            if row["role"] == "publication-review"
            and row["continuation_of"] == builder["id"]
            and row["starting_sha"] == builder["commit_sha"]
            and row["status"] == "verdict-retry"
        )

    def _publication_review(self, thread, builder, trusted, settings, round_):
        attempt = self._publication_attempt(thread, builder, "publication-review")
        if attempt is not None and attempt["starting_sha"] != builder["commit_sha"]:
            attempt = None
        if attempt is None:
            raw = _read_regular(review_input_path(trusted))
            inputs = json.loads(raw) if raw else {"intent": pr_body(thread, "", self._steering(thread))}
            base = builder["starting_sha"]
            if self.series_repo(thread) and builder["bead_seq"] >= 1:
                origin = "refs/remotes/origin" if thread.get("base_branch") else "origin"
                merged = recovery._git(trusted, "merge-base", "HEAD",
                                       f"{origin}/{settings['integration_branch']}", check=False)
                if merged.returncode == 0:
                    base = merged.stdout.strip()
            patch = publication_review.diff(trusted, base, builder["commit_sha"])
            changed = "\n".join(recovery.changed_files(trusted, base, builder["commit_sha"]))
            contracts = publication_review.contracts_review(trusted, base, builder["commit_sha"], patch)
            _write_private(review_contracts_path(trusted), json.dumps(
                {"sha": builder["commit_sha"], "summary": contracts["summary"]}))
            text = publication_review.prompt(
                intent=_with_verification_note(inputs.get("intent", ""), inputs.get("verification_note")),
                summary=inputs.get("summary", ""),
                assumptions=inputs.get("assumptions", ""),
                verification=inputs.get("verification", settings["verify_command"]),
                changed=changed, patch=patch, sha=builder["commit_sha"],
                contracts=contracts["prompt"], tried_it=inputs.get("tried_it", ""))
            if self._publication_verdict_retries(thread, builder) > 0:
                text += (
                    "\nIMPORTANT: The previous review attempt finished without a valid JSON verdict. "
                    f"Write the verdict JSON object to {review.PIECE_FILE} (or output the JSON object "
                    "in your final message) before finishing.\n"
                )
            return self._publication_start(thread, builder, trusted, "publication-review",
                                           round_, text, settings)
        status = attempt["status"] if attempt["finished_at"] else self.worker_status(attempt)
        if not status:
            return False
        if not attempt["finished_at"]:
            self.finish_worker(thread, attempt, status)
        if status != "FINISHED":
            spent = self._goal_review_spent(thread, builder)
            finished = self.store.attempt(attempt["id"])
            if finished["provider"] in usage.PROVIDERS and self.usage_limit_hit(finished):
                self._pause_for_usage(thread, finished, save=False)
                return False
            if spent:  # a Retry would only start another reviewer the budget cannot pay for
                earlier = [row for row in self.store.reviews(thread["id"])
                           if row["kind"] == "publication" and row["piece_id"] == str(builder["id"])]
                return self._publication_skipped(thread, trusted, builder["commit_sha"],
                                                 f"the reviewer ended {status} and {spent}",
                                                 earlier[-1] if earlier else None)
            reason = (f"reviewer ended with {status}: {self._clean(finished['detail'], 200)}"
                      if finished["detail"] else f"reviewer ended with {status}")
            self.store.set_state(thread["id"], "stalled", reason)
            return False
        saved = review_result_path(trusted, round_)
        if not saved.exists():
            raw = _read_regular(Path(attempt["workspace"]) / review.PIECE_FILE)
            if raw is not None:
                _write_private(saved, raw)
        fallback = _read_regular(saved)
        if fallback is None:
            fallback = self._final_assistant_text(attempt)
        verdict, problem = review.read_verdict(attempt["workspace"], "piece",
                                               final_message=fallback)
        if verdict is None:
            if (self._publication_verdict_retries(thread, builder) < 1
                    and not self._goal_review_spent(thread, builder)):
                self.store.update_attempt(attempt["id"], status="verdict-retry",
                                          detail=f"reviewer verdict invalid: {problem}")
                return False
            self.store.set_state(thread["id"], "stalled", f"reviewer verdict invalid: {problem}")
            return False
        if not saved.exists():
            _write_private(saved, json.dumps(verdict))
        if not any(row["round"] == round_ for row in self.store.reviews(thread["id"])
                   if row["kind"] == "publication" and row["piece_id"] == str(builder["id"])):
            self.store.add_review(thread["id"], str(builder["id"]), "publication", round_,
                                  attempt["agent"], attempt["model"], verdict["verdict"],
                                  verdict["notes"], scope_hash=builder["commit_sha"],
                                  risk=verdict["risk"], risk_reasons=verdict["risk_reasons"])
        return False  # the next step consumes the durable verdict

    def _publication_repair(self, thread, builder, trusted, verdict, settings):
        attempt = self._publication_attempt(thread, builder, "publication-repair")
        if attempt is None:
            _, worker_notes = review.split_notes(verdict["notes"])
            notes = "\n".join(f"- {note}" for note in worker_notes)
            text = ("Repair the verified candidate in /workspace. Address these fresh-context "
                    f"review findings:\n{notes}\nRun {settings['verify_command']} and report the result. "
                    "Write .fleet-evidence/evidence.md with the commands and observed result; "
                    "put up to five useful screenshots or short logs there, each under 1 MiB. "
                    "Do not commit, push, open a PR, or change unrelated code. This is the only repair round.\n"
                    + try_it.instruction(try_it.start_command(settings)))
            return self._publication_start(thread, builder, trusted, "publication-repair", 1,
                                           text, settings)
        status = attempt["status"] if attempt["finished_at"] else self.worker_status(attempt)
        if not status:
            return False
        if not attempt["finished_at"]:
            self.finish_worker(thread, attempt, status)
        if status == "no-change":
            return False
        if status != "FINISHED":
            finished = self.store.attempt(attempt["id"])
            if finished["provider"] in usage.PROVIDERS and self.usage_limit_hit(finished):
                self._pause_for_usage(thread, finished, save=False)
                return False
            reason = (f"review repair ended with {status}: {self._clean(finished['detail'], 200)}"
                      if finished["detail"] else f"review repair ended with {status}")
            self.store.set_state(thread["id"], "stalled", reason)
            return False
        verification_base = None if thread["repo_created"] else builder["starting_sha"]
        gated = self.gate(attempt, trusted, str(Path(f"{trusted}-repair-base")), settings,
                          verification_base=verification_base)
        if gated.pending:
            return self._verifying(thread)
        if gated.no_change:
            self.store.update_attempt(attempt["id"], status="no-change", detail="repair changed no files")
            return False
        if gated.reason:
            self.store.set_state(thread["id"], "stalled", f"review repair failed verification: {gated.reason}")
            return False
        proof_archive = worker_evidence_path(
            trusted, builder["bead_seq"] if self.series_repo(thread) and builder["bead_seq"] >= 1 else None)
        evidence.capture_worker(Path(attempt["workspace"]), proof_archive)
        new_sha = recovery.commit(gated.candidate, f"Review repair (fleet {thread['id']})")
        self.store.update_attempt(builder["id"], commit_sha=new_sha)
        raw = _read_regular(review_input_path(trusted))
        if raw:
            inputs = json.loads(raw)
            inputs["summary"] = self._builder_summary(attempt)
            inputs["verification_note"] = gated.note
            _write_private(review_input_path(trusted), json.dumps(inputs))
        return False

    def _publish_bead(self, thread, attempt, settings):
        """Verify one bead's candidate and commit it into the thread repository, then advance.

        The same gates as a single-session task run on the whole tree at this
        bead, so a bead that breaks earlier beads' tests is never committed.
        """
        tid, series, n = thread["id"], thread["followups"], attempt["bead_seq"]
        beads = self.store.plan(tid, series)
        total, bead = len(beads), beads[n - 1]
        thread_repo = self.thread_repo(thread)
        trusted = Path(attempt["workspace"] + "-controller")
        assumptions, request = "", None
        if bead["state"] == NEEDS_OWNER:  # recorded before a restart: finish the hand-off
            return self._bead_needs_owner(thread, attempt, beads, settings)
        if attempt["commit_sha"] and self._head(thread_repo) == attempt["commit_sha"]:
            # Committed and fast-forwarded before a crash: record it, never redo it.
            raw = _read_regular(bead_metadata_path(thread_repo, n))
            if raw is None:
                raise RuntimeError(f"bead {n}/{total} committed without publication metadata")
            metadata = json.loads(raw)
            assumptions, request = metadata["assumptions"], metadata["request"]
            sha = attempt["commit_sha"]
            self.store.update_bead(tid, series, n, state="done", commit_sha=sha)
            note = self._close_mirrored(bead, f"verified {sha[:12]}")
        else:
            polled = self.verifications.poll(trusted, attempt["id"])
            if polled is None:
                polled = self._import_bead(thread, attempt, trusted, thread_repo, settings)
                if polled is None:
                    return  # the attempt was failed
                if polled == NEEDS_OWNER:
                    return self._bead_needs_owner(thread, attempt, self.store.plan(tid, series), settings)
            if polled is Verifications.RUNNING:
                return self._verifying(thread)
            (candidate, assumptions, request), verification = polled
            if candidate is None:  # done already: the worker changed nothing, and said why
                why = verification
                _write_private(bead_metadata_path(thread_repo, n), json.dumps(
                    {"assumptions": assumptions, "request": request}))
                self.store.update_bead(tid, series, n, state="done", note=why)
                note = self._close_mirrored(bead, why or "done already")
            else:
                if not verification.passed:
                    env_fault = getattr(verification, "environment_fault", "")
                    if env_fault:
                        reason = f"environment fault: {env_fault} (verify_command: {settings['verify_command']})"
                        return self._fail_environment(thread, attempt, reason)
                    return self._fail_attempt(thread, attempt,
                                              self._verification_reason(verification.detail, settings))
                evidence.capture_worker(Path(attempt["workspace"]),
                                        worker_evidence_path(thread_repo, n))
                # Save consumed worker metadata before the commit/merge checkpoint.
                _write_private(bead_metadata_path(thread_repo, n), json.dumps(
                    {"assumptions": assumptions, "request": request,
                     "verification_note": verification.note}))
                sha = recovery.commit(candidate, f"{neutralize(bead['title'])} (fleet {tid}, bead {n}/{total})")
                self.store.update_attempt(attempt["id"], commit_sha=sha)
                # Both paths are controller-owned and local: no credential, no worker git.
                _git(thread_repo, "fetch", str(trusted), "HEAD")
                _git(thread_repo, "merge", "--ff-only", "FETCH_HEAD")
                self.store.update_bead(tid, series, n, state="done", commit_sha=sha)
                note = self._close_mirrored(bead, f"verified {sha[:12]}")
        if assumptions:
            previous = _read_regular(assumptions_path(thread_repo)) or ""
            section = f"> Bead {n}:\n{assumptions}\n\n"
            if section not in previous:
                _write_private(assumptions_path(thread_repo), previous + section)
        if request is not None and request[0]:
            name, description, request_note = request
            _write_private(repo_request_path(thread_repo), json.dumps(
                {"name": name, "description": description, "note": request_note}))
        if n < total:
            self.store.set_state(tid, "queued", note, bead_seq=n + 1, retries_used=0)
            return
        self._land_series(thread, attempt, beads, settings, note)

    def _bead_needs_owner(self, thread, attempt, beads, settings):
        """Hand bead n, already recorded as needing the owner, to the owner, then move on.

        Its unfinished work is pushed to a needs-owner branch, as the scanner does, and where it
        went is recorded on the bead before anything else, so a replay never pushes it again. Its
        bd mirror gets the scanner's note and human label and stays open; a mirror failure is
        noted and never holds the thread. The next bead runs; after the last one the series lands
        what earlier beads committed, or stalls for the owner when nothing was built.
        """
        tid, series, n, total = thread["id"], thread["followups"], attempt["bead_seq"], len(beads)
        bead = beads[n - 1]
        question, where, assumed = needs_owner_parts(bead["note"])
        if not where:
            where = self._keep_needs_owner_work(thread, attempt, bead)
            self.store.update_bead(tid, series, n, note=needs_owner_note(question, where, assumed))
        notes = [f"bead {n}/{total} needs the owner: {one_line(question, 200)}"]
        if self.mirror is not None and bead["bd_id"]:
            text = needs_owner_note(f"{NEEDS_OWNER_LEAD}\n{question}", where, assumed) + "\n\n" + NEEDS_OWNER_HINT
            try:
                self.mirror.hand_to_owner(bead["bd_id"], text, label=server_beads.HUMAN_LABEL)
            except Exception as exc:  # noqa: BLE001 - the store is the source of truth; bd is a mirror
                notes.append(f"beads mirror failed: {self._clean(exc, 200)}")
        note = "; ".join(notes)
        beads = self.store.plan(tid, series)
        if n < total:
            self.store.set_state(tid, "queued", note, bead_seq=n + 1, retries_used=0)
            return
        builder = self._last_committed_attempt(thread)
        if builder is not None:
            self._land_series(thread, builder, beads, settings, note)
            return
        # Nothing was built: a stall the owner sees, never a merge that reads as success and is pruned.
        # bead_seq past the plan, so a reply or retry plans a new series (_requeue_stalled).
        asked = "; ".join(f"{b['title']}: {one_line(needs_owner_parts(b['note'])[0], 300)}"
                          for b in beads if b["state"] == NEEDS_OWNER)
        self.store.set_state(tid, "stalled", f"nothing was built: the agent needs the owner for these "
                                             f"beads; reply with the answers to plan again: {asked}"[:2000],
                             bead_seq=total + 1)

    def _keep_needs_owner_work(self, thread, attempt, bead):
        """Push a needs-owner bead's unfinished work to a needs-owner branch; say where it is."""
        trusted = Path(attempt["workspace"] + "-controller")
        kept = (f"it is in {attempt['workspace']} on the Vapula host until the thread's checkouts "
                "are pruned.")
        if not (trusted / ".git").is_dir():
            return f"The unfinished work was not imported; {kept}"
        drop_needs_owner(trusted)  # a crash after the hand-off was recorded may have left it
        candidate = recovery.inspect_trusted(trusted)
        if candidate is None:
            return "The agent made no changes."
        if recovery.publication_rejected(candidate):
            return f"The unfinished work was refused for publication ({self._clean(candidate.detail, 300)}); {kept}"
        branch = bead_work.needs_owner_branch(bead["bd_id"] or f"{thread['id']}-bead{attempt['bead_seq']}",
                                              attempt["id"])
        try:
            sha = recovery.save_wip(trusted, f"refs/heads/{branch}",
                                    f"Vapula: unfinished work on {neutralize(bead['title'])}, waiting for the owner",
                                    token=self.token, remote_url=self.git.clone_url(thread["repo"]))
        except (RuntimeError, subprocess.CalledProcessError, OSError) as exc:
            return f"The unfinished work could not be pushed ({self._clean(exc, 300)}); {kept}"
        return f"The unfinished work is on branch {branch} ({sha[:12]}); it was not merged."

    def _last_committed_attempt(self, thread):
        """The builder of the newest bead of this series that committed, if any."""
        head = self._head(self.thread_repo(thread))
        return next((a for a in reversed(self.store.attempts(thread["id"]))
                     if a["series"] == thread["followups"] and not a["role"] and a["bead_seq"] >= 1
                     and a["commit_sha"] == head), None)

    def _landing_attempt(self, thread, attempt):
        """The attempt a beaded series lands from: once the series ended on a bead handed to the
        owner, the builder of the last bead that committed, never the skipped one."""
        if (not self.beaded(thread) or attempt is None or attempt["bead_seq"] < 1 or attempt["role"]
                or attempt["stage"] != "launched"):
            return attempt
        beads = self.store.plan(thread["id"], thread["followups"])
        if thread["bead_seq"] <= len(beads) or beads[attempt["bead_seq"] - 1]["state"] != NEEDS_OWNER:
            return attempt
        builder = next((a for a in reversed(self.store.attempts(thread["id"]))
                        if a["series"] == thread["followups"] and not a["role"] and a["bead_seq"] >= 1
                        and a["stage"] in {"committed", "pushed", "pr", "push-rejected"}), None)
        return builder or attempt

    def _land_series(self, thread, builder, beads, settings, note):
        """After the last bead: the thread repository is ready to land (Task 6 stages).

        *builder* is the attempt the landing is recorded on and whose summary the reviewer reads:
        the last bead's, or the last committed bead's when the last one was handed to the owner."""
        attempt = builder
        tid, total = thread["id"], len(beads)
        thread_repo = self.thread_repo(thread)
        collected = (_read_regular(assumptions_path(thread_repo)) or "").strip()
        handed = [(i, b["title"], *needs_owner_parts(b["note"])[:2])
                  for i, b in enumerate(beads, 1) if b["state"] == NEEDS_OWNER]
        body = (pr_body(thread, collected, self._steering(thread)) + "\n\n**Beads**\n\n" +
                "\n".join(f"{i}. {neutralize(b['title'])}"
                          + (" (handed to the owner, not built)" if b["state"] == NEEDS_OWNER else "")
                          for i, b in enumerate(beads, 1)))
        if handed:
            body += ("\n\n**Handed to the owner**\n\nThe agent found no safe assumption for these beads, "
                     "so their work is not in this pull request:\n\n" +
                     "\n\n".join(f"{i}. {neutralize(title)}\n\n{_quote(question[:1000])}"
                                  + (f"\n\n{neutralize(where)}" if where else "")
                                  for i, title, question, where in handed))
        summary = evidence.render(thread_repo)
        if summary:
            body += "\n\n" + summary
        notes = []
        for i in range(1, total + 1):
            raw_meta = _read_regular(bead_metadata_path(thread_repo, i))
            if raw_meta:
                vnote = json.loads(raw_meta).get("verification_note", "")
                if vnote and vnote not in notes:
                    notes.append(vnote)
        verification_note = "; ".join(notes)
        if verification_note:
            body += f"\n\n**Verification note**\n\n{neutralize(verification_note)}"
        _write_private(pr_body_path(thread_repo), body)
        _write_private(review_input_path(thread_repo), json.dumps({
            "intent": body, "assumptions": collected,
            "summary": self._builder_summary(attempt), "verification": settings["verify_command"],
            **({"verification_note": verification_note} if verification_note else {})}))
        self.store.update_attempt(attempt["id"], stage="committed", commit_sha=self._head(thread_repo))
        self.store.set_state(tid, "publishing", note, bead_seq=total + 1)

    def _import_bead(self, thread, attempt, trusted, thread_repo, settings):
        """Import one bead's candidate and start its verification.

        Returns ((candidate, assumptions, request), verification) when the
        verdict is in, with candidate None and the worker's reason in place of
        a verification for a bead that was done already; RUNNING while the
        verify runs; None once the attempt has been failed here.
        """
        start = attempt["starting_sha"]
        try:
            candidate = recovery.import_candidate(attempt["workspace"], trusted, str(thread_repo),
                                                  attempt["branch"], token=self.token, starting_sha=start)
            if candidate and candidate.changed and candidate.detail.startswith(tidy.CHECK_PREFIX):
                tidy.strip_whitespace(candidate.workspace, start)
                candidate = recovery.inspect_trusted(candidate.workspace)
            rejected = bool(candidate and candidate.changed and recovery.publication_rejected(candidate))
        except Exception as exc:  # noqa: BLE001 - an unimportable candidate is a failed attempt
            return self._fail_attempt(thread, attempt,
                                      f"the candidate could not be imported: {self._clean(exc, 300)}")
        workspace = candidate.workspace if candidate else trusted
        question = read_needs_owner(workspace, start)
        if question:
            # Recorded before anything is acted on, so a restart resumes the hand-off from the store
            # and never imports, verifies or commits this bead again.
            assumptions = extract_assumptions(workspace)
            self.store.update_bead(thread["id"], thread["followups"], attempt["bead_seq"],
                                   state=NEEDS_OWNER, note=needs_owner_note(question.strip(), "", assumptions))
            drop_needs_owner(workspace)
            return NEEDS_OWNER
        if question is not None:
            drop_needs_owner(workspace)  # an empty note asks nothing; it is only kept out of the commit
        if rejected:
            return self._fail_attempt(thread, attempt, tidy.summarize(self._clean(candidate.detail, 4000)))
        done_already, why = plan.read_bead_note(workspace)
        assumptions = extract_assumptions(workspace)
        request = naming.read_request(workspace) if thread["repo_created"] else None
        if not candidate or not candidate.changed or _no_change(workspace, start):
            if not done_already:
                return self._fail_attempt(thread, attempt, "the agent finished with no change")
            return (None, assumptions, request), why
        verification_base = None if thread["repo_created"] else start
        return self._verify(trusted, attempt, (candidate, assumptions, request), candidate, settings,
                            verification_base=verification_base)

    def _verifying(self, thread):
        """Leave a thread publishing while its verification runs, saying so once."""
        if thread["reason"] != VERIFYING:
            self.store.set_state(thread["id"], thread["state"], VERIFYING)

    # Goal jobs (vap-ec0r.9): queued -> running -> publishing (one iteration) -> queued at the next,
    # until the stop condition holds or a cap is reached; then one pull request for every iteration.
    def _goal_elapsed(self, thread):
        """Seconds since the series' first iteration launched; None before it has."""
        started = [_epoch(row["created_at"]) for row in self.store.goal_iterations(thread["id"], thread["followups"])]
        started = [t for t in started if t is not None]
        return self.clock() - min(started) if started else None

    def _goal_out_of_time(self, thread, goal):
        elapsed = self._goal_elapsed(thread)
        return elapsed is not None and elapsed >= goal["max_minutes"] * 60

    def _goal_next(self, thread, goal):
        """Prepare the next iteration, or end the loop when a cap is reached; the thread, or None once ended.

        Checked before the usage gate and the worker limit, so a loop past a cap never waits for room."""
        if thread["bead_seq"] == 0:
            target = self._target(thread)
            if target is None:
                return None
            _, base, branch = target
            self._ensure_thread_repo(thread, base, branch)
            self.store.set_state(thread["id"], "queued", thread["reason"], held=bool(thread.get("held")),
                                 bead_seq=1)
            thread = self.store.thread(thread["id"])
        if not self._goal_baseline(thread, goal):
            return None
        reason = goals.cap_reason(goal, next_seq=thread["bead_seq"], elapsed_seconds=self._goal_elapsed(thread),
                                  tokens_charged=self.store.goal_tokens_charged(thread["id"], thread["followups"]),
                                  iterations=self.store.goal_iterations(thread["id"], thread["followups"]))
        if reason:
            self._goal_end(thread, f"not met: {reason}")
            return None
        return thread

    def _goal_baseline(self, thread, goal):
        """Run the goal's check once on the thread repository's head before iteration 1 and keep it as
        iteration 0. True once it is recorded (or the series is past it); False while it runs or
        when it ended the job because the goal already holds.

        The check only reads the base, so a restart that forgets a running check runs it again;
        the row's first created_at keeps the wall clock running from the first try."""
        tid, series = thread["id"], thread["followups"]
        rows = self.store.goal_iterations(tid, series)
        if any(row["seq"] >= 1 for row in rows) or any(row["outcome"] == goals.BASELINE for row in rows):
            return True  # a series that predates baselines starts without one
        thread_repo = self.thread_repo(thread)
        owner = f"goal-baseline-{series}"
        polled = self.verifications.poll(thread_repo, owner)
        if polled is None and self._goal_out_of_time(thread, goal):
            # A baseline check that kept failing (a verifier error retries it) ends with the clock.
            reason = f"wall-clock cap reached ({goal['max_minutes']} minutes)"
            self.store.goal_iteration_finish(tid, series, 0, "failed", detail=f"baseline not measured: {reason}")
            self._goal_end(self.store.thread(tid), f"not met: {reason}")
            return False
        if polled is None:
            self.store.goal_iteration_start(tid, series, 0, 0)  # starts the wall clock
            head = self._head(thread_repo)
            deadline = self.clock() + goal["max_minutes"] * 60 - (self._goal_elapsed(thread) or 0)
            timeout = max(1, int(min(goal["check_timeout_seconds"], deadline - self.clock())))
            self.verifications.start(thread_repo, owner, head,
                                     lambda: isolation.verify(thread_repo, goal["command"], timeout_seconds=timeout))
            polled = self.verifications.poll(thread_repo, owner)
        if polled is Verifications.RUNNING:
            if thread["reason"] != MEASURING_BASELINE:
                self.store.set_state(tid, "queued", MEASURING_BASELINE, held=bool(thread.get("held")))
            return False
        head, (passed, output) = polled
        check_result, metric, met = goals.evaluate(goal, passed, output)
        self.store.goal_iteration_finish(tid, series, 0, goals.BASELINE, commit_sha=head, check_result=check_result,
                                         metric=metric, detail=(output or "")[-goals.CHECK_TAIL:])
        measured = f", metric {metric:g}" if metric is not None else ""
        if met:
            text = (f"Goal already met before any change (baseline at {head[:10]}: check {check_result}{measured}); "
                    "no change was needed, so no worker ran and no pull request was opened.")
            self.store.add_events(tid, [{"id": f"goal-baseline-{series}", "timestamp": now(), "type": "fleet.say",
                                         "text": text}], bead_seq=0, series=series)
            self._merged(thread, "goal already met before any change; nothing to do", goal_outcome="already met")
            return False
        self.store.add_events(tid, [{"id": f"goal-baseline-{series}", "timestamp": now(), "type": "fleet.say",
                                     "text": f"Goal baseline at {head[:10]}: check {check_result}{measured}."}],
                              bead_seq=0, series=series)
        return True

    def _goal_grant(self, thread, goal, settings):
        """*settings* with the broker grant held to the goal's remaining tokens, less the review
        reserve, and wall clock."""
        left = (None if goal.get("token_budget") is None else
                goal["token_budget"] - self.store.goal_tokens_charged(thread["id"], thread["followups"])
                - goals.review_reserve(goal))
        elapsed = self._goal_elapsed(thread) or 0
        seconds = goal["max_minutes"] * 60 - elapsed
        budget = settings.get("broker_budget", project.DEFAULTS["broker_budget"])
        deadline = settings.get("broker_deadline_seconds", project.DEFAULTS["broker_deadline_seconds"])
        capped = project.capped_budget(budget, None if left is None else int(left))
        return dict(settings, broker_budget=None if capped is None else max(1, capped),
                    broker_deadline_seconds=max(1, int(min(deadline, seconds))))

    def _goal_stop_running(self, thread, attempt, goal):
        """The wall clock ran out mid-iteration: stop the worker, drop its work, end the loop."""
        reason = f"wall-clock cap reached ({goal['max_minutes']} minutes)"
        if attempt["runtime"] != "opencode":
            self._cache_final_events(thread, attempt)
        self._stop_attempt(attempt)  # StopFailed propagates: never end a loop over a live worker
        self.store.update_attempt(attempt["id"], status="stopped", detail=f"stopped: {reason}", finished_at=now())
        try:
            isolation.reclaim_candidate(attempt["workspace"])
        except Exception as exc:  # noqa: BLE001 - the stopped worker's files only wait for pruning
            print(f"vapula: {thread['id']} workspace reclaim pending: {self._clean(exc)}", file=sys.stderr)
        self.store.goal_iteration_finish(thread["id"], attempt["series"], attempt["bead_seq"], "failed",
                                         detail=f"stopped mid-iteration: {reason}")
        self._goal_end(self.store.thread(thread["id"]), f"not met: {reason}")

    def _goal_check(self, candidate, settings, goal, deadline):
        """On the verification thread: the project's verification, then the goal's check on the same
        frozen candidate, in a fresh network-less verifier container (isolation.verify), never on
        this host. Neither runs past *deadline* (the wall-clock cap, epoch seconds).
        (verification, (passed, output) or None when verification failed)."""
        def left(limit):
            return max(1, int(min(limit, deadline - self.clock())))

        verification = recovery.verify(
            candidate, settings["verify_command"],
            timeout_seconds=left(settings.get("verify_timeout_seconds") or recovery.VERIFY_TIMEOUT_SECONDS),
            **({"e2e_command": settings["e2e_command"],
                "e2e_timeout_seconds": left(settings.get("e2e_timeout_seconds") or recovery.VERIFY_TIMEOUT_SECONDS)}
               if settings.get("e2e_command") else {}))
        if not verification.passed:
            return verification, None
        if deadline - self.clock() < 1:
            return verification, (False, "the wall-clock cap was reached before the check could run")
        return verification, isolation.verify(candidate.workspace, goal["command"],
                                              timeout_seconds=left(goal["check_timeout_seconds"]))

    def _import_goal(self, thread, attempt, trusted, thread_repo, settings, goal):
        """Import one iteration's candidate and start its verification and check; RUNNING, the
        result, or None once the iteration was failed here."""
        start = attempt["starting_sha"]
        try:
            candidate = recovery.import_candidate(attempt["workspace"], trusted, str(thread_repo),
                                                  attempt["branch"], token=self.token, starting_sha=start)
            if candidate and candidate.changed and candidate.detail.startswith(tidy.CHECK_PREFIX):
                tidy.strip_whitespace(candidate.workspace, start)
                candidate = recovery.inspect_trusted(candidate.workspace)
            rejected = bool(candidate and candidate.changed and recovery.publication_rejected(candidate))
        except Exception as exc:  # noqa: BLE001 - an unimportable candidate is a failed iteration
            return self._fail_attempt(thread, attempt,
                                      f"the candidate could not be imported: {self._clean(exc, 300)}")
        if rejected:
            return self._fail_attempt(thread, attempt, tidy.summarize(self._clean(candidate.detail, 4000)))
        workspace = candidate.workspace if candidate else trusted
        self._take_needs_owner(attempt, workspace)
        assumptions = extract_assumptions(workspace)
        if not candidate or not candidate.changed or _no_change(workspace, start):
            return self._fail_attempt(thread, attempt, self._asked_reason(attempt, NO_CHANGE))
        deadline = self.clock() + goal["max_minutes"] * 60 - (self._goal_elapsed(thread) or 0)
        self.verifications.start(trusted, attempt["id"], (candidate, assumptions),
                                 lambda: self._goal_check(candidate, settings, goal, deadline))
        return self.verifications.poll(trusted, attempt["id"])

    def _goal_iteration(self, thread, attempt, settings):
        """Verify one iteration, commit it when verification passes, run the goal's check, then advance.

        The check result is saved beside the thread repository before the commit, so a restart
        after the commit records this iteration from it and never checks or commits it again."""
        goal = self.goal(thread)
        tid, series, n = thread["id"], attempt["series"], attempt["bead_seq"]
        thread_repo = self.thread_repo(thread)
        trusted = Path(attempt["workspace"] + "-controller")
        saved = goal_check_path(thread_repo, n)
        raw = None if attempt["commit_sha"] else _read_regular(saved)
        prior = json.loads(raw) if raw else None
        if attempt["commit_sha"] and self._head(thread_repo) == attempt["commit_sha"]:
            raw = _read_regular(saved)
            if raw is None:
                raise RuntimeError(f"goal iteration {n} committed without its check result")
            result = json.loads(raw)
        elif prior and prior.get("discarded") and prior.get("attempt_id") == attempt["id"]:
            return self._goal_discard(thread, attempt, prior)  # decided before a restart: never checked again
        else:
            polled = self.verifications.poll(trusted, attempt["id"])
            if polled is None and self._goal_out_of_time(thread, goal):
                # No verification or check starts once the wall clock is spent.
                reason = f"wall-clock cap reached ({goal['max_minutes']} minutes)"
                self.store.goal_iteration_finish(tid, series, n, "failed", detail=f"not checked: {reason}")
                return self._goal_end(self.store.thread(tid), f"not met: {reason}")
            if polled is None:
                polled = self._import_goal(thread, attempt, trusted, thread_repo, settings, goal)
                if polled is None:
                    return  # the iteration was failed
            if polled is Verifications.RUNNING:
                return self._verifying(thread)
            (candidate, assumptions), (verification, check) = polled
            if not verification.passed:
                return self._fail_attempt(thread, attempt, self._asked_reason(
                    attempt, self._verification_reason(verification.detail, settings)))
            check_result, metric, met = goals.evaluate(goal, *check)
            earlier = [row for row in self.store.goal_iterations(tid, series) if row["seq"] < n]
            result = {"check_result": check_result, "metric": metric, "met": met,
                      "output": (check[1] or "")[-goals.CHECK_TAIL:], "assumptions": assumptions,
                      "attempt_id": attempt["id"], "discarded": goals.discard(goal, earlier, metric, met)}
            _write_private(saved, json.dumps(result))  # before acting on it, so a restart decides the same
            if result["discarded"]:
                return self._goal_discard(thread, attempt, result)
            evidence.capture_worker(Path(attempt["workspace"]), worker_evidence_path(thread_repo, n))
            subject = neutralize(thread["instruction"].splitlines()[0][:50])
            sha = recovery.commit(candidate, f"Goal iteration {n}: {subject} (fleet {tid})")
            self.store.update_attempt(attempt["id"], commit_sha=sha)
            # Both paths are controller-owned and local: no credential, no worker git.
            _git(thread_repo, "fetch", str(trusted), "HEAD")
            _git(thread_repo, "merge", "--ff-only", "FETCH_HEAD")
        sha = self.store.attempt(attempt["id"])["commit_sha"]
        self.store.goal_iteration_finish(tid, series, n, "committed", commit_sha=sha,
                                         check_result=result["check_result"], metric=result["metric"],
                                         detail=result["output"])
        if result["assumptions"]:
            previous = _read_regular(assumptions_path(thread_repo)) or ""
            section = f"> Iteration {n}:\n{result['assumptions']}\n\n"
            if section not in previous:
                _write_private(assumptions_path(thread_repo), previous + section)
        # Every committed iteration reaches the job's branch at once: a Stop keeps them all there.
        recovery.push(thread_repo, attempt["branch"], token=self.token,
                      remote_url=self.git.clone_url(thread["repo"]), sha=sha)
        metric = f", metric {result['metric']:g}" if result["metric"] is not None else ""
        note = f"iteration {n} committed {sha[:10]}: check {result['check_result']}{metric}"
        self.store.add_events(tid, [{"id": f"goal-iteration-{series}-{n}", "timestamp": now(), "type": "fleet.say",
                                     "text": f"Goal {note}."}], bead_seq=n, series=series)
        if result["met"]:
            return self._goal_end(self.store.thread(tid), "met")
        self.store.set_state(tid, "queued", note, bead_seq=n + 1, retries_used=0)

    def _goal_discard(self, thread, attempt, result):
        """keep: best. Record an iteration that made the metric worse as discarded and go on from the
        best kept commit. Nothing was committed or pushed, so the thread repository never moved."""
        tid, series, n = thread["id"], attempt["series"], attempt["bead_seq"]
        self.store.goal_iteration_finish(tid, series, n, goals.DISCARDED, check_result=result["check_result"],
                                         metric=result["metric"], detail=result["output"])
        best = goals.best_metric(self.goal(thread), self.store.goal_iterations(tid, series))
        measured = f"metric {result['metric']:g}" if result["metric"] is not None else "no metric"
        note = (f"iteration {n} discarded: {measured}, worse than the best so far ({best:g}); "
                f"the branch stays at {self._head(self.thread_repo(thread))[:10]}")
        self.store.add_events(tid, [{"id": f"goal-iteration-{series}-{n}", "timestamp": now(), "type": "fleet.say",
                                     "text": f"Goal {note}."}], bead_seq=n, series=series)
        self.store.set_state(tid, "queued", note, bead_seq=n + 1, retries_used=0)

    def _goal_end(self, thread, outcome):
        """End the loop with *outcome* ('met' or 'not met: why'): publish every committed iteration
        as one pull request, or fail the job when none was committed."""
        tid, series = thread["id"], thread["followups"]
        goal = self.goal(thread)
        iterations = self.store.goal_iterations(tid, series)
        for row in iterations:
            if row["outcome"] == "running":  # never launched past its prompt: it did nothing
                self.store.goal_iteration_finish(tid, series, row["seq"], "failed", detail="not finished")
        iterations = self.store.goal_iterations(tid, series)
        if not any(row["outcome"] == "committed" for row in iterations):
            self.store.set_state(tid, "failed", f"goal {outcome}; no iteration was committed",
                                 goal_outcome=outcome)
            return
        thread_repo = self.thread_repo(thread)
        settings = self._settings(thread)
        collected = (_read_regular(assumptions_path(thread_repo)) or "").strip()
        section = goals.pr_section(goal, outcome, iterations, self.store.goal_tokens_charged(tid, series))
        starts = [a["starting_sha"] for a in self.store.attempts(tid)
                  if a["series"] == series and not a["role"] and a["bead_seq"] >= 1 and a["starting_sha"]]
        if starts:
            changed = _git(thread_repo, "diff", "--name-only", starts[0], "HEAD").splitlines()
            warning = goals.check_input_warning(goal["command"], changed)
            if warning:
                section += "\n\n" + warning
        body = pr_body(thread, collected, self._steering(thread)) + "\n\n" + neutralize(section)
        summary = evidence.render(thread_repo)
        if summary:
            body += "\n\n" + summary
        _write_private(pr_body_path(thread_repo), body)
        attempt = self.store.current_attempt(tid)
        _write_private(review_input_path(thread_repo), json.dumps({
            "intent": body, "assumptions": collected,
            "summary": self._builder_summary(attempt), "verification": settings["verify_command"]}))
        self.store.update_attempt(attempt["id"], stage="committed", commit_sha=self._head(thread_repo))
        reason = "goal met" if outcome == "met" else f"goal {outcome}"
        self.store.set_state(tid, "publishing", reason, goal_outcome=outcome)

    def _plan_links(self):
        """(bead, [bead before it]) for each mirrored bead of an open direct plan that is not done yet."""
        for thread in self.store.open_direct():
            previous = None
            for bead in self.store.plan(thread["id"], thread["followups"]):
                if previous and bead["bd_id"] and bead["state"] != "done":
                    yield bead["bd_id"], [previous]
                previous = bead["bd_id"]

    def _reconcile_mirror_links(self, force=False):
        """Add the bd dependency links of plan and team beads that a failed bd dep add left out.

        The links are derived from the store, so a restart loses none. At most once a minute; a link seen in
        bd or added here is not checked again by this controller, so once all are in place it costs no bd
        call. Otherwise one bd list finds the gaps, and up to MIRROR_LINKS_PER_PASS beads are linked."""
        if self.mirror is None or not force and self.clock() < self._mirror_links_at:
            return
        self._mirror_links_at = self.clock() + 60
        wanted = {}
        for bead, deps in [*self._plan_links(), *self.team.mirror_links()]:
            unseen = [d for d in deps if (bead, d) not in self._mirror_linked]
            if unseen:
                wanted.setdefault(bead, []).extend(d for d in unseen if d not in wanted.get(bead, ()))
        if not wanted:
            return
        try:
            missing = self.mirror.missing_links(wanted)
            for bead, deps in wanted.items():
                self._mirror_linked.update((bead, d) for d in deps if d not in missing.get(bead, ()))
            for bead, deps in list(missing.items())[:MIRROR_LINKS_PER_PASS]:
                self.mirror.depend(bead, deps)
                self._mirror_linked.update((bead, d) for d in deps)
        except Exception as exc:  # noqa: BLE001 - the mirror is a view; the next pass tries again
            print(f"vapula: beads mirror link reconcile failed: {self._clean(exc)}", file=sys.stderr)

    def _close_mirrored(self, bead, reason):
        """Close the bead's bd mirror; return a note on failure, which never blocks the thread."""
        if self.mirror is None or not bead["bd_id"]:
            return ""
        try:
            self.mirror.close(bead["bd_id"], reason)
        except Exception as exc:  # noqa: BLE001 - the store is the source of truth; bd is a mirror
            return f"beads mirror failed: {self._clean(exc, 200)}"
        return ""

    def _apply_name(self, thread, trusted):
        """Rename a created repository to the agent's suggestion; return a note."""
        text = read_bookkeeping(trusted, repo_request_path(trusted), REPO_REQUEST)
        if text is None:
            return ""
        try:
            request = json.loads(text)
            name, description = request.get("name"), request.get("description")
            note = request.get("note") or ""
        except (OSError, ValueError, AttributeError):
            return ""
        repo = thread["repo"]
        org, current = repo.split("/", 1)
        notes = []
        if name and name != current:
            try:
                target = f"{org}/{name}"
                if self.git.repo_exists(target):
                    now_named = self.git.request(f"/repos/{repo}")
                    if isinstance(now_named, dict) and now_named.get("full_name") == target:
                        repo = target  # a rename whose response was lost already happened
                        self.store.set_repo(thread["id"], repo, created=True)
                    else:
                        notes.append(f"suggested name {name} already exists; kept {current}")
                else:
                    self.git.rename_repo(repo, name)
                    repo = target
                    self.store.set_repo(thread["id"], repo, created=True)
            except Exception as exc:  # noqa: BLE001 - naming never blocks the result
                notes.append(f"could not rename the repository: {self._clean(exc, 200)}")
        if description:
            try:
                self.git.set_description(repo, description)
            except Exception as exc:  # noqa: BLE001
                notes.append(f"could not set the repository description: {self._clean(exc, 200)}")
        return "; ".join(notes) if notes else note

    def _verification_reason(self, detail, settings):
        """Why verification refused a candidate, in words the agent can act on next time."""
        if any(sign in detail for sign in NO_TESTS_SIGNS):
            return (f"no tests found by `{settings['verify_command']}`: put test files in "
                    "tests/test_*.py at the repository root")
        return "verification failed: " + self._clean(detail, 300)

    def _fail_environment(self, thread, attempt, reason):
        """End a job as an environment fault rather than retrying or stalling as a code failure."""
        if self.beaded(thread) and attempt["bead_seq"] >= 1:
            reason = f"bead {attempt['bead_seq']}/{len(self.store.plan(thread['id'], thread['followups']))}: {reason}"
        self.store.update_attempt(attempt["id"], detail=reason, finished_at=attempt["finished_at"] or now())
        self.store.set_state(thread["id"], "failed", reason)

    def _fail_attempt(self, thread, attempt, reason):
        if self.goal(thread) is not None and attempt["bead_seq"] >= 1:
            # Not retried: it counts as an iteration, and the next one is told why (goals.prompt).
            n = attempt["bead_seq"]
            self.store.update_attempt(attempt["id"], detail=reason, finished_at=attempt["finished_at"] or now())
            self.store.goal_iteration_finish(thread["id"], attempt["series"], n, "failed", detail=reason)
            self.store.set_state(thread["id"], "queued", f"iteration {n} not committed: {self._clean(reason, 300)}",
                                 bead_seq=n + 1, retries_used=0)
            return
        if self.beaded(thread) and attempt["bead_seq"] >= 1:
            reason = f"bead {attempt['bead_seq']}/{len(self.store.plan(thread['id'], thread['followups']))}: {reason}"
        self.store.update_attempt(attempt["id"], detail=reason, finished_at=attempt["finished_at"] or now())
        if thread["retries_used"] < 1:
            self.store.set_state(thread["id"], "queued", f"retrying: {reason}",
                                 retries_used=thread["retries_used"] + 1)
        else:
            self.store.set_state(thread["id"], "stalled", reason)

    # awaiting-ci -> merged | done | stalled
    def _on_awaiting_ci(self, thread):
        repo, number = thread["repo"], thread["pr_number"]
        pull = self.git.pull(repo, number)
        base = thread.get("base_branch")
        if base and (pull.get("base") or {}).get("ref") != base:
            reason = f"pull request #{number} must target base branch {base!r}"
            if pull.get("merged") or pull.get("state") == "closed":
                self.store.set_state(thread["id"], "stalled", reason)
            else:
                self._wait(thread, reason)
            return
        if pull.get("merged"):
            self._merged(thread)
            return
        if pull.get("state") == "closed":
            self.store.set_state(thread["id"], "stalled", f"pull request #{number} was closed unmerged",
                                 pr_closed=True)
            return
        head = (pull.get("head") or {}).get("sha")
        if thread.get("goal_json"):
            reason = self._goal_merge_block(thread, head)
            if reason:
                self._leave_pull_to_owner(thread, pull, reason)
                return
        state = self.git.check_state(repo, head)
        if state == "red":
            self.store.set_state(thread["id"], "stalled", f"CI failed on pull request #{number}")
        elif state == "none":
            if head and not self._pr_has_ci(thread, pull, head):
                self._leave_pull_to_owner(thread, pull, "repository has no CI checks configured")
                return
            created = datetime.fromisoformat(pull["created_at"].replace("Z", "+00:00")).timestamp()
            if self.clock() - created > NO_CHECKS_SECONDS:
                self.store.set_state(thread["id"], "stalled",
                                     f"no CI checks reported on pull request #{number} after 30 minutes")
        elif state == "green":
            if self._unverified_mechanisms(thread):
                self.git.add_label(repo, number, review.OWNER_CHECK_LABEL)
                self._leave_pull_to_owner(thread, pull, "review flagged unverified mechanism(s) for owner check")
                self._unmergeable.pop(thread["id"], None)
                return
            target = {"base": base} if base else {}
            try:
                if pull.get("mergeable") is False:
                    self.git.require_merge_authority(repo, **target)
                    if self._conflict_confirmed(thread, head):
                        self._unmergeable.pop(thread["id"], None)
                        self.store.set_state(thread["id"], "stalled",
                                             f"pull request #{number} has a merge conflict with its base")
                    else:
                        self._wait(thread, "waiting for Gitea to confirm mergeability")
                    return
                self.git.merge(repo, number, head=head, **target)
            except merge.MergeDenied as exc:
                self._leave_pull_to_owner(thread, pull, exc)
            except merge.AuthorityUnreadable as exc:
                print(f"vapula: {thread['id']} pull request #{number}: merge deferred ({exc})", file=sys.stderr)
                return
            else:
                self._merged(thread)
            self._unmergeable.pop(thread["id"], None)

    def _unverified_mechanisms(self, thread):
        """Unverified-mechanism notes from the latest publication review for this thread's builder."""
        builder = self.store.current_attempt(thread["id"])
        latest = next(
            (row for row in reversed(self.store.reviews(thread["id"]))
             if row["kind"] == "publication"
             and (builder is None or row["piece_id"] == str(builder["id"]))),
            None,
        )
        return review.split_notes(latest["notes"] if latest else ())[0]

    def _goal_merge_block(self, thread, head):
        """Require the final publication review to approve the goal's current head."""
        builder = self.store.current_attempt(thread["id"])
        if builder is None:
            return "the goal's current head has no approving publication review"
        latest = next((row for row in reversed(self.store.reviews(thread["id"]))
                       if row["kind"] == "publication" and row["piece_id"] == str(builder["id"])), None)
        if latest is None:
            spent = self._goal_review_spent(thread, builder)
            if spent:
                return f"publication review was skipped because {spent}"
            return "publication review was disabled for the goal"
        if not head or latest["scope_hash"] != head or builder["commit_sha"] != head:
            return "the goal's head changed after its publication review"
        if latest["verdict"] != "approve":
            return "the goal's current head has no approving publication review"
        return ""

    def _pr_has_ci(self, thread, pull, head):
        """False when Gitea Actions is disabled or no workflow files exist on the PR's base/head."""
        base_info = pull.get("base") if isinstance(pull.get("base"), dict) else {}
        base_repo = base_info.get("repo") if isinstance(base_info.get("repo"), dict) else {}
        if base_repo.get("has_actions") is False:
            return False
        has_workflows = getattr(self.git, "has_workflows", None)
        if not callable(has_workflows):
            return True
        repo = thread["repo"]
        refs = [head]
        base_ref = base_info.get("ref")
        if isinstance(base_ref, str) and base_ref and base_ref != head:
            refs.append(base_ref)
        try:
            return any(has_workflows(repo, ref) is not False for ref in refs)
        except Exception:  # noqa: BLE001 - conservative: keep waiting on transient Gitea errors
            return True

    def _leave_pull_to_owner(self, thread, pull, reason):
        repo, number = thread["repo"], thread["pr_number"]
        fallback = (self.git.pull_url(repo, number) if hasattr(self.git, "pull_url")
                    else f"{self.git.base}/{repo}/pulls/{number}")
        url = pull.get("html_url") or thread["pr_url"] or fallback
        head = (pull.get("head") or {}).get("sha") or ""
        try:
            self.store.queue_owner_merge_pr(repo, number, url, str(reason), head=head, at=self.clock())
        except approvals.ApprovalError as exc:
            print(f"vapula: {thread['id']} pull request #{number}: owner Inbox handoff deferred ({exc})",
                  file=sys.stderr)
            self._wait(thread, f"owner Inbox handoff deferred: {exc}")
            return False
        notice = merge.owner_notice(url, reason)
        self.store.add_events(thread["id"], [{"id": f"owner-merge:{repo}:{number}",
                                             "timestamp": now(), "type": "fleet.say", "text": notice}],
                              series=thread["followups"])
        self.store.set_state(thread["id"], "done", notice, pr_url=url)
        self._drop_wip_refs(thread)
        return True

    def _conflict_confirmed(self, thread, sha):
        """Gitea reports false while it is still checking: believe it only when
        the same head is unmergeable on two checks far enough apart."""
        seen = self._unmergeable.get(thread["id"])
        if seen and seen[0] == sha:
            return self.clock() - seen[1] >= MERGEABILITY_CONFIRM_SECONDS
        self._unmergeable[thread["id"]] = (sha, self.clock())
        return False

    def _reconcile_open_pulls(self, *, force=False):
        """Refresh open pull requests on finished threads so post-completion merges/closes on Gitea are recorded."""
        if not force and self.clock() < self._pulls_sync_at:
            return
        self._pulls_sync_at = self.clock() + 60
        for row in self.store.open_pulls_for_finished_threads():
            try:
                pull = self.git.pull(row["repo"], row["pr_number"])
            except Exception as exc:  # noqa: BLE001 - transient forge errors retry on the next interval
                print(f"vapula: pull refresh {row['repo']}#{row['pr_number']} failed: {self._clean(exc)}",
                      file=sys.stderr)
                continue
            if not isinstance(pull, dict):
                continue
            if pull.get("merged") or pull.get("merged_at"):
                merged_at = str(pull.get("merged_at") or now())
                self.store.record_pull_state(row["thread_id"], row["repo"], row["pr_number"],
                                             "merged", merged_at=merged_at)
            elif pull.get("state") == "closed":
                self.store.record_pull_state(row["thread_id"], row["repo"], row["pr_number"], "closed")

    def _wake(self):
        if self.wake is not None:
            self.wake.set()

    def post_message(self, thread_id, text):
        """Store the owner's message; the engine thread delivers it.

        Store.add_team_message checks the Stop fence in the same transaction as
        the message, including when Stop races this request.
        """
        return self._post_message_locked(thread_id, text)

    def _post_message_locked(self, thread_id, text):
        thread = self.store.thread(thread_id)
        if thread is None or thread["kind"] not in ("direct", "team"):
            raise PermissionError("ticket threads are read-only; use the Gitea issue")
        if thread["kind"] == "team" and thread["state"] in TEAM_FINISHED:
            raise PermissionError("this job has finished")  # nothing would ever read it
        if thread["kind"] == "direct" and thread["released_branch"]:
            raise PermissionError(f"this chat has finished: it was released to {thread['released_branch']}")
        if thread["kind"] == "direct" and thread.get("goal_outcome"):
            raise PermissionError("this goal job's loop has ended; submit a new goal job to continue")
        if thread["kind"] == "direct" and thread["state"] == "done":
            raise PermissionError("this job has finished; its pull request awaits the owner")
        text = (text or "").strip()
        if not text or len(text) > MESSAGE_LIMIT:
            raise ValueError(f"message must be 1-{MESSAGE_LIMIT} characters")
        if thread["kind"] == "team":
            self.store.add_team_message(thread_id, text)
        else:
            self.store.add_message(thread_id, text)
        self._wake()
        return "queued"

    def retry(self, thread_id):
        """Record a retry request on a stalled/stopped chat or a team job that needs you."""
        row = self.store.thread(thread_id)
        if row and row["kind"] == "team":
            with self.lock:
                return self._retry_locked(thread_id)
        return self._retry_locked(thread_id)

    def _retry_locked(self, thread_id):
        thread = self.store.thread(thread_id)
        if thread and thread["kind"] == "team" and self.store.request_team_retry(thread_id):
            self._wake()
        elif thread and thread["kind"] == "direct" and thread["released_branch"]:
            raise ValueError(f"this chat has finished: it was released to {thread['released_branch']}")
        elif thread and thread["kind"] == "direct" and thread.get("goal_outcome") and thread["pr_number"]:
            raise ValueError("this goal job's loop has ended and opened its pull request; submit a new goal job")
        elif thread and thread["kind"] == "direct" and self.store.request_retry(thread_id, RETRY_REQUESTED):
            self._wake()

    def _settled_direct(self, thread_id):
        """A direct thread that waits on its owner (RELEASABLE) with no worker running, else ValueError."""
        thread = self.store.thread(thread_id)
        if thread is None:
            raise KeyError(thread_id)
        if thread["kind"] != "direct" or thread["state"] not in RELEASABLE:
            raise ValueError("only a paused, stalled or stopped chat can be released or handed off")
        if thread.get("project_id"):
            raise ValueError("a project's planning chat has no work to release; release or hand off the project")
        if thread["released_branch"]:
            raise ValueError(f"this chat was already released to {thread['released_branch']}")
        if self.store.live_attempts(thread_id):
            raise ValueError("a worker is still running; stop it first")
        return thread

    def release(self, thread_id):
        """End a paused, stalled or stopped chat and push its unpublished work to a plain branch.

        The branch (RELEASE_PREFIX/<thread>-<sha>) is never the PR branch and gets no pull
        request, so nothing merges it; only the repository's own CI may run on the push.
        The push runs outside the engine lock; the chat is checked again under it before it
        ends, and one that moved on meanwhile raises ValueError and keeps running (the branch
        stays). Returns the branch name. Raises ValueError when there is nothing to release;
        a failed push raises and leaves the chat as it was. Once released the chat is
        terminal for the bot: messages and retries are refused."""
        with self.lock:
            thread = self._settled_direct(thread_id)
            seen = self._release_mark(thread)
        scratch = self.workspace_root / f"{thread_id}-release-{secrets.token_hex(4)}"
        try:
            sha, sources = self._push_release(thread, scratch)
        finally:
            if scratch.exists() or scratch.is_symlink():
                _remove_tree(scratch)
        branch = release_branch(thread_id, sha)
        changed = f"the chat changed while its work was pushed to {branch}; it was not released"
        with self.lock:
            try:
                thread = self._settled_direct(thread_id)
            except ValueError:
                raise ValueError(changed) from None
            if self._release_mark(thread) != seen:
                raise ValueError(changed)
            self._drop_wip_refs(thread)
            for attempt in sources:  # nothing resumes released work: continuation_source skips these
                self.store.update_attempt(attempt["id"], status="released",
                                          detail=f"released to branch {branch}")
            self.store.add_events(thread_id, [{"id": f"released-{sha[:12]}", "timestamp": now(),
                                               "type": "fleet.say",
                                               "text": f"Released: the unpublished work is on branch {branch}."}],
                                  bead_seq=thread["bead_seq"], series=thread["followups"])
            self.store.set_state(thread_id, "stopped", f"Released to branch {branch}", resume_at="",
                                 released_branch=branch, usage_pauses=0,
                                 stop_message_id=self.store.latest_message_id(thread_id))
            self._failures.pop(thread_id, None)
            self._launch_failures.pop(thread_id, None)
            return branch

    def _release_mark(self, thread):
        """What must not change while a release pushes: the chat's state, series, bead and newest attempt."""
        attempts = self.store.attempts(thread["id"])
        return (thread["state"], thread["followups"], thread["bead_seq"], attempts[-1]["id"] if attempts else 0)

    def _push_release(self, thread, scratch):
        """Push *thread*'s newest unpublished work to its release branch: (sha, attempts it came from).

        Up to CARRY_LOOKBACK unpublished attempts of the current series (and bead), newest
        first, each by its WIP ref, its local workspace, then a continuation ancestor's WIP
        ref; then for a beaded chat the thread repository's verified beads."""
        remote = self.git.clone_url(thread["repo"])
        mine = [a for a in reversed(self.store.attempts(thread["id"]))
                if a["series"] == thread["followups"] and not a["role"]]
        bead = mine[0]["bead_seq"] if mine else 0
        unpublished = [a for a in mine if a["bead_seq"] == bead and not a["commit_sha"] and a["starting_sha"]
                       and a["status"] not in {"launch-failed", "continued", "released"}]
        if not (mine and mine[0]["commit_sha"]):  # a committed bead ends the search: its work is in the thread repo
            for work in unpublished[:CARRY_LOOKBACK]:
                pushed = self._push_attempt(thread, work, scratch, remote)
                if pushed is not None:
                    return pushed
        repo = self.thread_repo(thread)
        landed = (any(b["state"] == "done" for b in self.store.plan(thread["id"], thread["followups"]))
                  if self.beaded(thread) else
                  any(row["outcome"] == "committed"
                      for row in self.store.goal_iterations(thread["id"], thread["followups"]))
                  if thread.get("goal_json") else False)
        if landed and (repo / ".git").is_dir():
            sha = self._head(repo)
            recovery.push(repo, release_branch(thread["id"], sha), token=self.token, remote_url=remote, sha=sha)
            return sha, []
        raise ValueError("this chat has no unpublished work to release")

    def _push_attempt(self, thread, work, scratch, remote):
        """Push *work*'s saved changes to its release branch: (sha, attempts), or None when it has none."""
        if work["wip_sha"]:
            return self._push_wip(thread, work, scratch, remote), [work]
        if Path(work["workspace"]).is_dir():
            clone = (str(self.thread_repo(thread)) if self.series_repo(thread) and work["bead_seq"] >= 1 else remote)
            candidate = recovery.import_candidate(work["workspace"], scratch, clone, work["branch"],
                                                  token=self.token, starting_sha=work["starting_sha"])
            if candidate is not None and candidate.changed:
                sha = recovery.commit(candidate, f"Vapula: unpublished work of {thread['id']} "
                                                 f"(attempt {work['id']})")
                recovery.push(candidate.workspace, release_branch(thread["id"], sha), token=self.token,
                              remote_url=remote, sha=sha)
                return sha, [work]
            if scratch.exists() or scratch.is_symlink():
                _remove_tree(scratch)
        ancestor = self._paused_with_wip(work)
        if ancestor is not None and ancestor["id"] != work["id"]:
            return self._push_wip(thread, ancestor, scratch, remote), [work, ancestor]
        return None

    def _push_wip(self, thread, attempt, scratch, remote):
        """Push the commit of *attempt*'s WIP ref to its release branch; its sha."""
        sha = attempt["wip_sha"]
        branch = release_branch(thread["id"], sha)
        recovery.prepare(scratch, remote, branch, token=self.token, source=sha,
                         fetch_ref=recovery.wip_ref(thread["id"], attempt["id"]))
        recovery.push(scratch, branch, token=self.token, remote_url=remote, sha=sha)
        return sha

    def handoff(self, thread_id, contact_id):
        """Continue a paused, stalled or stopped chat on another agent, from its saved work.

        The owner's explicit choice, so a Local agent may take over a frontier chat. The new
        agent's own usage gate applies: _on_queued waits (usage-wait or held) while it is over.
        A usage-wait chat resumes from its paused attempt (WIP ref or workspace); a stalled or
        stopped one relaunches as an owner retry, which carries its unpublished work over."""
        with self.lock:
            thread = self._settled_direct(thread_id)
            contact = self.cfg.contact(contact_id) if contact_id else None
            if contact is None:
                raise ValueError(f"no agent {contact_id!r}")
            if contact.id == thread["contact"]:
                raise ValueError(f"this chat is already with {contact.name}")
            if contact.archived:
                raise ValueError(f"{contact.name} is archived")
            if "direct" not in contact.modes:
                raise ValueError(f"{contact.name} cannot take direct tasks")
            if thread["pr_number"]:
                # A relaunch would close it and start a new series from the base, not from the saved work.
                raise ValueError(f"this chat has pull request #{thread['pr_number']}; use Retry to continue it")
            before = self.cfg.contact(thread["contact"])
            self.store.add_events(thread_id, [{"id": f"handoff-{secrets.token_hex(4)}", "timestamp": now(),
                                               "type": "fleet.say",
                                               "text": f"Handed off from {before.name if before else thread['contact']} "
                                                       f"to {contact.name}; it continues from the saved work."}],
                                  bead_seq=thread["bead_seq"], series=thread["followups"])
            if thread["state"] == "usage-wait":
                self.store.set_state(thread_id, "queued", f"handed off to {contact.name}", contact=contact.id,
                                     resume_at="", usage_pauses=0, retries_used=0)
                self._launch_failures.pop(thread_id, None)
            else:
                self.store.set_state(thread_id, thread["state"], thread["reason"], contact=contact.id,
                                     usage_pauses=0)
                self._requeue_stalled(self.store.thread(thread_id), RETRY_REQUESTED)
            self._failures.pop(thread_id, None)
        self._wake()

    def stop(self, thread_id):
        """Stop a direct chat or cancel a team job without discarding its history."""
        with self.lock:
            thread = self.store.thread(thread_id)
            if thread is None:
                raise KeyError(thread_id)
            if thread["kind"] == "team":
                return self._stop_team(thread)
            if thread["kind"] != "direct":
                raise ValueError("only chats and team jobs can be stopped")
            if thread["state"] == "stopped":
                return
            if thread["state"] in FINAL:
                raise ValueError("this chat has already finished")
            for attempt in self.store.attempts(thread_id):
                if attempt["container"]:
                    if not attempt["finished_at"] and attempt["runtime"] != "opencode":
                        self._cache_final_events(thread, attempt)
                self._quiesce_attempt(attempt)
                self.verifications.abandon(attempt["workspace"] + "-controller")
                if attempt["finished_at"]:
                    continue
                self.store.update_attempt(attempt["id"], status="stopped", finished_at=now())
                try:
                    isolation.reclaim_candidate(attempt["workspace"])
                except Exception as exc:  # noqa: BLE001 - a stopped worker must not keep the chat running
                    print(f"vapula: {thread_id} workspace reclaim pending: {self._clean(exc)}", file=sys.stderr)
            if thread.get("project_id"):
                for attempt in self.store.attempts(thread_id):
                    self._drop_plan_checkout(thread, attempt)  # each turn clones afresh: nothing to keep
            self.store.set_state(thread_id, "stopped", "Stopped by owner",
                                 stop_message_id=self.store.latest_message_id(thread_id))
            self._failures.pop(thread_id, None)
            self._launch_failures.pop(thread_id, None)

    def _stop_team(self, job):
        if job["state"] in {"done", "merged", "failed"}:
            raise ValueError("this job has already finished")
        if job["state"] == "stopped":
            return
        tid = job["id"]
        # This durable fence prevents the next tick or a restart from launching
        # replacements if Docker or Gitea cleanup needs another attempt.
        if job["state"] not in {"stopping", "stopped"}:
            self.store.set_state(tid, "stopping", "Stopping by owner")
        failures = []
        for attempt in self.store.attempts(tid):
            try:
                if not attempt["finished_at"]:  # revoked first, so a failing stop leaves no working token
                    self.store.set_team_token(attempt["id"], "")
                if attempt["container"] and not attempt["finished_at"] and attempt["runtime"] != "opencode":
                    self._cache_final_events(job, attempt)
                self._quiesce_attempt(attempt)
                self.verifications.abandon(attempt["workspace"] + "-controller")
                if not attempt["finished_at"]:
                    self.store.update_attempt(attempt["id"], status="cancelled", detail="Stopped by owner",
                                              finished_at=now())
            except Exception as exc:  # noqa: BLE001 - other workers still need stopping
                failures.append(f"attempt {attempt['id']}: {self._clean(exc)}")
        failures.extend(self.team.stop_pulls(self.store.thread(tid)))
        if failures:
            raise RuntimeError("Team cleanup incomplete: " + "; ".join(failures))
        self.store.take_checkpoints(tid)
        self.store.set_state(tid, "stopped", "Stopped by owner")
        self._failures.pop(tid, None)
        self._launch_failures.pop(tid, None)

    def delete(self, thread_id):
        """Forget a finished chat, ticket thread or team job and the checkouts the controller made for it.

        Gitea repositories, branches and pull requests stay. A ticket's container and workspace
        belong to the scanner, so deleting a ticket only forgets Vapula's mirror of it."""
        with self.lock:
            thread = self.store.thread(thread_id)
            if thread is None:
                raise KeyError(thread_id)
            problem = self.store.delete_problem(thread_id)
            if problem:
                raise ValueError(problem)
            if thread["kind"] == "ticket":
                self.store.delete_thread(thread_id)
                return
            self._remove_workspaces(thread)
            self._drop_wip_refs(thread)
            if thread["kind"] == "team":
                self.team.forget(thread_id)  # before its attempts are gone: it reads their ids
            self.store.delete_thread(thread_id)
            self._failures.pop(thread_id, None)
            self._launch_failures.pop(thread_id, None)
            self._unmergeable.pop(thread_id, None)
            if thread["kind"] == "team":
                for key in [k for k in self._unmergeable if k.startswith(f"{thread_id}/")]:
                    del self._unmergeable[key]

    @classmethod
    def _retention_for(cls, thread):
        """Return the normal grace period before *thread*'s checkouts are pruned."""
        if thread.get("project_id") or thread["state"] in FINISHED_PRUNABLE:
            return FINISHED_WORKSPACE_RETENTION
        return WORKSPACE_RETENTION

    def prune_workspaces(self):
        """Remove checkouts of finished, stopped and stalled jobs after their retention window.

        Finished (done, merged, failed), stopped, and project planning chats are pruned after
        FINISHED_WORKSPACE_RETENTION (1 day) and lose every checkout; stalled direct jobs wait
        WORKSPACE_RETENTION (7 days) and keep their newest workspace so they can still be resumed.
        The thread and its history stay; only delete forgets it. Also reaps stale base-verification
        checkouts left by an interrupted controller.
        Each thread's removal holds the engine lock, so one pass removes at most
        PRUNE_PER_PASS threads' checkouts. Returns the ids whose checkouts were removed."""
        self._reap_base_checkouts()
        now_dt = datetime.fromtimestamp(self.clock(), timezone.utc)
        short_before = (now_dt - min(FINISHED_WORKSPACE_RETENTION, WORKSPACE_RETENTION)).isoformat(timespec="seconds")
        pruned = []
        for ended in self.store.ended_threads(PRUNABLE | PROJECT_PRUNABLE, short_before):
            if len(pruned) >= PRUNE_PER_PASS:
                break
            with self.lock:  # one thread at a time: the engine's tick waits for one removal at most
                thread = self.store.thread(ended["id"])
                if thread is None or not self._prunable(thread):
                    continue
                cutoff = (now_dt - self._retention_for(thread)).isoformat(timespec="seconds")
                if thread["updated_at"] >= cutoff:
                    continue
                # A planning chat waits on its project, not on a delete: only a running turn holds it.
                if (self.store.live_attempts(thread["id"]) if thread.get("project_id")
                        else self.store.delete_problem(thread["id"])):
                    continue
                try:
                    keep = self._keep_for_stalled(thread, self.store.attempts(thread["id"]))
                    if self._remove_workspaces(thread, keep=keep, prune_only=True):
                        pruned.append(thread["id"])
                except Exception as exc:  # noqa: BLE001 - try again at the next sweep
                    print(f"vapula: could not remove the checkouts of {thread['id']}: {self._clean(exc)}",
                          file=sys.stderr)
        return pruned

    def _workspace_disk_usage(self):
        """Return (used_pct, free_bytes) for workspace_root, or None if unavailable.

        Uses (total - free) / total rather than used / total so Linux ext4 root-reserved
        blocks are accounted for: non-root services fail when *free* hits zero."""
        target = self.workspace_root
        while not target.exists() and target.parent != target:
            target = target.parent
        try:
            usage_info = self.disk_usage(target)
        except OSError:
            return None
        if usage_info.total <= 0:
            return None
        used_pct = ((usage_info.total - usage_info.free) / usage_info.total) * 100.0
        return used_pct, usage_info.free

    def _keep_for_grace(self, thread, attempts):
        """Return at most the single latest workspace (or -thread repo) to keep during the grace window.

        Stalled direct jobs use _keep_for_stalled() so resume is always preserved. Finished/stopped
        direct jobs keep at most their latest -thread repo or newest worker checkout; all
        intermediate -plan, -bead*, -controller, -repair*, and review copies are pruned at once."""
        if thread["state"] == "stalled":
            return self._keep_for_stalled(thread, attempts)
        current_repo = self.thread_repo(thread)
        if current_repo.is_dir():
            return {current_repo}
        chosen = next((Path(a["workspace"]) for a in reversed(attempts)
                       if not a["role"] and Path(a["workspace"]).is_dir()), None)
        if chosen is None:
            chosen = next((Path(a["workspace"]) for a in reversed(attempts)
                           if Path(a["workspace"]).is_dir()), None)
        return {chosen} if chosen is not None else set()

    def prune_intermediate_workspaces(self):
        """Immediately prune intermediate (-plan, -bead*, -controller, -repair*, review) checkouts
        once a direct job enters done/merged/stopped/stalled/failed, keeping at most the single
        latest workspace or -thread repo during the grace window.

        Returns the thread ids whose intermediate checkouts were removed."""
        pruned = []
        for ended in self.store.ended_threads(PRUNABLE):
            if len(pruned) >= PRUNE_PER_PASS:
                break
            if ended["kind"] != "direct" or ended.get("project_id"):
                continue
            with self.lock:
                thread = self.store.thread(ended["id"])
                if thread is None or thread["kind"] != "direct" or thread.get("project_id"):
                    continue
                if thread["state"] not in PRUNABLE or self.store.delete_problem(thread["id"]):
                    continue
                try:
                    keep = self._keep_for_grace(thread, self.store.attempts(thread["id"]))
                    if self._remove_workspaces(thread, keep=keep, prune_only=True):
                        pruned.append(thread["id"])
                except Exception as exc:  # noqa: BLE001 - try again on the next sweep
                    print(f"vapula: could not prune intermediate checkouts of {thread['id']}: {self._clean(exc)}",
                          file=sys.stderr)
        return pruned

    def prune_workspaces_under_pressure(self, *, trigger_percent=WORKSPACE_DISK_PRUNE_PERCENT,
                                        target_percent=WORKSPACE_DISK_TARGET_PERCENT):
        """Prune oldest prunable checkouts ignoring grace periods when disk usage is high.

        Triggered when workspace disk usage reaches *trigger_percent*; removes oldest
        finished, stopped, planning, and stalled checkouts until usage drops below
        *target_percent* or no prunable checkouts remain. Stalled direct threads still
        preserve their newest workspace so resume is never broken.
        Returns the thread ids whose checkouts were removed."""
        usage_now = self._workspace_disk_usage()
        if usage_now is None or usage_now[0] < trigger_percent:
            return []
        self._reap_base_checkouts()
        usage_now = self._workspace_disk_usage()
        if usage_now is None or usage_now[0] < target_percent:
            return []
        pruned = []
        for ended in self.store.ended_threads(PRUNABLE | PROJECT_PRUNABLE):
            usage_now = self._workspace_disk_usage()
            if usage_now is None or usage_now[0] < target_percent:
                break
            with self.lock:
                thread = self.store.thread(ended["id"])
                if thread is None or not self._prunable(thread):
                    continue
                if (self.store.live_attempts(thread["id"]) if thread.get("project_id")
                        else self.store.delete_problem(thread["id"])):
                    continue
                try:
                    keep = self._keep_for_stalled(thread, self.store.attempts(thread["id"]))
                    if self._remove_workspaces(thread, keep=keep, prune_only=True):
                        pruned.append(thread["id"])
                except Exception as exc:  # noqa: BLE001 - try again at the next sweep
                    print(f"vapula: could not remove the checkouts of {thread['id']}: {self._clean(exc)}",
                          file=sys.stderr)
        return pruned

    def check_workspace_disk(self, threshold_percent=WORKSPACE_DISK_ALERT_PERCENT):
        """Record an alert when the workspace filesystem reaches *threshold_percent* full.

        Returns the alert message when recorded, or None when below threshold or unavailable."""
        usage_now = self._workspace_disk_usage()
        if usage_now is None:
            return None
        used_pct, free_bytes = usage_now
        if used_pct < threshold_percent:
            return None
        free_gib = free_bytes / (1024 ** 3)
        free_label = f"{free_gib:.0f}" if free_gib >= 10 else f"{free_gib:.1f}"
        message = (f"Workspace disk usage at {self.workspace_root} is {int(used_pct)}% "
                   f"({free_label} GiB free, alert threshold {threshold_percent}%)")
        print(f"vapula: {message}", file=sys.stderr)
        try:
            self.alert(message)
        except Exception as exc:  # noqa: BLE001 - alert visibility must not break the engine loop
            print(f"vapula: could not record disk alert ({self._clean(exc)})", file=sys.stderr)
        return message

    def _keep_for_stalled(self, thread, attempts):
        """Return the single newest workspace (and its side files) to keep for resuming a stalled job."""
        if thread["state"] != "stalled" or thread.get("project_id") or thread["kind"] != "direct":
            return set()
        current_repo = self.thread_repo(thread)
        current_series = [a for a in attempts if a["series"] == thread["followups"]]
        # If a beaded/goal series already landed commits in its thread repo, keep that repo:
        # it holds the committed work that is not on Gitea yet.
        if (self.series_repo(thread) and current_repo.is_dir()
                and (thread["bead_seq"] > 1 or any(a["commit_sha"] for a in current_series))):
            keep = {current_repo, assumptions_path(current_repo), pr_body_path(current_repo),
                    repo_request_path(current_repo)}
            keep.update(self.workspace_root.resolve().glob(f"{current_repo.name}.bead*.json"))
            return keep
        chosen = next((Path(a["workspace"]) for a in reversed(attempts)
                       if not a["role"] and Path(a["workspace"]).is_dir()), None)
        if chosen is None:
            chosen = next((Path(a["workspace"]) for a in reversed(attempts)
                           if Path(a["workspace"]).is_dir()), None)
        if chosen is not None:
            return {chosen, Path(f"{chosen}.claude-state"),
                    pr_body_path(chosen), repo_request_path(chosen)}
        if self.series_repo(thread) and current_repo.is_dir():
            keep = {current_repo, assumptions_path(current_repo), pr_body_path(current_repo),
                    repo_request_path(current_repo)}
            keep.update(self.workspace_root.resolve().glob(f"{current_repo.name}.bead*.json"))
            return keep
        return set()

    @staticmethod
    def _prunable(thread):
        """Finished, stopped and stalled chats/jobs; and a project's planning chat whenever it waits."""
        return (thread["state"] in PRUNABLE
                or (bool(thread.get("project_id")) and thread["state"] in PROJECT_PRUNABLE))

    def _remove_workspaces(self, thread, *, keep=None, prune_only=False):
        """Remove checkouts and side files the controller made for a chat or team job.

        *keep* is a set of paths to preserve (used when pruning stalled jobs so the newest
        workspace stays for resume). Returns whether anything was removed. Raises ValueError,
        removing nothing, while a verification still runs in one of its checkouts."""
        thread_id = thread["id"]
        root = self.workspace_root.resolve()
        paths = set()
        safe_id = bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", thread_id))
        if thread["kind"] == "team":
            # Every team checkout (lead, build, review, final review and their trusted copies)
            # is named after the job: workspace_root / f"{job id}-...".
            if not safe_id:
                raise ValueError("team job id is not a safe workspace prefix")
            paths.update(root.glob(f"{thread_id}-*"))
        elif safe_id:
            paths.update(root.glob(f"{thread_id}-release-*"))
        attempts = self.store.attempts(thread_id)
        if any(Path(a["workspace"]).parent.resolve() != root for a in attempts):
            raise ValueError("chat workspace is outside the fleet workspace")
        series = range(thread["followups"] + 1 if thread["kind"] == "direct" else 0)
        thread_repos = [root / f"{thread_id}-{n + 1}-thread" for n in series]
        checkouts = {attempt["workspace"] + "-controller" for attempt in attempts}
        checkouts.update(str(path) for path in [*paths, *thread_repos])  # bead verifications run in a thread repo
        if any(self.verifications.busy(path) for path in sorted(checkouts)):
            raise ValueError("its verification is still running; delete it when that finishes")
        for attempt in attempts:
            workdir = Path(attempt["workspace"])
            trusted = Path(str(workdir) + "-controller")
            paths.update((workdir, trusted, Path(f"{trusted}-repair-base"), Path(f"{workdir}-wip"),
                          Path(str(workdir) + ".claude-state"),
                          pr_body_path(workdir), repo_request_path(workdir),
                          pr_body_path(trusted), repo_request_path(trusted)))
        for repo in thread_repos:
            paths.update((repo, Path(str(repo) + ".tmp"), Path(f"{repo}-repair-base"),
                          assumptions_path(repo), pr_body_path(repo), repo_request_path(repo)))
            paths.update(root.glob(f"{repo.name}.bead*.json"))
            paths.update(root.glob(f"{repo.name}.review-*.json"))
            paths.update(root.glob(f"{repo.name}.worker-evidence*"))
        if keep:
            kept = {Path(p).resolve(strict=False) for p in keep}
            paths = {p for p in paths if p.resolve(strict=False) not in kept}
        existing = [p for p in sorted(paths, key=str) if p.is_symlink() or p.exists()]
        if prune_only and not existing:
            return False
        # One Docker listing, not an inspect per attempt: a long team job has a hundred
        # attempts, and inspecting each held the engine lock for about ten seconds.
        unproven = [a["container"] for a in attempts
                    if a["container"] and a["finished_at"] and not a["cleanup_done"]]
        states = isolation.container_states(unproven) if unproven else None
        for attempt in attempts:
            self._quiesce_attempt(attempt, states)
        for attempt in self.store.attempts(thread_id):
            trusted = Path(str(attempt["workspace"]) + "-controller")
            if not keep or trusted.resolve(strict=False) not in kept:
                self.verifications.forget(trusted)  # a finished run nobody will take
        found = False
        for path in existing:
            if path.is_symlink() or not path.is_dir():
                found = found or path.is_symlink() or path.exists()
                path.unlink(missing_ok=True)
            else:
                found = True
                isolation.reclaim_candidate(path)
                _remove_tree(path)
        return found

    def _requeue_stalled(self, thread, reason):
        """Requeue a stalled thread; one that already has a PR gets a fresh branch."""
        self._launch_failures.pop(thread["id"], None)  # the owner asked: launches start counting afresh
        if thread.get("goal_outcome"):
            # The loop ended: a retry only finishes publishing it; it never starts another loop.
            if thread["pr_number"]:
                self.store.set_state(thread["id"], thread["state"], "this goal job's loop has ended; "
                                     "submit a new goal job")
            else:
                self.store.set_state(thread["id"], "publishing", reason, retries_used=0)
            return
        if thread.get("goal_json"):
            attempt = self.store.current_attempt(thread["id"])
            if (attempt and attempt["bead_seq"] == thread["bead_seq"] >= 1 and not attempt["role"]
                    and (attempt["commit_sha"] or attempt["finished_at"] and attempt["status"] == "FINISHED")):
                # This iteration's worker finished: publish it, never run iteration n again.
                self.store.set_state(thread["id"], "publishing", reason, retries_used=0)
                return
        if self.beaded(thread):
            beads = self.store.plan(thread["id"], thread["followups"])
            n = thread["bead_seq"]
            if 1 <= n <= len(beads):
                self.store.set_state(thread["id"], "queued", reason, retries_used=0)
                return
            if n > len(beads) and not thread["pr_number"]:
                self.store.set_state(thread["id"], "queued", reason,
                                     followups=thread["followups"] + 1,
                                     bead_seq=0, retries_used=0,
                                     pr_number=None, pr_url=None)
                return
        # The owner asked for this attempt: it gets the automatic retry a new task gets.
        if not thread["pr_number"]:
            self.store.set_state(thread["id"], "queued", reason, retries_used=0)
            return
        try:
            self.git.close_pull(thread["repo"], thread["pr_number"],
                                f"Superseded by a new attempt in Vapula thread {thread['id']}.")
        except Exception as exc:  # noqa: BLE001 - never block the requeue
            print(f"vapula: {thread['id']} could not close pull request #{thread['pr_number']}: "
                  f"{self._clean(exc)}", file=sys.stderr)
        self.store.set_state(thread["id"], "queued", reason, followups=thread["followups"] + 1,
                             pr_number=None, pr_url=None, retries_used=0,
                             bead_seq=0 if self.beaded(thread) else thread["bead_seq"])

    def _start_follow_ups(self):
        for thread in self.store.direct_threads_in({"merged", "stalled", "stopped", "planned"}):
            if thread["released_branch"]:
                continue  # released: the owner continues it; the bot never restarts it
            if self.store.coordination_help_reservation(thread["id"]):
                continue
            if thread.get("goal_json") and (thread["state"] == "merged"
                                            or thread.get("goal_outcome") and thread["pr_number"]):
                continue  # a finished goal loop takes no follow-up or retry; a new goal job does
            pending = self.store.pending_messages(thread["id"])
            if thread["state"] == "stopped":
                pending = [message for message in pending if message["id"] > thread["stop_message_id"]]
            if not pending:
                if thread["state"] in {"stalled", "stopped"} and thread["reason"] == RETRY_REQUESTED:
                    self._requeue_stalled(thread, RETRY_REQUESTED)
                continue
            if thread["state"] == "planned":
                self.store.set_state(thread["id"], "queued", "the owner replied", followups=thread["followups"] + 1)
            elif thread["state"] == "merged":
                self.store.set_state(thread["id"], "queued", "follow-up requested",
                                     followups=thread["followups"] + 1, retries_used=0,
                                     bead_seq=0 if self.beaded(thread) else thread["bead_seq"],
                                     pr_number=None, pr_url=None)
            else:
                self._requeue_stalled(thread, "new instructions received")

    def reap_orphans(self):
        """Stop running workers whose attempt this store finished, interrupted or abandoned.

        Every name is recorded before its container can start, so a worker this
        controller lost track of is still among them. A fleet-direct container
        this store never named belongs to another controller (or predates
        recording) and is left alone: Docker is shared.
        """
        try:
            from fleet import opencode_docker
            for name in opencode_docker.reconcile_unconfirmed():
                print(f"vapula: confirmed removal of uncertain OpenCode worker {name}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001 - try again next minute
            print(f"vapula: could not reconcile uncertain OpenCode workers ({exc})", file=sys.stderr)
        from fleet import antigravity
        for name in antigravity.sweep():
            print(f"vapula: removed the Antigravity home of gone worker {name}", file=sys.stderr)
        stopped = []
        for name in sorted(isolation.running_containers("fleet-direct-") & self.store.finished_containers()):
            try:
                self._save_worker_transcript(name)
                launch.stop_and_revoke(name)
                stopped.append(name)
            except Exception as exc:  # noqa: BLE001 - try again next minute
                print(f"vapula: could not stop orphan {name} ({exc})", file=sys.stderr)
        return stopped
