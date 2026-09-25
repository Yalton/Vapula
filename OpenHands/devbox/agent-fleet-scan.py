#!/usr/bin/env python3
"""Scan the repositories a bot collaborates on and start one agent per issue.

The scan is deliberately not an agent task. Claiming issues is bookkeeping, and
giving it to a language model buys unreliability for tokens. This script does the
deterministic part -- find, claim, spawn, reap -- and the agent only does the
work it is good at, which is writing the fix.

The queue lives in Beads. Each scan projects the agent-labelled issues of every
enrolled repository into it, one way, and then claims ready work with
`bd ready --claim` -- a single transaction that applies blocker-aware semantics
and takes the claim together, so dependency ordering and the claim race are both
the queue's problem rather than this script's.

Gitea remains where humans file work and where the dependency graph is declared.
Nothing here writes scheduling state back to it. See
docs/superpowers/specs/2026-09-10-fleet-scheduling-design.md.

Run it by hand for a dry run:

    ./agent-fleet-scan.py --dry-run
"""

from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import fcntl
import json
import hashlib
import os
import re
import shutil
import signal
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fleet import beads, broker_client, isolation, merge, project, recovery, subscription, sync, usage

# Configuration comes from the environment when present, so the same script runs
# unchanged as a host systemd timer and inside an automation sandbox, where
# loopback is not Canvas and secrets arrive as environment variables.
GITEA = os.environ.get("GITEA_URL", "https://gitea.example")
CANVAS = os.environ.get("CANVAS_URL", "http://127.0.0.1:8000")
TOKEN_FILE = Path.home() / ".config" / "agent-fleet" / "gitea-token"
WORKSPACE_ROOT = Path(os.environ.get("FLEET_WORKSPACE_ROOT", "/projects"))
LABEL = "agent"
DISCOVERIES_FILE = ".fleet-discoveries.json"
# Nemotron 3.5 Lightning, ggml-org Q4_0 pulled from Hugging Face through ollama.
# Chosen on measurement, 2026-09-10: fastest of five models on the same issue
# (59s), second-lowest prompt tokens, and 524,288 tokens of fully resident
# context against 131,072 for the next best. See devhost-agents-runbook.md.
MODEL = "openai/hf.co/ggml-org/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-GGUF:Q4_0"

# The second local rung. A rung is only worth having if it fails differently, so
# this is coder-tuned rather than another general model: Nemotron's failure on
# agent-integration-lab#3 was misreading another module's load-before-mutate
# contract, which is the kind of thing a coder model is likelier to check.
# Costs GPU time, not money, so it belongs below any paid tier. `qwen3.8:27b` is
# deliberately not used: its chat template rejects the mid-conversation system
# messages OpenHands always sends, and ollama cannot override a template.
CODER_MODEL = os.environ.get("FLEET_CODER_MODEL", "openai/qwen3-coder:30b")
LLM_BASE_URL = "http://172.17.0.1:8787/v1"

# ACP adapters talk to the vendor directly unless told otherwise, which is why
# Headroom polled subscription usage zero times in this project's life. Pointing
# them here is what makes a usage figure exist at all; the docker0 address is the
# container's route to the host proxy.
HEADROOM_BASE = os.environ.get("HEADROOM_BASE_URL", "http://172.17.0.1:8787")
HEADROOM_OPENAI_BASE = os.environ.get("HEADROOM_OPENAI_BASE_URL", LLM_BASE_URL)

# One RTX 4090 runs one 30B model at a time; ollama serialises the rest. Spawning
# more than this produces a queue, not throughput. API-backed fleets can raise it.
MAX_SPAWN_PER_CYCLE = 2

# Two failed attempts is enough. A cron retrying an impossible task forever is a
# treadmill that burns a GPU.
MAX_ATTEMPTS = 2
STUCK_LABEL = "agent-stuck"

# A red build is not a reason to loop forever. Each remediation attempt leaves a
# marker comment on the pull request, and the count of those is the attempt
# count, so it survives restarts without any local state.
# One additional local-model remediation attempt is approved for the current
# CI-repair run.  Keep the cap bounded so a persistently failing PR still
# stops for a human rather than consuming the GPU indefinitely.
MAX_CI_FIXES = 3
CI_FIX_MAX_ITERATIONS = 180
CI_MARKER = "<!-- agent-ci-fix -->"

# The merge gate fails closed on "no checks", and a candidate at awaiting-ci is
# never touched by reconcile. Together those let a repository with no workflow
# park the whole fleet forever while every scan reported healthy: tetris-godot#1
# waited three days. A published candidate that still has no CI verdict after
# this long is a stuck bead, not a slow runner. The lab's CI finishes in minutes.
CI_RESULT_DEADLINE_SECONDS = 2 * 60 * 60
WORKFLOW_DIRS = (".gitea/workflows", ".github/workflows")

# These values are additive Beads metadata.  Existing beads without a phase are
# interpreted as legacy running work, so rollout never needs a queue rebuild.
PHASE_RUNNING = "running"
PHASE_CI_RUNNING = "ci-running"
PHASE_VERIFYING = "verifying"
PHASE_AWAITING_CI = "awaiting-ci"
PHASE_STUCK = "stuck"
PHASE_REPAIR_PREPARING = "repair-preparing"
PHASE_REPAIR_PREPARED = "repair-prepared"

# Beads gives each repository a small persistent memory that outlives any one
# conversation. Deliberately scoped to memory only: claiming stays in Gitea, and
# a 30B model on a 32K window cannot afford a second task system in its context.
# `bd memories` costs about 130 characters; `bd prime` costs nearer 5,000.
BEADS_ROOT = Path(os.environ.get("BEADS_ROOT", "/home/openhands/.openhands/beads"))
# Agents read memory by default and write it only when told to. The first local
# agent given a write step recorded pytest's own output as if it were the test
# command ("use \nno tests ran in 0.00s"), overwriting nothing but adding a
# plausible-looking lie that every later run would have read. A weak model writing
# memory makes every future run worse, and nobody is watching when it happens.
MEMORY_WRITES = os.environ.get("FLEET_MEMORY_WRITES", "off").lower() in ("1", "on", "true", "yes")

BD_BIN = os.environ.get(
    "BD_BIN",
    next((p for p in ("/home/openhands/.openhands/agent-tools/bd",
                      str(Path.home() / ".local/bin/bd")) if Path(p).exists()), "bd"),
)

# Which paid backend this fleet spends against: "local", "claude" or "codex".
# The local fleet has nothing to meter, so its gate is a no-op.
BACKEND = os.environ.get("FLEET_BACKEND", "local")

# Refuse to start work once this share of the subscription window is gone.
USAGE_THRESHOLD = float(os.environ.get("FLEET_USAGE_THRESHOLD", "75"))

# Headroom polls both vendors and republishes the figures here.
HEADROOM_STATS = os.environ.get("HEADROOM_STATS_URL", "http://172.17.0.1:8787/stats")

# What an unknown percentage means. Headroom has no figure until traffic has
# flowed through it, so a strict gate would never let a fleet start:
#   allow-once  spend one blind run per backend, then require a reading
#   allow       never block on a missing figure
#   block       never spend blind; the first run must be primed by hand
ON_UNKNOWN_USAGE = os.environ.get("FLEET_ON_UNKNOWN_USAGE", "allow-once")

# OAuth homes mounted into the Canvas container; scanner and ACP agents share uid.


def _default_state_dir():
    """Prefer the mounted volume when running inside the Canvas container, so
    state survives a container recreate; fall back to the host's XDG location."""
    mounted = Path("/home/openhands/.openhands")
    if mounted.is_dir():
        return mounted / "agent-fleet-state"
    return Path.home() / ".local/state/agent-fleet"


STATE_DIR = Path(os.environ.get("FLEET_STATE_DIR") or _default_state_dir())

# A scan that finds nothing still leaves a conversation behind, and at four an
# hour those bury the conversations that matter. Such a run deletes the ones
# queued by earlier idle runs and then queues itself: a run cannot delete the
# conversation it is currently executing inside, so the deletion is deferred by
# one cycle. Runs that spawned work are never queued.
PENDING_DELETE = "pending-delete.json"
SCAN_LOCK = "scanner.lock"

# Canvas materialises a fresh workspace per automation run, builds a ~500 MB
# virtualenv in it, and never removes it. At a 15-minute cron that is roughly
# 50 GB a day; it filled devhost's 93 GB disk in a day on 2026-09-10 and took
# every agent down with it. Each run prunes the runs before it.
AUTOMATION_RUNS = Path(
    os.environ.get("FLEET_AUTOMATION_RUNS")
    or "/home/openhands/.openhands/workspaces/automation-runs"
)
# The automation's own timeout is 900s, so three 15-minute slots cannot still be
# running. Keeping that many leaves the recent runs inspectable without hoarding.
KEEP_AUTOMATION_RUNS = int(os.environ.get("FLEET_KEEP_AUTOMATION_RUNS", "3"))

# A hung scan is worse than a failed one: the automation reports it running, it
# does no work, and nothing says so. Two scans blocked on a single socket for
# hours on 2026-09-12 and stopped CI remediation from ever taking its second
# attempt. A socket read timeout does not bound total request time -- a server
# that trickles bytes resets it forever -- so the whole scan gets a deadline,
# set below the cron interval so a dead scan cannot overlap the next one.
SCAN_DEADLINE_SECONDS = int(os.environ.get("FLEET_SCAN_DEADLINE", "600"))


class ScanTimeout(BaseException):
    """Raised when a scan exceeds its deadline."""


def _on_deadline(signum, frame):  # noqa: ARG001 - signal handler signature
    raise ScanTimeout(
        f"scan exceeded {SCAN_DEADLINE_SECONDS}s and was abandoned; "
        "a hung request or subprocess is the usual cause")


def phase(name):
    """Announce the phase a scan is entering.

    A hang leaves no traceback, so the last line printed is the only evidence of
    where it stopped. Unbuffered because a killed process never flushes.
    """
    print(f"[phase] {name}", flush=True)


def arm_watchdog(seconds=None):
    """Abandon the scan if it outlives its deadline.

    SIGALRM rather than a thread: the hang is inside a blocking syscall, and a
    signal interrupts that where a cooperative check would never be reached.
    """
    seconds = SCAN_DEADLINE_SECONDS if seconds is None else seconds
    try:
        signal.signal(signal.SIGALRM, _on_deadline)
        signal.alarm(seconds)
    except (AttributeError, ValueError):
        pass  # not the main thread, or a platform without SIGALRM


def _request(url, token, method="GET", payload=None, header="Authorization"):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if header == "Authorization":
        req.add_header("Authorization", f"token {token}")
    else:
        req.add_header(header, token)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = resp.read().decode()
            return json.loads(body) if body else None
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode()[:300]
        raise RuntimeError(f"{method} {url} -> {exc.code}: {detail}") from exc


