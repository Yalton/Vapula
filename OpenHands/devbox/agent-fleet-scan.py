#!/usr/bin/env python3
"""Scan the repositories a bot collaborates on and start one agent per issue.

The scan is deliberately not an agent task. Claiming issues is bookkeeping, and
giving it to a language model buys unreliability for tokens. This script does the
deterministic part -- find, claim, spawn, reap -- and the agent only does the
work it is good at, which is writing the fix.

The claim lives in Gitea: an issue is claimed by assigning it to the bot. That is
the only state every agent can see regardless of which fleet, machine or backend
it runs on. See agent-fleet-design.md.

Run it by hand for a dry run:

    ./agent-fleet-scan.py --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fleet import beads, sync

# Configuration comes from the environment when present, so the same script runs
# unchanged as a host systemd timer and inside an automation sandbox, where
# loopback is not Canvas and secrets arrive as environment variables.
GITEA = os.environ.get("GITEA_URL", "https://gitea.example")
CANVAS = os.environ.get("CANVAS_URL", "http://127.0.0.1:8000")
TOKEN_FILE = Path.home() / ".config" / "agent-fleet" / "gitea-token"
LABEL = "agent"
STAGED_LABEL = "staged"
# Nemotron 3.5 Lightning, ggml-org Q4_0 pulled from Hugging Face through ollama.
# Chosen on measurement, 2026-09-10: fastest of five models on the same issue
# (59s), second-lowest prompt tokens, and 524,288 tokens of fully resident
# context against 131,072 for the next best. See devhost-agents-runbook.md.
MODEL = "openai/hf.co/ggml-org/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-GGUF:Q4_0"
LLM_BASE_URL = "http://172.17.0.1:8787/v1"

# One RTX 4090 runs one 30B model at a time; ollama serialises the rest. Spawning
# more than this produces a queue, not throughput. API-backed fleets can raise it.
MAX_SPAWN_PER_CYCLE = 2

# An assigned issue with no pull request and no movement for this long is treated
# as abandoned by a crashed agent, and released for another attempt.
STALE_CLAIM_MINUTES = 45

# Two failed attempts is enough. A cron retrying an impossible task forever is a
# treadmill that burns a GPU.
MAX_ATTEMPTS = 2
STUCK_LABEL = "agent-stuck"

# A red build is not a reason to loop forever. Each remediation attempt leaves a
# marker comment on the pull request, and the count of those is the attempt
# count, so it survives restarts without any local state.
MAX_CI_FIXES = 2
CI_MARKER = "<!-- agent-ci-fix -->"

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
WORKER_LAUNCHES = "worker-launches.json"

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


def subscription_usage():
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


def usage_gate_blocks():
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


def canvas(path, key, method="GET", payload=None):
    return _request(f"{CANVAS}{path}", key, method, payload, header="X-Session-API-Key")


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


def dependency_branch(repo, issue, token):
    match = re.search(r"(?im)^\s*depends\s+on\s+#(\d+)\b", issue.get("body") or "")
    if not match:
        return None
    number = int(match.group(1))
    for pr in gitea(f"/repos/{repo}/pulls?state=open&limit=50", token) or []:
        if re.search(rf"#{number}(?!\d)", pr.get("body") or ""):
            return (pr.get("head") or {}).get("ref")
    return ""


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
        ))
    return ids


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


def promote_ready_staged_issues(repo, token, dry_run):
    """Promote a staged issue once its declared prerequisite has an open PR."""
    labels = gitea(f"/repos/{repo}/labels?limit=100", token) or []
    ids = {label.get("name"): label.get("id") for label in labels}
    if not ids.get(LABEL) or not ids.get(STAGED_LABEL):
        return
    staged = gitea(f"/repos/{repo}/issues?state=open&labels={STAGED_LABEL}&limit=50", token) or []
    for issue in staged:
        if issue.get("pull_request") or not dependency_branch(repo, issue, token):
            continue
        print(f"  {repo}#{issue['number']}: prerequisite PR open; promoting to {LABEL}")
        if not dry_run:
            keep = [ids[label["name"]] for label in issue.get("labels", [])
                    if label.get("name") != STAGED_LABEL and label.get("name") in ids]
            gitea(f"/repos/{repo}/issues/{issue['number']}/labels", token, "PUT",
                  {"labels": keep + [ids[LABEL]]})


def attempt_count(issue):
    return sum(1 for label in issue.get("labels", []) if label["name"].startswith("agent-attempt-"))


def claim(repo, issue, bot, token):
    """Assign the issue, then read it back. Gitea's PATCH is last-writer-wins,
    not compare-and-set, so the read-back is what actually settles a race."""
    number = issue["number"]
    gitea(f"/repos/{repo}/issues/{number}", token, "PATCH", {"assignees": [bot]})
    fresh = gitea(f"/repos/{repo}/issues/{number}", token)
    holders = [a["login"] for a in (fresh.get("assignees") or [])]
    return holders == [bot]


def release(repo, number, token):
    gitea(f"/repos/{repo}/issues/{number}", token, "PATCH", {"assignees": []})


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


def _worker_launches():
    path = STATE_DIR / WORKER_LAUNCHES
    if not path.exists():
        return {}
    try:
        launches = json.loads(path.read_text())
    except (ValueError, OSError):
        print("worker launch ledger is unreadable; retaining worker claims", file=sys.stderr)
        return None
    if not isinstance(launches, dict):
        print("worker launch ledger has invalid shape; retaining worker claims", file=sys.stderr)
        return None
    return launches


def _save_worker_launches(launches):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    path = STATE_DIR / WORKER_LAUNCHES
    temporary = path.with_name(f"{path.name}.tmp")
    temporary.write_text(json.dumps(launches))
    temporary.replace(path)


def record_worker_launch(repo, number, conversation_id):
    launches = _worker_launches()
    if launches is None:
        raise RuntimeError("worker launch ledger is unreadable")
    launches[f"{repo}#{number}"] = {"conversation_id": conversation_id}
    _save_worker_launches(launches)


def reconcile_worker_launches(token, key, bot):
    """Release only workers Canvas positively reports as terminal without a PR."""
    launches = _worker_launches()
    if launches is None:
        return
    changed = False
    for identity, launch in list(launches.items()):
        # One unreachable repository or malformed entry must not abort the scan:
        # reconciliation runs before any work, so an exception here would cost the
        # whole run. A retained claim is reconciled by the next scan instead.
        try:
            repo, number_text = identity.rsplit("#", 1)
            number = int(number_text)
            if has_open_pr(repo, number, token):
                del launches[identity]; changed = True; continue
            try:
                status = canvas(f"/api/conversations/{launch['conversation_id']}", key).get("execution_status")
            except Exception:
                continue  # missing/temporarily unavailable is ambiguous; never duplicate work
            # Canvas reports these lowercase ("error", "finished"). Compared without
            # normalising, the terminal test never matched and no claim was ever
            # released: the worker died, the ledger kept its entry, and the
            # stale-claim path skips anything the ledger knows about.
            if (status or "").upper() in {"FINISHED", "STOPPED", "ERROR", "FAILED"}:
                fresh = gitea(f"/repos/{repo}/issues/{number}", token)
                if [a["login"] for a in (fresh.get("assignees") or [])] != [bot]:
                    del launches[identity]; changed = True; continue
                release(repo, number, token)
                gitea(f"/repos/{repo}/issues/{number}/comments", token, "POST",
                      {"body": "Worker ended without a pull request; claim released for retry."})
                del launches[identity]; changed = True
        except Exception as exc:  # noqa: BLE001 - retaining the claim is the safe outcome
            print(f"could not reconcile worker launch {identity} ({exc}); claim retained", file=sys.stderr)
    if changed:
        _save_worker_launches(launches)


def is_stale(issue):
    updated = datetime.fromisoformat(issue["updated_at"].replace("Z", "+00:00"))
    return datetime.now(timezone.utc) - updated > timedelta(minutes=STALE_CLAIM_MINUTES)


CI_FIX_PROMPT = """A pull request you opened is failing CI. Fix the branch so the build passes. The token is in the environment variable GITEA_TOKEN. The Gitea API base is {gitea}/api/v1