def beads_workspace(repo):
    """Ensure a persistent Beads workspace for *repo* and return its path.

    It lives outside the agent's clone on purpose: every run deletes and re-clones
    its workspace, so anything stored there would be memory that forgets itself.
    """
    path = BEADS_ROOT / repo.replace("/", "-")
    if (path / ".beads").is_dir():
        return path
    try:
        path.mkdir(parents=True, exist_ok=True)
        subprocess.run([BD_BIN, "init", "--prefix", repo.split("/")[-1]],
                       cwd=path, capture_output=True, text=True, timeout=120, check=True)
        print(f"  beads: initialised memory for {repo} at {path}")
    except Exception as exc:  # noqa: BLE001 - memory is a nicety, never a blocker
        print(f"  beads: could not initialise for {repo} ({exc}); continuing without memory")
        return None
    return path


def _legacy_subscription_usage():
    """Return (percent_used, reset_iso, label) for this fleet's backend.

    A percent of None means Headroom has no figure yet, which is not the same as
    zero and must not be treated as one.
    """
    if BACKEND == "local":
        return None, None, "local backend, nothing metered"
    try:
        with urllib.request.urlopen(HEADROOM_STATS, timeout=15) as resp:
            stats = json.loads(resp.read().decode())
    except Exception as exc:  # noqa: BLE001 - a missing proxy must not crash the scan
        return None, None, f"stats unreachable: {exc}"

    latest = (stats.get("subscription_window") or {}).get("latest")
    if not latest:
        return None, None, "no usage polled yet"

    if BACKEND == "claude":
        window = latest.get("seven_day") or {}
        return window.get("utilization_pct"), window.get("resets_at"), "claude seven-day window"
    if BACKEND == "codex":
        window = ((latest.get("rate_limit") or {}).get("primary_window")) or {}
        return window.get("used_percent"), window.get("reset_at"), "codex primary window"
    return None, None, f"unknown backend {BACKEND!r}"


def _legacy_usage_gate_blocks():
    """True when this fleet should claim nothing this cycle.

    Checked before any claim, so a closed gate leaves issues untouched for the
    next cycle rather than parking them assigned but unworked.
    """
    percent, resets_at, label = subscription_usage()

    if percent is not None:
        if percent >= USAGE_THRESHOLD:
            when = f", resets {resets_at}" if resets_at else ""
            print(f"usage gate: {label} at {percent:.1f}% >= {USAGE_THRESHOLD}%{when} -- not starting work")
            return True
        print(f"usage gate: {label} at {percent:.1f}%, under {USAGE_THRESHOLD}%")
        return False

    if BACKEND == "local":
        return False

    if ON_UNKNOWN_USAGE == "allow":
        print(f"usage gate: {label}; proceeding because policy is 'allow'")
        return False
    if ON_UNKNOWN_USAGE == "block":
        print(f"usage gate: {label}; blocking because policy is 'block'")
        return True

    marker = STATE_DIR / f"blind-run-{BACKEND}"
    if marker.exists():
        print(f"usage gate: {label}; the one blind run was already spent on "
              f"{marker.read_text().strip()} -- blocking until a figure exists")
        return True
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    marker.write_text(datetime.now(timezone.utc).isoformat())
    print(f"usage gate: {label}; spending the one allowed blind run to prime the poller")
    return False


def gitea(path, token, method="GET", payload=None):
    return _request(f"{GITEA}/api/v1{path}", token, method, payload)


def ingest_discoveries(workspace, repo, token):
    """Create labeled Gitea issues from a worker's credential-free JSON file."""
    path = Path(workspace) / DISCOVERIES_FILE
    if path.is_symlink():
        # The worker owns this path; following it would let the controller
        # read an arbitrary host file into a Gitea issue.
        raise RuntimeError(f"invalid {DISCOVERIES_FILE}: symlink")
    if not path.is_file():
        return []
    try:
        # O_NOFOLLOW also refuses a link swapped in after the check above.
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), encoding="utf-8") as handle:
            if os.fstat(handle.fileno()).st_size > 32_768:
                raise RuntimeError(f"invalid {DISCOVERIES_FILE}: file too large")
            rows = json.loads(handle.read())
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"invalid {DISCOVERIES_FILE}: {exc.__class__.__name__}") from None
    if not isinstance(rows, list) or len(rows) > 20:
        raise RuntimeError(f"invalid {DISCOVERIES_FILE}: expected a list")
    normalized = []
    for row in rows:
        if set(row) - {"title", "body", "tier"} or not isinstance(row.get("title"), str):
            raise RuntimeError(f"invalid {DISCOVERIES_FILE}: invalid entry")
        title, body = row["title"].strip(), row.get("body", "")
        tier = row.get("tier", "frontier")
        if not title or len(title) > 120 or not isinstance(body, str) or len(body) > 4000 or tier not in {"local", "claude", "codex", "frontier"}:
            raise RuntimeError(f"invalid {DISCOVERIES_FILE}: invalid entry")
        normalized.append({"title": title, "body": body.strip(), "tier": tier})
    labels = {label.get("name"): label.get("id") for label in (gitea(f"/repos/{repo}/labels?limit=100", token) or [])}
    existing = []
    # A controller retry after an ambiguous issue POST is safe only if it sees
    # every earlier marker, not merely the first page of an active repository.
    for page in range(1, 101):
        found = gitea(f"/repos/{repo}/issues?state=open&labels={LABEL}&limit=50&page={page}", token) or []
        existing.extend(found)
        if len(found) < 50:
            break
    else:
        raise RuntimeError(f"{repo} discovery lookup exceeded 100 pages")
    created = []
    for row in normalized:
        tier = row["tier"]
        ids = [labels.get(LABEL), labels.get(f"tier:{tier}")]
        if not all(ids):
            raise RuntimeError(f"{repo} is missing discovery labels")
        marker = "<!-- fleet-discovery:" + hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest() + " -->"
        if any(marker in (issue.get("body") or "") for issue in existing):
            continue
        issue = gitea(f"/repos/{repo}/issues", token, "POST", {"title": row["title"], "body": row["body"] + "\n\n" + marker, "labels": ids})
        created.append(issue)
        # Duplicate rows in one worker file must not become duplicate issues.
        existing.append({"body": row["body"] + "\n\n" + marker})
    path.unlink()
    return created


def canvas(path, key, method="GET", payload=None):
    return _request(f"{CANVAS}{path}", key, method, payload, header="X-Session-API-Key")


def run_conversation(conversation, key):
    """Start a registered conversation; Canvas 409 means replay already won."""
    try:
        canvas(f"/api/conversations/{conversation}/run", key, "POST")
    except RuntimeError as exc:
        if "-> 409:" not in str(exc):
            raise


def canvas_key():
    """The Canvas API key: from the environment inside an automation sandbox,
    otherwise read from the container's key file, which is mode 0600."""
    from_env = os.environ.get("CANVAS_API_KEY")
    if from_env:
        return from_env.strip()
    out = subprocess.run(
        ["sudo", "-n", "cat", str(Path.home() / ".openhands/agent-canvas/api-key.txt")],
        capture_output=True, text=True, check=True,
    )
    return out.stdout.strip()


def own_conversation_id(key):
    """The conversation this scan is running inside, or None on the host.

    An automation run works in `.../workspaces/automation-runs/<run_id>`, so the
    run id is recoverable from the working directory and identifies the matching
    conversation.
    """
    marker = "automation-runs/"
    cwd = str(Path.cwd())
    if marker not in cwd:
        return None
    run_id = cwd.split(marker, 1)[1].split("/", 1)[0]
    try:
        found = canvas("/api/conversations/search?limit=50", key)
    except Exception:  # noqa: BLE001 - cleanup must never break a scan
        return None
    for conv in found.get("items", []):
        if run_id in str((conv.get("workspace") or {}).get("working_dir", "")):
            return conv["id"]
    return None


def drain_pending_deletions(key):
    """Delete the conversations earlier idle runs queued, then clear the queue."""
    queue_file = STATE_DIR / PENDING_DELETE
    if not queue_file.exists():
        return
    try:
        queued = json.loads(queue_file.read_text())
    except (ValueError, OSError):
        queue_file.unlink(missing_ok=True)
        return
    removed = 0
    for conversation_id in queued:
        try:
            canvas(f"/api/conversations/{conversation_id}", key, "DELETE")
            removed += 1
        except Exception:  # noqa: BLE001 - already gone, or gone later; never fatal
            pass
    queue_file.unlink(missing_ok=True)
    if removed:
        print(f"cleanup: removed {removed} idle scan conversation(s)")


def queue_self_for_deletion(key):
    """Queue this run's own conversation for removal on the next cycle."""
    conversation_id = own_conversation_id(key)
    if not conversation_id:
        return
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    queue_file = STATE_DIR / PENDING_DELETE
    try:
        queued = json.loads(queue_file.read_text()) if queue_file.exists() else []
    except (ValueError, OSError):
        queued = []
    if conversation_id not in queued:
        queued.append(conversation_id)
    queue_file.write_text(json.dumps(queued))
    print("cleanup: found no work, queued this conversation for removal")


def bot_login(token):
    return gitea("/user", token)["login"]


def repo_url(repo):
    host = GITEA.split("//", 1)[1]
    return f"https://{host}/{repo}.git"


def prepare_worker_workspace(workdir, repo, branch, bot, token, base=None):
    """Only the controller handles clone credentials; agents get a scrubbed repo."""
    return recovery.prepare(workdir, repo_url(repo), branch, token=token, source=base)


def tracked_repos(token):
    """Every repository the bot collaborates on. Access *is* the fleet's repo set:
    add the bot to a repo and it is tracked; remove it and it is not."""
    repos, page = [], 1
    while True:
        batch = gitea(f"/user/repos?limit=50&page={page}", token)
        if not batch:
            break
        repos.extend(r["full_name"] for r in batch)
        if len(batch) < 50:
            break
        page += 1
    return repos


def normalized_terms(text):
    """Canonical words plus adjacent pairs, shared by task and module tags."""
    words = [word.strip("._") for word in re.findall(r"[a-z0-9][a-z0-9.+_-]*", (
        text or "").lower())]
    return set(words) | {f"{first}-{second}" for first, second in zip(words, words[1:])}


def task_terms(issue):
    """Normalized task words used to select explicitly opted-in modules."""
    return normalized_terms(f"{issue.get('title', '')} {issue.get('body', '')}")


def canonical_module_tag(tag):
    """One full comparison term for a declared tag, never one component."""
    return "-".join(word.strip("._") for word in re.findall(
        r"[a-z0-9][a-z0-9.+_-]*", tag.lower()))


def reusable_modules(repo, issue, token):
    """Find opted-in Gitea modules relevant to one task.

    A repository is never a reference merely because the bot can see it: its
    own versioned .fleet.json must supply module_tags. This lets an owner add
    a catalog repository by granting the bot access and declaring its tags,
    without a central allow-list or worker credentials.
    """
    terms, matches = task_terms(issue), []
    for candidate_repo in tracked_repos(token):
        if candidate_repo == repo:
            continue
        settings = project_settings(candidate_repo, token)
        tags = settings.get("module_tags", [])
        matched = sorted(tag for tag in tags if canonical_module_tag(tag) in terms)
        if matched:
            matches.append({"repo": candidate_repo, "tags": matched,
                            "summary": str(settings.get("module_summary") or "")})
    return matches


def module_workdir(repo, number, source_repo):
    return (WORKSPACE_ROOT / f"{repo.replace('/', '-')}-issue-{number}-references"
            / source_repo.replace("/", "-"))


def prepare_module_references(repo, number, modules, token):
    """Materialize task-specific clean reference checkouts under /projects."""
    prepared = []
    for module in modules:
        source_repo = module["repo"]
        default_branch = gitea(f"/repos/{source_repo}", token)["default_branch"]
        workdir = module_workdir(repo, number, source_repo)
        recovery.prepare(workdir, repo_url(source_repo), default_branch, token=token)
        recovery.make_read_only(workdir)
        prepared.append({**module, "workdir": str(workdir)})
    return prepared


def module_prompt(modules):
    if not modules:
        return ""
    references = "\n".join(
        f"- {module['repo']} at {module['workdir']} (matched: {', '.join(module['tags'])})"
        + (f": {module['summary']}" if module['summary'] else "")
        for module in modules)
    return ("\nReference modules selected by the controller (read only):\n"
            f"{references}\nInspect these before reusing them. Do not modify them or their remotes.\n")


def repo_has_label(repo, token):
    """Whether *repo* defines the fleet label at all.

    This check exists because Gitea's `?labels=` filter silently ignores a label
    the repository does not define and returns **every** open issue. Trusting it
    on a repo without the label opts that entire repo into autonomous work. That
    happened once, on a real project, and was caught only by a dry run.
    """
    labels = gitea(f"/repos/{repo}/labels?limit=100", token) or []
    return any(l.get("name") == LABEL for l in labels)


def open_issues(repo, token):
    """Open issues carrying the fleet label.

    Filtered twice on purpose: the repository must define the label, and each
    issue must actually carry it. The server-side filter is treated as an
    optimisation, never as the guarantee. Pull requests share the issue endpoint
    in Gitea, so they are excluded by the absence of `pull_request`.
    """
    if not repo_has_label(repo, token):
        return []
    issues = gitea(f"/repos/{repo}/issues?state=open&labels={LABEL}&limit=50", token) or []
    return [
        i for i in issues
        if not i.get("pull_request")
        and any(l.get("name") == LABEL for l in (i.get("labels") or []))
    ]


def has_open_pr(repo, number, token):
    """Whether an open pull request already covers this issue.

    The match must respect digit boundaries. A plain substring test for "#5"
    also matches "#58", so a pull request closing issue 58 would make issue 5
    look claimed and it would never be worked.
    """
    prs = gitea(f"/repos/{repo}/pulls?state=open&limit=50", token) or []
    in_body = re.compile(rf"#{number}(?!\d)")
    in_ref = re.compile(rf"issue-{number}(?!\d)")
    return any(
        in_body.search(p.get("body") or "") or in_ref.search(p.get("head", {}).get("ref", "") or "")
        for p in prs
    )



def open_review_pull(repo, branch, token):
    """Open a single integration-to-default pull request for a human to review.

    Opened, never merged. This is the one place a person is required, and it is
    one review of the whole chain rather than one per issue.
    """
    default = gitea(f"/repos/{repo}", token)["default_branch"]
    for pull in gitea(f"/repos/{repo}/pulls?state=open&limit=50", token) or []:
        if ((pull.get("head") or {}).get("ref") == branch
                and (pull.get("base") or {}).get("ref") == default):
            return None  # already waiting on a human
    comparison = gitea(f"/repos/{repo}/compare/{default}...{branch}", token) or {}
    if not comparison.get("total_commits"):
        return None  # nothing to review
    created = gitea(f"/repos/{repo}/pulls", token, "POST", {
        "title": f"Integrate agent work into {default}",
        "body": f"Automated: every agent issue in this project is complete.\n\n"
                f"{comparison['total_commits']} commit(s) on `{branch}`. "
                f"Review and merge when satisfied. Nothing merges this automatically.",
        "head": branch,
        "base": default,
    })
    print(f"  {repo}: opened review pull request !{created['number']}")
    return created["number"]


MAX_ATTEMPTS_PER_TIER = 2
PHASE_RETRY_PENDING = "retry-pending"


def attempts_key(tier):
    """Metadata key holding a tier's attempt count.

    bd validates metadata keys against [a-zA-Z_][a-zA-Z0-9_.]*, so a tier name
    with a hyphen cannot be used raw. Passing `attempts_local-coder` made every
    reconcile raise, and because the failure only retained the claim, the bead
    sat in_progress for seven hours and blocked everything behind it. The label
    keeps the readable hyphen; only the storage key is sanitised.
    """
    return "attempts_" + tier.replace("-", "_")


def current_tier(bead):
    for label in bead.get("labels") or []:
        if label.startswith("tier:"):
            return label.split(":", 1)[1]
    return "local"


def next_tier(current, ladder):
    """The tier above *current*, or None at the top. An unrecognised tier starts
    at the bottom rather than escalating straight to the most expensive one."""
    if current not in ladder:
        return None if current in tuple(usage.PROVIDERS) + ("frontier",) else ladder[0]
    position = ladder.index(current)
    return ladder[position + 1] if position + 1 < len(ladder) else None


def escalate(bead, settings, token):
    """Move a repeatedly failing bead up its ladder, or stop and ask for a human.

    Attempts are counted per tier, so a model that cannot do the work is
    replaced rather than retried. Failure is the signal; nothing here predicts
    difficulty from the issue text.
    """
    tier = current_tier(bead)
    metadata = bead.get("metadata") or {}
    attempts = int(metadata.get(attempts_key(tier)) or 0)
    if attempts < MAX_ATTEMPTS_PER_TIER:
        return
    ladder = settings["ladder"]
    repo, number = metadata.get("repo"), metadata.get("issue")
    promoted = next_tier(tier, ladder)
    if promoted is None:
        # Keep the tier it died at: "stuck" alone loses the one fact that
        # explains why, and a re-read would treat it as an untried local issue.
        beads.set_labels(bead["id"], [f"tier:{tier}", STUCK_LABEL])
        gitea(f"/repos/{repo}/issues/{number}/comments", token, "POST",
              {"body": f"Failed {attempts} times at tier `{tier}`, the top of the "
                       f"ladder. Stopping and leaving this for a human."})
        print(f"  {repo}#{number}: stuck at the top of the ladder")
        return
    beads.set_labels(bead["id"], [f"tier:{promoted}"])
    gitea(f"/repos/{repo}/issues/{number}/comments", token, "POST",
          {"body": f"Failed {attempts} times at tier `{tier}`; escalating to "
                   f"`{promoted}`."})
    print(f"  {repo}#{number}: escalated {tier} -> {promoted}")


def requeue_unchanged_normal_worker(bead, token):
    """Finish a durable retry transition for an unchanged normal worker."""
    metadata = bead.get("metadata") or {}
    conversation = metadata.get("conversation_id")
    if not conversation:
        return False
    tier = current_tier(bead)
    attempts = int(metadata.get(attempts_key(tier)) or 0)
    if metadata.get("terminal_retry_for") != conversation:
        attempts += 1
        # Counter and marker are one durable write, before effects that could
        # be interrupted. A later scan resumes without repolling the removed
        # container or double-counting this conversation.
        beads.set_metadata(bead["id"], phase=PHASE_RETRY_PENDING,
                           terminal_retry_for=conversation,
                           **{attempts_key(tier): attempts})
    resumed = {**bead, "metadata": {**metadata, "phase": PHASE_RETRY_PENDING,
               "terminal_retry_for": conversation, attempts_key(tier): attempts}}
    escalate(resumed, project_settings(metadata["repo"], token), token)
    beads.reopen(bead["id"])
    print(f" {metadata['repo']}#{metadata['issue']}: unchanged worker returned queue "
          f"(attempt {attempts} {tier})")
    return True


ISSUE_REF = re.compile(r"#(\d+)(?!\d)")


def merge_ready_pulls(repo, branch, bot, token):
    """Merge the bot's green pull requests into *branch* and close their beads.

    The scheduler merges rather than the agent: it is a single process, so there
    is no merge race to serialise, and no agent needs merge rights anywhere.
    Merging is what closes the bead, and closing the bead is what unblocks the
    dependent issue, so this is the step that makes a chain run unattended.
    """
    merged = 0
    index = beads.index_by_external_ref()
    for pull in gitea(f"/repos/{repo}/pulls?state=open&limit=50", token) or []:
        if (pull.get("user") or {}).get("login") != bot:
            continue
        if (pull.get("base") or {}).get("ref") != branch:
            continue  # never the default branch
        sha = (pull.get("head") or {}).get("sha")
        status = gitea(f"/repos/{repo}/commits/{sha}/status", token) or {}
        state = merge.check_state(status.get("statuses") or [])
        if state != "green":
            print(f"  {repo}!{pull['number']}: checks {state}; not merging")
            found = ISSUE_REF.search(pull.get("body") or "")
            bead = index.get(f"gitea-{repo}#{int(found.group(1))}") if found else None
            reason = ci_wait_stuck_reason(bead, pull, state, token) if bead else None
            if reason:
                mark_ci_wait_stuck(bead, token, reason)
            continue
        if pull.get("mergeable") is False:
            found = ISSUE_REF.search(pull.get("body") or "")
            bead = index.get(f"gitea-{repo}#{int(found.group(1))}") if found else None
            handle_unmergeable_pull(repo, pull, bead, token)
            continue
        try:
            gitea(f"/repos/{repo}/pulls/{pull['number']}/merge", token, "POST",
                  {"Do": "merge"})
        except RuntimeError as exc:
            print(f"  {repo}!{pull['number']}: merge deferred ({exc})")
            continue
        merged += 1
        print(f"  {repo}!{pull['number']}: green, merged into {branch}")

        found = ISSUE_REF.search(pull.get("body") or "")
        if not found:
            continue
        bead = index.get(f"gitea-{repo}#{int(found.group(1))}")
        if bead and bead.get("status") != "closed":
            beads.close(bead["id"])
            print(f"    closed {bead['id']}; dependents unblock on the next scan")
    return merged


def handle_unmergeable_pull(repo, pull, bead, token):
    """Stop retrying a green pull request that conflicts with its base.

    Gitea answers such a merge with 405 "Please try again later" forever.
    A pull whose issue and bead are already closed is an orphan and is closed.
    A live candidate is marked stuck only after the same head conflicts on two
    scans, because Gitea also reports a pull as unmergeable while it is still
    checking it.
    """
    number, sha = pull["number"], (pull.get("head") or {}).get("sha")
    issue = pull_issue_number(pull)
    if issue is not None and (bead is None or bead.get("status") == "closed"):
        if (gitea(f"/repos/{repo}/issues/{issue}", token) or {}).get("state") == "closed":
            gitea(f"/repos/{repo}/issues/{number}/comments", token, "POST", {
                "body": f"Closing: this pull request conflicts with its base branch and "
                        f"issue #{issue} is already closed, so it can never be merged."})
            gitea(f"/repos/{repo}/pulls/{number}", token, "PATCH", {"state": "closed"})
            print(f"  {repo}!{number}: conflicts and #{issue} is closed; closed orphan pull request")
            return
    metadata = (bead or {}).get("metadata") or {}
    if not bead or bead.get("status") != "in_progress" or metadata.get("phase") != PHASE_AWAITING_CI:
        print(f"  {repo}!{number}: conflicts with its base; not merging")
        return
    if metadata.get("merge_conflict_sha") != sha:
        beads.set_metadata(bead["id"], merge_conflict_sha=sha)
        print(f"  {repo}!{number}: conflicts with its base; rechecking next scan")
        return
    reason = f"pull request #{number} conflicts with {(pull.get('base') or {}).get('ref')}"
    beads.set_labels(bead["id"], [f"tier:{current_tier(bead)}", STUCK_LABEL])
    set_phase(bead, PHASE_STUCK, stuck_reason=reason, publication_state="merge-conflict")
    gitea(f"/repos/{metadata['repo']}/issues/{metadata['issue']}/comments", token, "POST", {
        "body": f"Merging stopped: {reason}. Resolve the conflict on the branch, "
                f"then remove the `{STUCK_LABEL}` label from the bead to resume."})
    print(f"  {metadata['repo']}#{metadata['issue']}: merge conflict stuck ({reason})")