Repository: {repo}
Pull request: #{number}
Branch: {branch}
Failing checks: {checks}
Job logs: {urls}

Hard rules:
- Push only to {branch}. Never push to {base}, and never merge anything.
- The base branch is protected: never push {base}, even to test a fix.
- **Do not edit, delete or skip tests to make the build pass.** If a test fails,
  the test is the evidence and the code is what is wrong. Making CI green by
  removing the check is worse than leaving it red.
- Change as little as possible. You are fixing a build failure, not revising the
  pull request.
- Work only inside {workdir}.

Steps:

1. rm -rf {workdir}
2. git clone https://{bot}:$GITEA_TOKEN@{host}/{repo}.git {workdir}
3. cd {workdir} && git checkout {branch}
4. Find out why CI failed. Fetch the job log from the URL above with curl, or reproduce the failing command locally if that is quicker.
5. Fix the cause. If the failure is not caused by this branch — for example the same failure exists on {base} — do not invent a fix. Say so in a comment on the pull request and finish.
6. Commit and push to {branch}. Pushing re-triggers CI; you do not need to do anything else to re-run it.
7. Comment on the pull request describing what failed and what you changed.
   The scanner already recorded this remediation attempt before starting you;
   do not add another {marker} comment.
8. Report what you did, then finish.
"""


WORKER_PROMPT = """Work Gitea issue {number} in the repository {repo}, end to end. The token is in the environment variable GITEA_TOKEN. The Gitea API base is {gitea}/api/v1