def reconcile_merged_pulls(repo, branch, bot, token):
    """Close beads after an interrupted merge/close sequence.

    Gitea's merge is authoritative.  Replaying this on each scan repairs the
    only crash window between a successful merge request and Beads closure.
    """
    index = beads.index_by_external_ref()
    for pull in gitea(f"/repos/{repo}/pulls?state=closed&limit=50", token) or []:
        if (pull.get("user") or {}).get("login") != bot:
            continue
        if (pull.get("base") or {}).get("ref") != branch:
            continue
        if not (pull.get("merged") or pull.get("has_merged")):
            continue
        merge_sha = pull.get("merge_commit_sha")
        # A reset may leave historical closed PRs in Gitea while a new Bead has
        # the same issue reference.  Only a merge reachable from *current*
        # integration proves that this Bead was actually completed.
        if not merge_sha or not recovery.is_ancestor(repo_url(repo), merge_sha, branch, token=token):
            continue
        found = ISSUE_REF.search(pull.get("body") or "")
        bead = index.get(f"gitea-{repo}#{int(found.group(1))}") if found else None
        if bead and bead.get("status") != "closed":
            beads.close(bead["id"])
            print(f"  {repo}!{pull['number']}: prior merge reconciled; closed {bead['id']}")


def fetch_file(repo, path, token):
    """A file's contents from the repository's default branch, or None."""
    try:
        found = gitea(f"/repos/{repo}/contents/{path}", token)
    except Exception:  # noqa: BLE001 - absent is the common case, not an error
        return None
    if not found or found.get("encoding") != "base64":
        return None
    return base64.b64decode(found["content"]).decode()


def project_settings(repo, token):
    """Configuration for *repo*, read from its own .fleet.json."""
    return project.config(repo, lambda path: fetch_file(repo, path, token))


def ensure_integration_branch(repo, branch, token):
    """Create the integration branch from the default branch if it is missing.

    Agents merge nothing and push only their own branches; this is the one
    branch the scheduler creates, and it is never the default branch.
    """
    try:
        gitea(f"/repos/{repo}/branches/{branch}", token)
        return
    except Exception:  # noqa: BLE001 - absent branch is a 404
        pass
    default = gitea(f"/repos/{repo}", token)["default_branch"]
    gitea(f"/repos/{repo}/branches", token, "POST",
          {"new_branch_name": branch, "old_branch_name": default})
    print(f"  {repo}: created {branch} from {default}")


TIER_LABELS = {"tier:claude": "d97706", "tier:codex": "0ea5e9", "tier:frontier": "7c3aed"}


def ensure_tier_labels(repo, token):
    """Create missing hand-selectable tier labels and return their count."""
    existing = {label.get("name") for label in gitea(f"/repos/{repo}/labels?limit=100", token) or []}
    created = 0
    for name, color in TIER_LABELS.items():
        if name not in existing:
            gitea(f"/repos/{repo}/labels", token, "POST", {"name": name, "color": color,
                  "description": f"Run this issue on the {name.split(':', 1)[1]} tier"})
            created += 1
    if created:
        print(f"  {repo}: created {created} tier label(s)")
    return created


def sync_all(repos, token):
    """Project every enrolled repository's agent issues into Beads.

    The index is read once per scan rather than once per repository: it is a
    single bd invocation covering every project, and reading it repeatedly would
    let one repository's sync see a stale view of another's.
    """
    existing = beads.index_by_external_ref()
    ids = {}
    for repo in repos:
        ids.update(sync.sync_repo(
            repo,
            open_issues(repo, token),
            lambda number, r=repo: blockers(r, number, token),
            existing,
            default_tier=project_settings(repo, token)["tier"],
        ))
    return ids


FLEET_ACTOR = os.environ.get("FLEET_ACTOR", "local-fleet")

TERMINAL_STATUSES = {"FINISHED", "STOPPED", "PAUSED", "ERROR", "FAILED"}
ISOLATED_WORKDIR = "/workspace"


def isolated_worker_payload(prompt, tier, used, max_iterations):
    """Build the request accepted by a disposable worker.

    Claude and Codex workers hold no credential: start_isolated gives them a
    broker grant instead. ``frontier`` must be resolved to a provider first.
    """
    if tier == "frontier":
        raise RuntimeError("tier:frontier must be resolved to a provider before launch")
    return {
        "max_iterations": max_iterations,
        "agent_settings": agent_settings(tier, used),
        "initial_message": {"role": "user", "content": [{"type": "text", "text": prompt}], "run": False},
    }


def start_isolated(workdir, prompt, tier, used, max_iterations, settings, on_launch=None,
                   on_worker=None):
    """Launch one worker, minting a broker grant first for subscription tiers.

    No grant, no launch: a broker that is down or logged out fails the frontier
    attempt closed. A failed launch revokes its grant immediately.

    *on_launch* runs once the grant exists and just before the worker starts,
    so durable bookkeeping (an attempt counter, a crash-window phase) is never
    spent on a launch the broker refused.

    *on_worker* receives a subscription worker's container name just before
    *on_launch*, so a crash after `docker run` still leaves the name of the
    container holding the grant on record for recovery to stop and revoke.
    """
    body = isolated_worker_payload(prompt, tier, used, max_iterations)
    if tier not in usage.PROVIDERS:
        if on_launch:
            on_launch()
        return isolation.start_worker(workdir, body)
    name = isolation.new_worker_name()
    token = broker_client.register(name, tier, settings["broker_budget"],
                                   settings["broker_deadline_seconds"])
    try:
        if on_worker:
            on_worker(name)
        if on_launch:
            on_launch()
        return isolation.start_worker(workdir, body, name=name,
                                      env=broker_client.worker_env(tier, token))
    except BaseException as exc:
        try:
            broker_client.revoke(name)
        except (broker_client.BrokerUnavailable, RuntimeError):
            pass
        # A failed `docker run` renders its argv, which carries the token.
        if token in str(exc):
            raise RuntimeError(str(exc).replace(token, "[redacted]")) from None
        raise


def one_line(exc, token):
    """A launch failure as one printable line, with the Gitea token removed."""
    text = str(exc).replace(token, "[redacted]") if token else str(exc)
    return (text.splitlines() or [exc.__class__.__name__])[0]


def launched_container(name):
    """A handle to a container known only by name: enough to stop and revoke it."""
    return isolation.Worker(name, "", "", "")


def stop_and_revoke(bead, worker):
    """Stop a worker and end its broker grant, recording what it spent."""
    isolation.stop_worker(worker.container)
    try:
        spent = broker_client.revoke(worker.container)
    except (broker_client.BrokerUnavailable, RuntimeError) as exc:
        # A down broker holds no grants; its usage record stays on disk.
        print(f"  broker: could not revoke {worker.container} ({exc})", file=sys.stderr)
        return
    if bead is not None and spent and spent.get("requests"):
        beads.set_metadata(bead["id"], broker_usage=spent)


def reap_orphan_workers(dry_run=False):
    """Stop and revoke every running worker that no in_progress bead owns.

    reconcile and CI recovery only look at in_progress beads, so a bead closed
    while its worker runs (issue closed, agent label removed, a green merge
    during a CI fix) would otherwise leave that container running on a live
    grant until its deadline. A container whose bead is known has its usage
    recorded there and its worker_container cleared so it is never revisited.
    """
    running = isolation.running_workers()
    if not running:
        return
    try:
        all_beads = beads.list_all()
    except Exception as exc:  # noqa: BLE001 - ownership unknown: stop nothing
        print(f"  could not list beads to find orphan workers ({exc})", file=sys.stderr)
        return
    owned, former = set(), {}
    for bead in all_beads:
        name = (bead.get("metadata") or {}).get("worker_container")
        if not name:
            continue
        if bead.get("status") == "in_progress":
            owned.add(name)
        else:
            former.setdefault(name, bead)
    for name in sorted(running - owned):
        bead = former.get(name)
        owner = f"bead {bead['id']} ({bead.get('status')})" if bead else "no bead"
        if dry_run:
            print(f"  would stop orphan worker {name}: {owner}")
            continue
        try:
            stop_and_revoke(bead, launched_container(name))
            if bead is not None:
                beads.set_metadata(bead["id"], worker_container="")
            print(f"  stopped orphan worker {name}: {owner}")
        except ScanTimeout:
            raise
        except Exception as exc:  # noqa: BLE001 - one worker must not abort the scan
            print(f"  could not stop orphan worker {name} ({exc})", file=sys.stderr)


def reconcile(token, key):
    """Hand back beads whose worker died without producing a pull request.

    Canvas reports execution_status in lowercase, so it is upper-cased before
    comparison. Comparing it raw is why the previous reconciler never released
    anything while its tests passed.
    """
    for bead in beads.list_all():
        if bead.get("status") != "in_progress":
            continue
        metadata = bead.get("metadata") or {}
        if metadata.get("phase") == PHASE_RETRY_PENDING:
            requeue_unchanged_normal_worker(bead, token)
            continue
        repo, number = metadata.get("repo"), metadata.get("issue")
        conversation = metadata.get("conversation_id")
        if metadata.get("phase") == "preparing" and not conversation:
            # The launch may have got as far as `docker run`: that container
            # holds a live grant and would duplicate the reopened work.
            if metadata.get("worker_container"):
                stop_and_revoke(bead, launched_container(metadata["worker_container"]))
            beads.reopen(bead["id"])
            beads.set_metadata(bead["id"], phase="interrupted-launch")
            print(f"  {repo}#{number}: interrupted pre-start launch; bead reopened")
            continue
        if not (repo and number and conversation):
            continue
        try:
            # Controller-owned finalization runs before the legacy reopen path.
            # A terminal worker is allowed to leave a passing, uncommitted
            # candidate, so no PR is not evidence that it failed.
            if finalize_terminal_candidate(bead, token, key):
                continue
            if has_open_pr(repo, number, token):
                continue
            worker = isolation.from_metadata(metadata, "conversation_id")
            if not worker:
                print(f"  {repo}#{number}: legacy worker has no isolated lifecycle metadata; claim retained",
                      file=sys.stderr)
                continue
            status = isolation.terminal_status(worker)
            if not status:
                continue  # running, or ambiguous: never duplicate work
            stop_and_revoke(bead, worker)
            tier = current_tier(bead)
            attempts = int((bead.get("metadata") or {}).get(attempts_key(tier)) or 0) + 1
            beads.set_metadata(bead["id"], **{attempts_key(tier): attempts})
            beads.reopen(bead["id"])
            gitea(f"/repos/{repo}/issues/{number}/comments", token, "POST",
                  {"body": "Worker ended without a pull request; returned to the queue."})
            print(f"  {repo}#{number}: worker {status}; bead reopened (attempt {attempts} at {tier})")
            # A model that has failed twice will fail again. Move the work up the
            # ladder rather than letting one hard issue stall the whole chain.
            escalate({**bead, "metadata": {**(bead.get("metadata") or {}),
                                           attempts_key(tier): attempts}},
                     project_settings(repo, token), token)
        except ScanTimeout:
            raise
        except Exception as exc:  # noqa: BLE001 - one bad bead must not abort the scan
            print(f"could not reconcile {bead['id']} ({exc}); claim retained", file=sys.stderr)