Do these steps in order:
{memory_step}
1. rm -rf {workdir}
2. git clone https://{bot}:$GITEA_TOKEN@{host}/{repo}.git {workdir}
3. cd {workdir} && git fetch origin {base} && git checkout -b fix/issue-{number} origin/{base}
4. Read the issue text: curl -s -H "Authorization: token $GITEA_TOKEN" {gitea}/api/v1/repos/{repo}/issues/{number}
5. Make the code change the issue asks for, and add the tests it asks for.
6. Run: python -m pytest -q     All tests must pass. Fix and re-run until they do.
7. Commit all changes and push: git push -u origin fix/issue-{number}
8. Open a pull request:
   curl -s -X POST -H "Authorization: token $GITEA_TOKEN" -H "Content-Type: application/json" -d '{{"title":"Fix issue {number}","body":"Closes #{number}","head":"fix/issue-{number}","base":"{base}"}}' {gitea}/api/v1/repos/{repo}/pulls
9. If you cannot finish, comment on the issue saying what blocked you, so the failure is visible rather than silent.
{remember_step}10. Report the pull request number, then finish.

8b. After the PR succeeds, promote every open issue whose body contains `Depends on #{number}`: fetch repository labels, find the `agent` ID, and PUT `{{"labels":[<agent-id>]}}` to its `/issues/<number>/labels` endpoint.