def dispatch(token, key, bot, max_spawn, dry_run, used=None):
    """Claim ready beads and start a worker for each.

    bd applies blocker-aware semantics inside the claim, so an issue whose
    prerequisite is still open is never returned and dependency ordering needs no
    code here. A claim that cannot be turned into a running worker is handed back
    immediately rather than left in_progress with nothing working it.
    """
    if dry_run:
        # Read-only: claiming here would leave beads in_progress with no worker
        # behind them, which is the opposite of what a dry run is for.
        candidates = beads.ready()[:max_spawn]
        for bead in candidates:
            metadata = bead.get("metadata") or {}
            print(f"  {metadata.get('repo')}#{metadata.get('issue')}: would spawn")
        return len(candidates)

    # Capacity is decided before claiming, never after: an issue whose tier has
    # no window left is simply not claimable this scan, so there is no claim to
    # unwind and it becomes claimable again when the window resets.
    used = provider_usage() if used is None else used
    # A stuck bead has failed at every tier its project allows. Re-claiming it
    # is a treadmill that burns a GPU and never finishes, so it leaves the queue
    # until a human intervenes.
    exclude = usage.unavailable_tiers(used) + [STUCK_LABEL]
    if exclude:
        print(f"  no capacity for {', '.join(exclude)}; excluded from this scan")

    # Fail-open: this precheck only saves GPU time, while the awaiting-ci
    # watchdog in the merge phase is the guarantee. A broken precheck must not
    # itself become the thing that idles the fleet.
    try:
        refuse_unmergeable_work(token, exclude)
    except Exception as exc:  # noqa: BLE001 - reported, dispatch continues
        print(f"  CI precheck skipped ({exc})", file=sys.stderr)

    spawned = 0
    while spawned < max_spawn:
        bead = beads.ready_claim(actor=FLEET_ACTOR, exclude_labels=exclude)
        if not bead:
            # "spawned 0" reads the same whether the queue is empty or every
            # ready bead is refused by the claim. Say which: a stale assignee
            # makes `ready` list work that `ready --claim` will never hand out,
            # and that looked exactly like an idle fleet for 35 minutes.
            try:
                for stuck in beads.ready(exclude_labels=exclude):
                    print(f"  {stuck.get('external_ref') or stuck.get('id')}: ready but not "
                          f"claimable (assignee {stuck.get('assignee') or 'none'})")
            except Exception:  # noqa: BLE001 - a diagnostic must not break dispatch
                pass
            break
        repo = bead["metadata"]["repo"]
        number = bead["metadata"]["issue"]
        try:
            beads.set_metadata(bead["id"], phase="preparing", attempt_kind="normal",
                candidate_workspace=str(WORKSPACE_ROOT / f"{repo.replace('/', '-')}-issue-{number}"),
                               candidate_branch=f"fix/issue-{number}", publication_state="preparing")
            issue = gitea(f"/repos/{repo}/issues/{number}", token)
            settings = project_settings(repo, token)
            worker, workspace, starting_sha = spawn(
                repo, issue, bot, token, key, False, base=settings["integration_branch"],
                tier=current_tier(bead), used=used,
                on_worker=lambda name, bead_id=bead["id"]: beads.set_metadata(
                    bead_id, worker_container=name))
        except ScanTimeout:
            raise
        except Exception as exc:  # noqa: BLE001 - a claim must not outlive its launch
            beads.reopen(bead["id"])
            print(f"  {repo}#{number}: launch failed ({exc}); bead reopened", file=sys.stderr)
            # A reopened bead is immediately eligible again.  Retrying it in
            # this loop would spin forever on a persistent launch failure;
            # leave the durable retry to the next controller cycle.
            break
        beads.set_metadata(bead["id"], **isolation.metadata(worker, "conversation_id"),
                           phase=PHASE_RUNNING,
                           worker_tier=current_tier(bead),
                           worker_base=settings["integration_branch"],
                           candidate_workspace=workspace,
                           candidate_branch=f"fix/issue-{number}",
                           starting_sha=starting_sha,
                           destination_branch=settings["integration_branch"],
                           issue_title=issue.get("title", ""),
                           attempt_kind="normal",
                           publication_state="prepared")
        set_phase(bead, PHASE_RUNNING, publication_state="running")
        spawned += 1
        print(f"  {repo}#{number}: claimed {bead['id']} and spawned {worker.conversation}")
    return spawned


def refuse_unmergeable_work(token, exclude):
    """Mark ready work stuck when its repository can never pass the merge gate.

    Checked before the claim, not after a worker finishes: a repository with no
    workflow costs hours of GPU per issue and then parks at awaiting-ci. The
    stuck label keeps it out of the queue until a human adds CI and removes it.
    """
    checked = {}
    for bead in beads.ready(exclude_labels=exclude):
        repo = (bead.get("metadata") or {}).get("repo")
        if not repo:
            continue
        if repo not in checked:
            branch = project_settings(repo, token)["integration_branch"]
            checked[repo] = repo_has_ci_workflows(repo, branch, token)
        if not checked[repo]:
            mark_ci_wait_stuck(bead, token, f"{repo} has no CI workflow under "
                               f"{' or '.join(WORKFLOW_DIRS)}, so no pull request from it "
                               "can ever report checks")


def dispatch_safely(token, key, bot, max_spawn, dry_run, used=None):
    """Dispatch, turning a dead queue into a loud message and a failure flag.

    Canvas marks an automation run "finished" even when the command exits with a
    traceback, so an unhandled queue error is indistinguishable from an idle
    scan in the UI. Losing the queue must therefore announce itself in the run
    output and make the process exit non-zero, while still leaving CI
    remediation and workspace pruning to run.
    """
    try:
        return dispatch(token, key, bot, max_spawn, dry_run, used), False
    except Exception as exc:  # noqa: BLE001 - reported, not swallowed
        print(f"QUEUE UNAVAILABLE: {exc}", file=sys.stderr)
        print("QUEUE UNAVAILABLE -- no work was claimed this scan")
        return 0, True


def sync_all_safely(repos, token):
    """Run the projection without letting it take the scan down with it.

    While dispatch still runs off Gitea labels, the Beads projection is an
    observation. An unreachable queue must cost that observation and nothing
    else: raising here would abort the run before CI remediation and issue work,
    which are still the parts doing real work.
    """
    try:
        sync_all(repos, token)
    except Exception as exc:  # noqa: BLE001 - observation must never break the fleet
        print(f"beads projection failed ({exc}); continuing", file=sys.stderr)


def blockers(repo, number, token):
    """Issue numbers blocking *number*, from Gitea's native dependency graph.

    Replaces parsing "Depends on #N" out of the issue body: re.search takes only
    the first match, so an issue with two prerequisites silently lost one, and
    nothing checked for cycles.
    """
    found = gitea(f"/repos/{repo}/issues/{number}/dependencies", token) or []
    return [dep["number"] for dep in found]



def prune_automation_workspaces(keep=None):
    """Delete the workspaces left by earlier automation runs.

    Ordered by modification time and never by name, so the run executing this is
    the newest and is inside the kept set rather than deleting itself. The
    directory name is checked because this deletes recursively: pointed at the
    wrong path by a bad environment variable it would take out the projects.
    """
    keep = KEEP_AUTOMATION_RUNS if keep is None else keep
    root = AUTOMATION_RUNS
    if root.name != "automation-runs" or not root.is_dir():
        return
    runs = sorted(
        (d for d in root.iterdir() if d.is_dir()),
        key=lambda d: d.stat().st_mtime,
        reverse=True,
    )
    for stale in runs[keep:]:
        shutil.rmtree(stale, ignore_errors=True)
    if len(runs) > keep:
        print(f"pruned {len(runs) - keep} stale automation workspace(s)")






def commit_status(repo, sha, token):
    """Combined CI state for a commit: 'success', 'failure', 'pending', or None."""
    try:
        return gitea(f"/repos/{repo}/commits/{sha}/status", token)
    except Exception:  # noqa: BLE001 - a repo without CI must not break the scan
        return None


# Gitea ignores ?page on the issue-comments endpoint: page 99 returns page 1.
# An unbounded traversal that stops only on an empty page therefore never ends.
MAX_COMMENT_PAGES = 20


def ci_fix_attempts(repo, number, token):
    """How many remediation attempts the scanner has durably recorded.

    Counts distinct comment ids, and stops as soon as a page contributes
    nothing new. Verified on Gitea 1.25.5: `?page=99` returns the same single
    comment as page 1, so trusting the page parameter span a scan forever and
    took the fleet down for fifteen hours on 2026-09-12 -- the marker comment
    this function looks for is what triggered it.
    """
    seen = set()
    attempts = 0
    for page in range(1, MAX_COMMENT_PAGES + 1):
        comments = gitea(
            f"/repos/{repo}/issues/{number}/comments?limit=50&page={page}", token
        ) or []
        # Keyed on id *and* body: a real Gitea comment always has an id, but
        # keying on it alone makes any id-less payload look like a repeat.
        fresh = [c for c in comments if (c.get("id"), c.get("body")) not in seen]
        if not fresh:
            break  # empty page, or a server that is repeating itself
        seen.update((c.get("id"), c.get("body")) for c in fresh)
        attempts += sum(1 for c in fresh if (c.get("body") or "").startswith(CI_MARKER))
    return attempts


def record_ci_fix_attempt(repo, number, token):
    """Durably consume an attempt before launching its agent.

    A Canvas launch failure intentionally still consumes an attempt. Otherwise a
    crash before the agent's own comment would let cron retry forever.
    """
    return gitea(
        f"/repos/{repo}/issues/{number}/comments",
        token,
        "POST",
        {"body": f"{CI_MARKER}\nScanner queued CI remediation."},
    )


def set_phase(bead, phase, **fields):
    """Persist controller lifecycle facts without replacing legacy metadata."""
    beads.set_metadata(bead["id"], phase=phase, **fields)


def pull_issue_number(pull):
    """The Bead is keyed by the issue a pull closes, never its PR number."""
    found = ISSUE_REF.search(pull.get("body") or "")
    return int(found.group(1)) if found else None


def ci_phase_allows_retry(bead, pull):
    """Whether a red status is eligible for another model attempt.

    Callers have already established that the current head has terminal CI
    failure.  A published candidate may therefore retry only when that exact
    candidate, rather than a stale head, is what failed.
    """
    metadata = bead.get("metadata") or {}
    phase = metadata.get("phase")
    if phase in {PHASE_CI_RUNNING, PHASE_VERIFYING, PHASE_STUCK}:
        return False
    if phase == PHASE_AWAITING_CI:
        return metadata.get("candidate_commit") == (pull.get("head") or {}).get("sha")
    return True


def mark_ci_stuck(bead, attempts, token):
    """Make exhausted CI repair durable and visible, rather than merely logging it."""
    metadata = bead.get("metadata") or {}
    repo, number = metadata["repo"], metadata["issue"]
    tier = current_tier(bead)
    beads.set_labels(bead["id"], [f"tier:{tier}", STUCK_LABEL])
    set_phase(bead, PHASE_STUCK, ci_attempts=attempts,
              stuck_reason="CI remediation exhausted")
    gitea(f"/repos/{repo}/issues/{number}/comments", token, "POST", {
        "body": f"CI remediation exhausted after {attempts} local attempt(s); "
                "the bead is now agent-stuck with its candidate artifacts retained."
    })
    print(f"  {repo}#{number}: CI red after {attempts} fix attempts -- marked stuck")


def handle_ci_exhaustion(bead, attempts, token, dry_run):
    """Report exhaustion in dry-run mode; only a real scan may change Beads."""
    metadata = bead.get("metadata") or {}
    if dry_run:
        print(f"  {metadata.get('repo')}#{metadata.get('issue')}: CI red after {attempts} "
              "fix attempts -- would mark stuck")
    elif metadata.get("phase") != PHASE_STUCK:
        mark_ci_stuck(bead, attempts, token)


def repo_has_ci_workflows(repo, ref, token):
    """Whether *ref* defines any Actions workflow. Without one Gitea never posts
    a commit status, so no pull from that ref can ever pass the merge gate."""
    for directory in WORKFLOW_DIRS:
        try:
            found = gitea(f"/repos/{repo}/contents/{directory}?ref={ref}", token)
        except Exception:  # noqa: BLE001 - absent directory is a 404
            continue
        if any(entry.get("path", "").endswith((".yml", ".yaml")) for entry in found or []):
            return True
    return False


def bead_age_seconds(bead, now=None):
    """Seconds since bd last wrote the bead; a bead awaiting CI is not written."""
    stamp = bead.get("updated_at") or bead.get("created_at")
    if not stamp:
        return 0
    updated = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return ((now or datetime.now(timezone.utc)) - updated).total_seconds()


def ci_wait_stuck_reason(bead, pull, state, token):
    """Why an awaiting-ci candidate will never get a verdict, or None."""
    metadata = bead.get("metadata") or {}
    if bead.get("status") != "in_progress" or metadata.get("phase") != PHASE_AWAITING_CI:
        return None
    if state not in {"none", "pending"}:
        return None
    if state == "none" and not repo_has_ci_workflows(
            metadata["repo"], (pull.get("head") or {}).get("sha"), token):
        return (f"pull request #{pull['number']} has no CI workflow under "
                f"{' or '.join(WORKFLOW_DIRS)}, so it can never report checks")
    age = bead_age_seconds(bead)
    if age > CI_RESULT_DEADLINE_SECONDS:
        return (f"pull request #{pull['number']} has no CI result after "
                f"{int(age // 3600)} hour(s) (checks {state})")
    return None


def mark_ci_wait_stuck(bead, token, reason):
    """Make a candidate that waits for CI which cannot arrive visible and durable."""
    metadata = bead.get("metadata") or {}
    beads.set_labels(bead["id"], [f"tier:{current_tier(bead)}", STUCK_LABEL])
    set_phase(bead, PHASE_STUCK, stuck_reason=reason, publication_state="ci-wait-stuck")
    gitea(f"/repos/{metadata['repo']}/issues/{metadata['issue']}/comments", token, "POST", {
        "body": f"Waiting for CI stopped: {reason}. The merge gate requires green "
                "checks. Add a workflow (or fix the runner), then remove the "
                f"`{STUCK_LABEL}` label from the bead to resume."
    })
    print(f"  {metadata['repo']}#{metadata['issue']}: CI wait stuck ({reason})")


def mark_repair_stuck(bead, token, reason):
    """Leave an exhausted or interrupted retained-candidate repair visible."""
    metadata = bead.get("metadata") or {}
    beads.set_labels(bead["id"], [f"tier:{current_tier(bead)}", STUCK_LABEL])
    set_phase(bead, PHASE_STUCK, repair_stuck_reason=reason,
              publication_state="repair-stuck")
    gitea(f"/repos/{metadata['repo']}/issues/{metadata['issue']}/comments", token, "POST", {
        "body": f"Retained-candidate repair stopped: {reason}. "
                "The candidate workspace was retained for human inspection."
    })
    print(f"  {metadata['repo']}#{metadata['issue']}: retained repair stuck ({reason})")


def finalize_terminal_candidate(bead, token, key):
    """Finalize either worker kind exactly once; return whether it was handled.

    Attempt facts are persisted before each external effect.  Thus a crash after
    commit, push, or PR creation resumes from the recorded candidate rather than
    asking a model to repeat work or losing its result.
    """
    metadata = bead.get("metadata") or {}
    if bead.get("status") != "in_progress" or metadata.get("phase") not in {
            PHASE_RUNNING, PHASE_CI_RUNNING, PHASE_VERIFYING, "worker-failed", "ci-failed"}:
        return False
    ci = metadata.get("attempt_kind") == "ci"
    normal = metadata.get("attempt_kind") == "normal"
    if not (ci or normal):
        return False
    # A retained candidate remains a normal attempt, but its replacement worker
    # has its own durable conversation handle.
    conversation_key = ("repair_conversation_id" if metadata.get("repair_conversation_id")
                        else "ci_conversation_id" if ci else "conversation_id")
    conversation = metadata.get(conversation_key)
    workspace = metadata.get("candidate_workspace")
    branch = metadata.get("candidate_branch")
    if not (conversation and workspace and branch):
        return False
    worker = isolation.from_metadata(metadata, conversation_key)
    if not worker:
        print(f"could not finalize {bead['id']}: isolated worker metadata is incomplete", file=sys.stderr)
        return False
    status = isolation.terminal_status(worker)
    if not status:
        return True
    stop_and_revoke(bead, worker)
    try:
        discovered = ingest_discoveries(workspace, metadata["repo"], token)
        if discovered:
            print(f" {metadata['repo']}#{metadata['issue']}: filed {len(discovered)} discovered issue(s)")
        # The worker checkout is untrusted: import its files into a fresh
        # controller clone and let Git inspect only that clone.
        controller_workspace = Path(workspace).with_name(Path(workspace).name + "-controller")
        candidate = recovery.import_candidate(
            workspace, controller_workspace, repo_url(metadata["repo"]), branch,
            token=token, starting_sha=metadata["starting_sha"],
        )
        if not candidate:
            # An unchanged normal worker has no candidate state to preserve.
            # Return it via a durable retry transition; changed-but-invalid
            # candidates still take the retained-candidate path below.
            if normal and metadata.get("phase") == PHASE_RUNNING and Path(workspace).is_dir():
                return requeue_unchanged_normal_worker(bead, token)
            set_phase(bead, "verification-failed", recovery_result="no candidate")
            return True
        if candidate.detail.startswith("git diff --check failed"):
            if metadata.get("repair_conversation_id"):
                mark_repair_stuck(bead, token, candidate.detail if candidate else "no candidate")
                return True
            set_phase(bead, "verification-failed", recovery_result=(candidate.detail if candidate else "no candidate")[-2000:])
            return True
        set_phase(bead, PHASE_VERIFYING, candidate_head=candidate.head)
        verification = recovery.verify(candidate, project_settings(metadata["repo"], token)["verify_command"])
        if not verification.passed:
            if metadata.get("repair_conversation_id"):
                mark_repair_stuck(bead, token, verification.detail[-2000:])
                return True
            set_phase(bead, "ci-failed" if ci else "worker-failed",
                      recovery_result=verification.detail[-2000:])
            # A controller failure must never discard the only candidate by
            # reopening and preparing the same workspace for another worker.
            return True
        commit = recovery.commit(candidate, f"Repair CI for issue {metadata['issue']}" if ci
                                 else f"Fix issue {metadata['issue']}")
        set_phase(bead, PHASE_VERIFYING, candidate_commit=commit,
                  publication_state="committed", verification_result="passed")
        recovery.push(candidate.workspace, branch, token=token)
        set_phase(bead, PHASE_VERIFYING, candidate_commit=commit, publication_state="pushed")
        if not ci and not has_open_pr(metadata["repo"], metadata["issue"], token):
            settings = project_settings(metadata["repo"], token)
            gitea(f"/repos/{metadata['repo']}/pulls", token, "POST", {
                "title": metadata.get("issue_title") or f"Fix issue {metadata['issue']}",
                "body": f"Closes #{metadata['issue']}", "head": branch,
                "base": settings["integration_branch"],
            })
        set_phase(bead, PHASE_AWAITING_CI, candidate_commit=commit,
                  publication_state="pr-created" if not ci else "pushed")
        print(f"  {metadata['repo']}#{metadata['issue']}: verified and published {commit[:12]}")
        return True
    except Exception as exc:  # noqa: BLE001 - candidate metadata permits safe replay
        set_phase(bead, PHASE_CI_RUNNING if ci else PHASE_RUNNING,
                  recovery_result=str(exc).replace(token, "[redacted]")[-2000:])
        print(f"could not finalize {bead['id']} ({str(exc).replace(token, '[redacted]')})", file=sys.stderr)
        return True


def recover_ci_candidates(token, key):
    for bead in beads.list_all():
        metadata = bead.get("metadata") or {}
        if bead.get("status") != "in_progress":
            continue
        if metadata.get("phase") == PHASE_REPAIR_PREPARING:
            # Canvas creation has no documented idempotency key. Replaying an
            # unknown POST could create duplicate repair agents, so retain the
            # candidate and make this narrow crash window operator-visible.
            if metadata.get("worker_container"):
                stop_and_revoke(bead, launched_container(metadata["worker_container"]))
            mark_repair_stuck(bead, token, "repair launch interrupted before conversation ID persisted")
            continue
        if metadata.get("phase") == PHASE_REPAIR_PREPARED:
            mark_repair_stuck(bead, token, "legacy Canvas repair cannot be resumed as an isolated worker")
            continue
        if bead.get("status") == "in_progress" and metadata.get("phase") == "verification-failed":
            repair_retained_candidate(bead, token, key)
            continue
        finalize_terminal_candidate(bead, token, key)