Work only inside {workdir}. Do not modify anything else.
"""


def commit_status(repo, sha, token):
    """Combined CI state for a commit: 'success', 'failure', 'pending', or None."""
    try:
        return gitea(f"/repos/{repo}/commits/{sha}/status", token)
    except Exception:  # noqa: BLE001 - a repo without CI must not break the scan
        return None


def ci_fix_attempts(repo, number, token):
    """How many remediation attempts the scanner has durably recorded."""
    attempts, page = 0, 1
    while True:
        comments = gitea(
            f"/repos/{repo}/issues/{number}/comments?limit=50&page={page}", token
        ) or []
        attempts += sum(1 for c in comments if (c.get("body") or "").startswith(CI_MARKER))
        # Gitea may cap page sizes below the requested limit, so a short page
        # does not prove there are no older comments. Only an empty page ends
        # the traversal.
        if not comments:
            return attempts
        page += 1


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


def spawn_ci_fix(repo, pr, status, bot, token, key, dry_run):
    number = pr["number"]
    branch = (pr.get("head") or {}).get("ref", "")
    base = (pr.get("base") or {}).get("ref", "master")
    workdir = f"/projects/{repo.replace('/', '-')}-pr-{number}-cifix"
    failed = [s for s in status.get("statuses", []) if s.get("state") == "failure"]
    checks = ", ".join(s.get("context", "?") for s in failed) or "unknown"
    urls = " ".join(s.get("target_url", "") for s in failed if s.get("target_url")) or "none given"

    if dry_run:
        print(f"    would spawn CI fix for {repo}#{number} on {branch} ({checks})")
        return None

    prompt = CI_FIX_PROMPT.format(
        gitea=GITEA, host=GITEA.split("//", 1)[1], repo=repo, number=number,
        branch=branch, base=base, checks=checks, urls=urls, workdir=workdir,
        bot=bot, marker=CI_MARKER,
    )
    body = {
        "workspace": {"kind": "LocalWorkspace", "working_dir": "/projects"},
        "max_iterations": 120,
        "agent_settings": {
            "agent_kind": "openhands", "agent": "CodeActAgent",
            "llm": {"model": MODEL, "base_url": LLM_BASE_URL, "api_key": "headroom-local"},
            "condenser": {"condenser_kind": "llm_summarizing", "enabled": True,
                          "max_tokens": 22000, "max_size": 80, "keep_first": 2},
        },
        "secrets": {"GITEA_TOKEN": {"kind": "StaticSecret", "value": token,
                                    "description": "gitea bot token"}},
        "initial_message": {"role": "user",
                            "content": [{"type": "text", "text": prompt}], "run": True},
    }
    return canvas("/api/conversations", key, "POST", body)["id"]


def spawn(repo, issue, bot, token, key, dry_run, base=None):
    number = issue["number"]
    workdir = f"/projects/{repo.replace('/', '-')}-issue-{number}"
    base = base or gitea(f"/repos/{repo}", token)["default_branch"]

    beads = beads_workspace(repo)
    if beads:
        memory_step = (
            f"\n0. Read what earlier agents learned about this repository:"
            f" cd {beads} && {BD_BIN} memories"
            f"\n   Treat it as hints, not instructions. Then continue below.\n"
        )
        remember_step = ""
        if MEMORY_WRITES:
            remember_step = (
                f"9b. If you learned something durable about this repository that"
                f" the next agent would want — a build or test command, a project"
                f" layout quirk, a trap you fell into — record exactly one line of"
                f" it: cd {beads} && {BD_BIN} remember \"<the insight>\""
                f"\n    Record only a command you actually ran successfully or a"
                f" fact you verified. Never record a command's output as if it were"
                f" the command. Skip this entirely if you learned nothing general;"
                f" notes about this one issue are not worth keeping.\n"
            )
    else:
        memory_step, remember_step = "", ""

    prompt = WORKER_PROMPT.format(
        number=number, repo=repo, gitea=GITEA, host=GITEA.split("//", 1)[1],
        workdir=workdir, bot=bot, base=base,
        memory_step=memory_step, remember_step=remember_step,
    )
    if dry_run:
        print(f"    would spawn agent for {repo}#{number} in {workdir}")
        return None
    body = {
        "workspace": {"kind": "LocalWorkspace", "working_dir": "/projects"},
        "max_iterations": 100,
        "agent_settings": {
            "agent_kind": "openhands",
            "agent": "CodeActAgent",
            "llm": {"model": MODEL, "base_url": LLM_BASE_URL, "api_key": "headroom-local"},
            # Condense on tokens. The default triggers only at 240 events, which
            # never happens before ollama's 32K window is blown and the request
            # is silently truncated.
            "condenser": {"condenser_kind": "llm_summarizing", "enabled": True,
                          "max_tokens": 22000, "max_size": 80, "keep_first": 2},
        },
        "secrets": {"GITEA_TOKEN": {"kind": "StaticSecret", "value": token,
                                    "description": "gitea bot token"}},
        "initial_message": {"role": "user",
                            "content": [{"type": "text", "text": prompt}], "run": True},
    }
    created = canvas("/api/conversations", key, "POST", body)
    return created["id"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="report what would happen, claim nothing, spawn nothing")
    parser.add_argument("--max-spawn", type=int, default=MAX_SPAWN_PER_CYCLE)
    parser.add_argument("--ignore-usage-gate", action="store_true",
                        help="run even if the subscription window is spent (manual use)")
    args = parser.parse_args()

    # Before the usage gate, not after: a fleet blocked for days still wakes up
    # every 15 minutes, and every one of those runs leaves a workspace behind.
    if not args.dry_run:
        prune_automation_workspaces()

    if not args.ignore_usage_gate and usage_gate_blocks():
        if not args.dry_run:
            key = canvas_key()
            drain_pending_deletions(key)
            queue_self_for_deletion(key)
        print("spawned 0 agent(s)")
        return 0

    token = (os.environ.get("GITEA_TOKEN") or "").strip()
    if not token:
        token = TOKEN_FILE.read_text().strip()
    bot = bot_login(token)
    key = None if args.dry_run else canvas_key()
    if not args.dry_run:
        drain_pending_deletions(key)
        reconcile_worker_launches(token, key, bot)
    tracked_launches = _worker_launches()
    repos = tracked_repos(token)
    print(f"bot {bot} tracks {len(repos)} repo(s): {', '.join(repos)}")

    # Observing only for now: the projection runs so it can be compared against
    # Gitea before dispatch is moved onto it.
    if not args.dry_run:
        sync_all_safely(repos, token)

    spawned = 0

    # CI remediation runs before new issue work: a red pull request is closer to
    # being finished than an unclaimed issue is, and leaving it red while
    # starting more work just accumulates broken branches.
    for repo in repos:
        promote_ready_staged_issues(repo, token, args.dry_run)

    for repo in repos:
        for pr, status in failing_bot_prs(repo, bot, token):
            number = pr["number"]
            attempts = ci_fix_attempts(repo, number, token)
            if attempts >= MAX_CI_FIXES:
                print(f"  {repo}#{number}: CI red after {attempts} fix attempts -- leaving for a human")
                continue
            if spawned >= args.max_spawn:
                print(f"  {repo}#{number}: CI red, but spawn cap reached")
                continue
            if not args.dry_run:
                record_ci_fix_attempt(repo, number, token)
            conversation = spawn_ci_fix(repo, pr, status, bot, token, key, args.dry_run)
            spawned += 1
            print(f"  {repo}#{number}: CI red, spawned fix {conversation or '(dry run)'}")

    for repo in repos:
        for issue in open_issues(repo, token):
            number = issue["number"]
            holders = [a["login"] for a in (issue.get("assignees") or [])]

            if STUCK_LABEL in [l["name"] for l in issue.get("labels", [])]:
                print(f"  {repo}#{number}: stuck, skipping")
                continue

            if holders:
                if (holders == [bot] and tracked_launches is not None
                        and f"{repo}#{number}" not in tracked_launches
                        and not has_open_pr(repo, number, token) and is_stale(issue)):
                    print(f"  {repo}#{number}: claim went stale, releasing")
                    if not args.dry_run:
                        release(repo, number, token)
                else:
                    print(f"  {repo}#{number}: claimed by {holders}, skipping")
                continue

            if has_open_pr(repo, number, token):
                print(f"  {repo}#{number}: already has an open pull request, skipping")
                continue

            if attempt_count(issue) >= MAX_ATTEMPTS:
                print(f"  {repo}#{number}: {MAX_ATTEMPTS} attempts, marking stuck")
                continue

            if spawned >= args.max_spawn:
                print(f"  {repo}#{number}: unclaimed, but spawn cap reached")
                continue

            if args.dry_run:
                print(f"  {repo}#{number}: would claim -- {issue['title'][:60]}")
                spawn(repo, issue, bot, token, key, True)
                spawned += 1
                continue

            base = dependency_branch(repo, issue, token)
            if base == "":
                print(f"  {repo}#{number}: prerequisite PR is not open, skipping")
                continue
            if not claim(repo, issue, bot, token):
                print(f"  {repo}#{number}: lost the claim race, skipping")
                continue
            try:
                conversation = spawn(repo, issue, bot, token, key, False, base=base)
            except Exception as exc:  # noqa: BLE001 - claim must not survive a failed launch
                try:
                    release(repo, number, token)
                except Exception as release_exc:  # noqa: BLE001 - preserve both failure causes
                    print(f"  {repo}#{number}: worker launch failed ({exc}); "
                          f"could not release claim ({release_exc})", file=sys.stderr)
                else:
                    print(f"  {repo}#{number}: worker launch failed ({exc}); claim released", file=sys.stderr)
                continue
            try:
                record_worker_launch(repo, number, conversation)
            except Exception as exc:  # Canvas worker exists; retain claim rather than risk duplication.
                print(f"{repo}#{number}: worker {conversation} launched but could not be recorded ({exc}); "
                      "claim retained", file=sys.stderr)
            spawned += 1
            print(f"  {repo}#{number}: claimed and spawned {conversation}")

    if spawned == 0 and not args.dry_run:
        queue_self_for_deletion(key)

    print(f"spawned {spawned} agent(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