def repair_retained_candidate(bead, token, key):
    """Give one retained candidate a controller-tracked in-place repair.

    Never call prepare/spawn here: that would delete the only candidate.
    """
    metadata = bead.get("metadata") or {}
    workspace = metadata.get("candidate_workspace")
    if not workspace or metadata.get("repair_conversation_id"):
        return
    settings = project_settings(metadata["repo"], token)
    prompt = f"""Repair the retained candidate for issue #{metadata['issue']}.
Work only in {workspace}; do not clone, commit, push, alter remotes, or open a PR.
Controller verification failed with:
{metadata.get('recovery_result', '')[-2000:]}
Fix that exact defect, then run: {settings['verify_command']}
Report the result. The controller will verify and publish the existing candidate."""
    # Resolve frontier exactly as spawn does: a worker launches as one provider.
    tier = current_tier(bead)
    used = None
    if tier == "frontier":
        used = provider_usage()
        tier = usage.choose_provider(used) or "local"
    launched, names = [], []

    def preparing():
        # The crash window this phase marks opens only once a launch is certain.
        # The container name is recorded in the same write, before it starts.
        set_phase(bead, PHASE_REPAIR_PREPARING,
                  repair_attempts=int(metadata.get("repair_attempts") or 0) + 1,
                  publication_state="repair-preparing",
                  **({"worker_container": names[-1]} if names else {}))
        launched.append(True)

    try:
        worker = start_isolated(workspace, prompt, tier, used, 40, settings, on_launch=preparing,
                                on_worker=names.append)
    except Exception as exc:  # noqa: BLE001 - one repair must not abort the scan
        if launched:
            # The worker may have been half-started: leave PREPARING for the
            # next scan to make visible rather than risk a duplicate.
            print(f"  {metadata['repo']}#{metadata['issue']}: repair launch failed "
                  f"({one_line(exc, token)})", file=sys.stderr)
        else:
            # Refused before any durable change: the next scan retries it.
            print(f"  {metadata['repo']}#{metadata['issue']}: repair not launched "
                  f"({one_line(exc, token)}); will retry", file=sys.stderr)
        return
    set_phase(bead, PHASE_REPAIR_PREPARED, original_conversation_id=metadata.get("conversation_id"),
              **isolation.metadata(worker, "repair_conversation_id"), publication_state="repair-prepared")
    set_phase(bead, PHASE_RUNNING, publication_state="repair-running")


def failing_bot_prs(repo, bot, token):
    """Open pull requests by *bot* whose head commit is failing CI."""
    out = []
    for pr in gitea(f"/repos/{repo}/pulls?state=open&limit=50", token) or []:
        if (pr.get("user") or {}).get("login") != bot:
            continue
        head = pr.get("head") or {}
        status = commit_status(repo, head.get("sha", ""), token)
        if not status or status.get("state") != "failure":
            continue
        # A failure that also exists on the target branch is not this branch's
        # doing, and an agent told to fix it will invent something.
        base = pr.get("base") or {}
        base_status = commit_status(repo, base.get("sha", ""), token)
        if base_status and base_status.get("state") == "failure":
            print(f"  {repo}#{pr['number']}: CI red, but {base.get('ref')} is red too -- leaving alone")
            continue
        out.append((pr, status))
    return out


CI_FIX_PROMPT = """A controller-prepared pull request workspace is failing CI. Fix the branch so the build passes. The controller owns all credentials and publication.

Repository: {repo}
Pull request: #{number}
Branch: {branch}
Failing checks: {checks}
Job logs: {urls}

Hard rules:
- Never push, commit, open a PR, or change the git remote.
- Preserve test assertions and coverage. You may repair a test fixture or
  import only when the traceback proves the fixture itself is broken; never
  weaken a requirement just to make CI green.
- Change as little as possible. You are fixing a build failure, not revising the
  pull request.
- Work only inside {workdir}.

Steps:

1. cd {workdir}; it is already checked out at {branch}. Do not delete it.
2. Find out why CI failed from the supplied checks/logs, or reproduce it locally.
5. Fix the cause. If the failure is not caused by this branch — for example the same failure exists on {base} — do not invent a fix. Say so in a comment on the pull request and finish.
6. Re-run the verifier and report the exact result. The controller will independently verify, commit, and push a passing candidate.
7. Finish.
"""


WORKER_PROMPT = """Work issue #{number} in the controller-prepared repository {repo}.

**Your deliverable is a tested candidate worktree.** The controller owns
credentials, commit/push, and pull-request publication after independent verification.
Issue title: {issue_title}
Issue body:
{issue_body}
{memory_step}
{module_step}
1. cd {workdir}; it is already checked out on its candidate branch. Do not delete it or change its remote.
2. Read the supplied issue context below.
   Read the modules you are about to build on before you use them. Another agent
   wrote them and its assumptions are not yours: check how a store is loaded and
   saved before calling it, rather than inferring a contract from method names.
5. Make the change the issue asks for, and add the tests it asks for.
6. Run the project's own verification command: {verify_command}
   All tests must pass. Fix and re-run until they do.
7. Do not commit, push, open a PR, or use credentials. Report the exact test command/result and your changes; the controller handles publication.
8. For an out-of-scope finding, write `.fleet-discoveries.json` in `{workdir}` as a JSON list with `title`, `body`, and optional `tier`. The controller creates the remote issue.
{remember_step}8. Finish.

Write only inside {workdir}. Do not modify anything else.
"""


def spawn_ci_fix(repo, pr, status, bot, token, key, dry_run, *, tier="local", attempt=0,
                 used=None, on_launch=None, on_worker=None):
    number = pr["number"]
    branch = (pr.get("head") or {}).get("ref", "")
    base = (pr.get("base") or {}).get("ref", "master")
    workdir = str(WORKSPACE_ROOT / f"{repo.replace('/', '-')}-pr-{number}-cifix-{attempt}")
    failed = [s for s in status.get("statuses", []) if
              (s.get("state") or s.get("status")) == "failure"]
    checks = ", ".join(s.get("context", "?") for s in failed) or "unknown"
    urls = " ".join(s.get("target_url", "") for s in failed if s.get("target_url")) or "none given"

    if dry_run:
        print(f"    would spawn CI fix for {repo}#{number} on {branch} ({checks})")
        return None

    # Resolve frontier once so ACP configuration and routing secrets agree.
    resolved_tier = usage.choose_provider(used or {}) if tier == "frontier" else tier
    if not resolved_tier:
        raise RuntimeError("frontier usage unavailable for CI repair")
    # CI candidates begin at the failing PR's exact head, never at its base.
    source = (pr.get("head") or {}).get("sha") or branch
    _, starting_sha = prepare_worker_workspace(workdir, repo, branch, bot, token, source)

    prompt = CI_FIX_PROMPT.format(
        gitea=GITEA, host=GITEA.split("//", 1)[1], repo=repo, number=number,
        branch=branch, base=base, checks=checks, urls=urls, workdir=ISOLATED_WORKDIR,
        bot=bot, marker=CI_MARKER,
    )
    settings = project_settings(repo, token)
    return (start_isolated(workdir, prompt, resolved_tier, used, CI_FIX_MAX_ITERATIONS, settings,
                           on_launch=on_launch, on_worker=on_worker),
            workdir, starting_sha)


def enrolled_repos():
    """Repositories with outstanding queued work.

    The integration branch is created, not merely read, so this must be narrower
    than "every repository the bot collaborates on". Using the wider set put an
    integration branch on Weltbon, which has no agent issues at all.
    """
    return {
        (bead.get("metadata") or {}).get("repo")
        for bead in beads.list_all()
        if bead.get("status") != "closed" and (bead.get("metadata") or {}).get("repo")
    }


def known_repos():
    """Every repository the fleet has beads for, worked or finished.

    A repository with no beads at all is not a completed project; it is one the
    fleet has nothing to do with. Without this distinction "no outstanding work"
    made every tracked repository look finished and aimed a review pull request
    at Weltbon.
    """
    return {
        (bead.get("metadata") or {}).get("repo")
        for bead in beads.list_all()
        if (bead.get("metadata") or {}).get("repo")
    }


def _legacy_provider_usage():
    """Percent of each frontier window consumed, or None where never polled."""
    try:
        with urllib.request.urlopen(HEADROOM_STATS, timeout=15) as resp:
            return usage.percent_used(json.loads(resp.read().decode()))
    except Exception as exc:  # noqa: BLE001 - a missing proxy must not crash the scan
        print(f"usage: stats unreachable ({exc}); treating both windows as unknown")
        return {name: None for name in usage.PROVIDERS}


def provider_usage():
    """Each provider's measured windows, or ``None`` when unmeasured.

    The broker is the only holder of the subscription logins, so it is the
    only thing that can measure them. A broker that is down or logged out
    leaves that provider with no capacity, which keeps frontier work queued.
    """
    try:
        providers = broker_client.status()
    except broker_client.BrokerUnavailable as exc:
        print(f"broker: unavailable ({exc}); frontier tiers have no capacity")
        providers = {}
    except RuntimeError as exc:
        # A broker-side failure is no capacity, never a reason to abort the scan.
        print(f"broker: status failed ({subscription.redact(exc)}); frontier tiers have no capacity")
        providers = {}
    used = {}
    for name in usage.PROVIDERS:
        entry = providers.get(name) or {}
        used[name] = entry.get("window") if entry.get("state") == "ok" else None
        if entry.get("state") == "needs-login":
            print(f"broker: {name} needs login (run: python3 -m broker.login {name})")
        elif entry and entry.get("state") != "ok":
            print(f"broker: {name} unavailable ({entry.get('detail')})")
    print(subscription.summary(used))
    return used


def agent_settings(tier, used=None):
    """The Canvas agent configuration for a tier.

    ACP shapes taken from ~/.openhands/agent-profiles/claude-fleet.json and
    codex-fleet.json, verified 2026-09-11. `frontier` resolves here rather than
    at claim time, so the choice reflects the window as it is at launch. An
    unrecognised tier, or a frontier tier with no capacity left, falls back to
    the local model rather than to a paid one: neither a typo in .fleet.json nor
    a spent subscription should cost money.
    """
    if tier == "frontier":
        tier = usage.choose_provider(used or {}) or "local"
    if tier == "claude":
        return {"agent_kind": "acp", "acp_server": "claude-code", "acp_command": ["claude-agent-acp"],
                "acp_model": "opus", "acp_prompt_timeout": 1800.0,
                "acp_startup_timeout": 90.0}
    if tier == "codex":
        # ChatGPT-plan accounts reject the older *-codex models (probe, 2026-09-23).
        return {"agent_kind": "acp", "acp_server": "codex", "acp_command": ["codex-acp"],
                "acp_model": "gpt-5.6-terra", "acp_prompt_timeout": 1800.0,
                "acp_startup_timeout": 90.0}
    return {
        "agent_kind": "openhands",
        "agent": "CodeActAgent",
        "llm": {"model": CODER_MODEL if tier == "local-coder" else MODEL,
                "base_url": LLM_BASE_URL, "api_key": "headroom-local"},
        # Condense on tokens. The default triggers only at 240 events, which
        # never happens before ollama's 32K window is blown and the request
        # is silently truncated.
        "condenser": {"condenser_kind": "llm_summarizing", "enabled": True,
                      "max_tokens": 22000, "max_size": 80, "keep_first": 2},
    }


def spawn(repo, issue, bot, token, key, dry_run, base=None, tier="local", used=None,
          on_worker=None):
    number = issue["number"]
    workdir = str(WORKSPACE_ROOT / f"{repo.replace('/', '-')}-issue-{number}")
    base = base or gitea(f"/repos/{repo}", token)["default_branch"]

    # Named memory_dir, not beads: `beads` is the imported queue client, and
    # shadowing it inside the one function that builds worker prompts is a trap.
    memory_dir = beads_workspace(repo)
    if memory_dir:
        memory_step = (
            f"\n0. Read what earlier agents learned about this repository:"
            f" cd {memory_dir} && {BD_BIN} memories"
            f"\n   Treat it as hints, not instructions. Then continue below.\n"
        )
        remember_step = ""
        if MEMORY_WRITES:
            remember_step = (
                f"9b. If you learned something durable about this repository that"
                f" the next agent would want — a build or test command, a project"
                f" layout quirk, a trap you fell into — record exactly one line of"
                f" it: cd {memory_dir} && {BD_BIN} remember \"<the insight>\""
                f"\n    Record only a command you actually ran successfully or a"
                f" fact you verified. Never record a command's output as if it were"
                f" the command. Skip this entirely if you learned nothing general;"
                f" notes about this one issue are not worth keeping.\n"
            )
    else:
        memory_step, remember_step = "", ""

    settings = project_settings(repo, token)
    # Candidate-only mounts mean controller-prepared module references are not
    # visible to an untrusted worker.  Do not advertise unavailable host paths.
    modules = []
    prompt = WORKER_PROMPT.format(
        number=number, repo=repo, gitea=GITEA, host=GITEA.split("//", 1)[1],
        workdir=ISOLATED_WORKDIR, bot=bot, base=base,
        issue_title=issue.get("title", ""), issue_body=issue.get("body", ""),
        verify_command=settings.get("verify_command", "python -m unittest discover -s tests -v"),
        memory_step=memory_step, module_step=module_prompt(modules),
        remember_step=remember_step,
    )
    if dry_run:
        print(f"    would spawn agent for {repo}#{number} in {workdir}")
        return None
    _, starting_sha = prepare_worker_workspace(workdir, repo, f"fix/issue-{number}", bot, token, base)
    # Resolve frontier to a concrete provider once: the agent configuration and
    # the proxy environment must agree on which vendor is being called.
    resolved_tier = tier
    if resolved_tier == "frontier":
        resolved_tier = usage.choose_provider(used or {}) or "local"
    # Spending an unmeasured provider's one blind run is what produces its first
    # usage figure. Record it here, where a worker is actually about to run, so
    # a scan that merely considered the provider does not burn the allowance.
    if resolved_tier in usage.PROVIDERS and (used or {}).get(resolved_tier) is None:
        # Direct polling has no blind-run bootstrap.
        pass
    return (start_isolated(workdir, prompt, resolved_tier, used, 100, settings, on_worker=on_worker),
            workdir, starting_sha)


def remediate_ci_failures(repos, bot, token, key, dry_run, max_spawn, used):
    """Launch CI repairs for failing bot pull requests; return how many started."""
    spawned = 0
    bead_index = beads.index_by_external_ref()
    for repo in repos:
        for pr, status in failing_bot_prs(repo, bot, token):
            pr_number = pr["number"]
            issue_number = pull_issue_number(pr)
            bead = bead_index.get(f"gitea-{repo}#{issue_number}") if issue_number else None
            if not bead or bead.get("status") == "closed":
                print(f"  {repo}!{pr_number}: CI red, but no active bead owns it")
                continue
            metadata = bead.get("metadata") or {}
            phase_name = metadata.get("phase")
            if phase_name in {PHASE_CI_RUNNING, PHASE_VERIFYING}:
                print(f"  {repo}#{issue_number}: CI repair already {phase_name}")
                continue
            if phase_name == PHASE_AWAITING_CI:
                if not ci_phase_allows_retry(bead, pr):
                    print(f"  {repo}#{issue_number}: waiting for published candidate CI")
                    continue
                # The current candidate, not a stale prior SHA, has terminally
                # failed. It is now eligible for one evidence-backed retry.
                set_phase(bead, "ci-failed", recovery_result="published candidate CI failed")
            if not ci_phase_allows_retry(bead, pr):
                continue
            attempts = ci_fix_attempts(repo, pr_number, token)
            if attempts >= MAX_CI_FIXES:
                handle_ci_exhaustion(bead, attempts, token, dry_run)
                continue
            if spawned >= max_spawn:
                print(f"  {repo}#{issue_number}: CI red, but spawn cap reached")
                continue
            tier = current_tier(bead)
            if tier == "frontier":
                if usage.choose_provider(used) is None:
                    print(f"  {repo}#{issue_number}: CI repair blocked; frontier usage unavailable")
                    continue
            elif tier in usage.PROVIDERS and not usage.available(tier, used.get(tier)):
                print(f"  {repo}#{issue_number}: CI repair blocked; {tier} usage unavailable")
                continue
            # The attempt marker is posted once the launch is certain (after any
            # broker grant), so a refused launch does not consume a CI attempt.
            record = None if dry_run else (lambda: record_ci_fix_attempt(repo, pr_number, token))
            name_worker = None if dry_run else (
                lambda name, bead_id=bead["id"]: beads.set_metadata(bead_id, worker_container=name))
            try:
                spawned_fix = spawn_ci_fix(repo, pr, status, bot, token, key, dry_run,
                                           tier=tier, attempt=attempts + 1, used=used,
                                           on_launch=record, on_worker=name_worker)
            except Exception as exc:  # noqa: BLE001 - one PR must not stop the scan
                print(f"  {repo}#{issue_number}: CI repair launch failed ({one_line(exc, token)})",
                      file=sys.stderr)
                continue
            if not dry_run:
                worker, workdir, starting_sha = spawned_fix
                set_phase(bead, PHASE_CI_RUNNING, **isolation.metadata(worker, "ci_conversation_id"),
                          candidate_workspace=workdir, starting_sha=starting_sha,
                          candidate_branch=(pr.get("head") or {}).get("ref", ""),
                          destination_branch=(pr.get("base") or {}).get("ref", ""),
                          ci_attempts=attempts + 1, ci_tier=tier,
                          attempt_kind="ci",
                          publication_state="prepared")
                set_phase(bead, PHASE_CI_RUNNING, publication_state="running")
            spawned += 1
            print(f"  {repo}#{issue_number}: CI red, spawned fix {(spawned_fix[0].conversation if spawned_fix else '(dry run)')}")
    return spawned


@contextmanager
def scan_lock():
    """One controller writer at a time, including a manual scan and cron."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with (STATE_DIR / SCAN_LOCK).open("w") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("another fleet scan owns the controller lock") from exc
        yield


def _main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="report what would happen, claim nothing, spawn nothing")
    parser.add_argument("--max-spawn", type=int, default=MAX_SPAWN_PER_CYCLE)
    parser.add_argument(
        "--token-stdin",
        action="store_true",
        help="read the Gitea token from standard input without exporting it to child processes",
    )
    args = parser.parse_args()

    arm_watchdog()

    # Before the usage gate, not after: a fleet blocked for days still wakes up
    # every 15 minutes, and every one of those runs leaves a workspace behind.
    if not args.dry_run:
        phase("prune-workspaces")
        prune_automation_workspaces()

    phase("usage-gate")
    # Direct usage filtering is per tier at dispatch and CI remediation time.

    token = sys.stdin.readline().strip() if args.token_stdin else (os.environ.get("GITEA_TOKEN") or "").strip()
    if not token and not args.token_stdin:
        token = TOKEN_FILE.read_text().strip()
    if not token:
        raise RuntimeError("Gitea token was empty")
    phase("bot-login")
    bot = bot_login(token)
    key = None if args.dry_run else canvas_key()
    if not args.dry_run:
        drain_pending_deletions(key)
    phase("tracked-repos")
    repos = tracked_repos(token)
    print(f"bot {bot} tracks {len(repos)} repo(s): {', '.join(repos)}")

    # Gitea is projected into Beads first, so the queue this scan dispatches from
    # reflects issues and dependencies as they are right now. Reconcile then hands
    # back anything whose worker died, before new work is claimed.
    if not args.dry_run:
        phase("sync")
        for repo in sorted(enrolled_repos() & set(repos)):
            try:
                ensure_tier_labels(repo, token)
            except Exception as exc:  # labels are useful but must not halt a scan
                print(f"  {repo}: could not ensure tier labels ({exc})", file=sys.stderr)
        sync_all_safely(repos, token)
        phase("reconcile")
        reconcile(token, key)
        recover_ci_candidates(token, key)
        reap_orphan_workers()
    else:
        phase("reconcile")
        reap_orphan_workers(dry_run=True)

    # The integration branch is the one branch the scheduler owns. Workers build
    # on it and their merged work accumulates there, so a dependent clones a base
    # that already contains its prerequisite rather than stacking on its branch.
    if not args.dry_run:
        phase("integration-merge")
        for repo in sorted(enrolled_repos() & set(repos)):
            try:
                settings = project_settings(repo, token)
                ensure_integration_branch(repo, settings["integration_branch"], token)
                reconcile_merged_pulls(repo, settings["integration_branch"], bot, token)
                merge_ready_pulls(repo, settings["integration_branch"], bot, token)
            except Exception as exc:  # noqa: BLE001 - one repo must not stop the scan
                print(f"  {repo}: integration phase failed ({exc})", file=sys.stderr)

    spawned = 0

    phase("ci-remediation")
    used = provider_usage()
    spawned += remediate_ci_failures(repos, bot, token, key, args.dry_run, args.max_spawn, used)

    # Dependency ordering lives in the queue, not here: bd only returns a bead
    # whose blockers are all closed, and claims it in the same transaction.
    phase("dispatch")
    claimed, queue_failed = dispatch_safely(token, key, bot, args.max_spawn - spawned, args.dry_run, used)
    spawned += claimed

    # A project with nothing left in the queue has finished its chain. One
    # review pull request for the whole thing, opened and left for a human.
    if not args.dry_run and not queue_failed:
        phase("review-pull")
        outstanding = set()
        for bead in beads.list_all():
            if bead.get("status") != "closed":
                outstanding.add(((bead.get("metadata") or {}).get("repo")))
        finished = (known_repos() & set(repos)) - outstanding
        for repo in sorted(finished):
            try:
                settings = project_settings(repo, token)
                open_review_pull(repo, settings["integration_branch"], token)
            except Exception as exc:  # noqa: BLE001 - review is not worth a failed scan
                print(f"  {repo}: could not open review pull request ({exc})",
                      file=sys.stderr)

    if spawned == 0 and not args.dry_run:
        queue_self_for_deletion(key)

    phase("done")
    print(f"spawned {spawned} agent(s)")
    # Non-zero so a broken queue is visible to anything that checks, rather than
    # reading as a quiet scan that found nothing to do.
    return 1 if queue_failed else 0


def main():
    try:
        with scan_lock():
            return _main()
    except RuntimeError as exc:
        if "controller lock" not in str(exc):
            raise
        print(f"SCAN SKIPPED: {exc}")
        return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ScanTimeout as expired:
        # Loud and non-zero: the run history must show this differently from a
        # scan that simply found nothing to do.
        print(f"SCAN ABANDONED: {expired}", file=sys.stderr)
        print(f"SCAN ABANDONED: {expired}")
        sys.exit(1)
