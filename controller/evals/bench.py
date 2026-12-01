"""The prompt bench: run the real worker prompt on fixed tasks and score it (vap-ec0r.10).

    python3 -m evals.bench run --out before.json            # on the old prompt
    python3 -m evals.bench run --out after.json             # on the changed prompt
    python3 -m evals.bench compare before.json after.json   # exit 1 on a regression

Each task gets a fresh copy of fixtures/ledger. The worker is started the way
the fleet starts one, through fleet.launch on the local tier, with the prompt
vapula.prompts.bead_prompt renders for a one-bead plan. When it ends, three
things are scored:

- the task's own tests (the verify command the prompt names), in the
  network-isolated verifier, as the fleet verifies a candidate;
- the hidden check (checks/<task>.py), which the worker never saw, in the same
  verifier; this is the score that matters most;
- a rubric the local model grades the diff against, item by item.

Only the free local model is used. The judge refuses any endpoint that is not
loopback or private, or that fronts the paid subscription broker
(fleet.review_mining.local_endpoint), and workers run on the local tier only.

Controller-side git never runs in the worker's checkout: the history lives in
a separate git directory, so nothing the worker writes into the checkout can
configure the git the controller runs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from evals import tasks as bench_tasks

HERE = Path(__file__).resolve().parent
FIXTURE = HERE / "fixtures" / "ledger"
CHECKS = HERE / "checks"
HIDDEN_NAME = "test_zz_hidden_check.py"
REPO = "eval/ledger"
TIER = "local"
POLL_SECONDS = 10
WORKER_SECONDS = 1800
VERIFY_SECONDS = 300
JUDGE_SECONDS = 300
DIFF_LIMIT = 20000
OUTPUT_TAIL = 2000
# Files the fleet keeps out of the code commit; they are not part of the change.
NOT_CODE = (".fleet-assumptions.md", ".fleet-needs-owner.md", ".fleet-evidence")
REGRESSION_DROP = 0.25

JUDGE_PROMPT = """You grade one code change against a checklist. Judge only from the task, the
diff and the test results shown. Answer with JSON only, no prose and no code fence:
{"items": [{"n": 1, "met": true, "why": "one short sentence"}, ...]}
with one entry per checklist item, in order."""


@dataclass
class Run:
    task: str
    kind: str
    prompt_sha256: str
    status: str = ""
    seconds: float = 0.0
    files: list = field(default_factory=list)
    visible_ok: bool = False
    hidden_ok: bool = False
    hidden_output: str = ""
    needs_owner: bool = False
    rubric: list = field(default_factory=list)
    rubric_score: float | None = None
    error: str = ""


class GitDir:
    """A git history for *worktree* kept in a separate directory the worker never sees."""

    def __init__(self, git_dir, worktree):
        self.args = ["git", "--git-dir", str(git_dir), "--work-tree", str(worktree),
                     "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                     "-c", "user.name=Vapula bench", "-c", "user.email=bench@vapula.invalid"]

    def __call__(self, *args):
        return subprocess.run([*self.args, *args], text=True, capture_output=True, check=True).stdout


def prepare(root):
    """A fresh fixture checkout under *root*: (workspace, git, base sha)."""
    workspace = Path(root) / "workspace"
    shutil.copytree(FIXTURE, workspace, ignore=shutil.ignore_patterns("__pycache__"))
    git = GitDir(Path(root) / "history.git", workspace)
    subprocess.run(["git", "init", "-q", "--bare", str(Path(root) / "history.git")], check=True)
    git("add", "-A")
    git("commit", "-q", "-m", "fixture")
    return workspace, git, git("rev-parse", "HEAD").strip()


def changes(git, base):
    """(files changed, diff text) of the checkout against *base*, without the fleet's notes."""
    git("add", "-A")
    exclude = [f":(exclude){name}" for name in NOT_CODE] + [":(exclude)**/__pycache__/**"]
    files = git("diff", "--cached", "--name-only", base, "--", ".", *exclude).split()
    diff = git("diff", "--cached", base, "--", ".", *exclude)
    return files, diff


def render_prompt(task, workspace):
    from vapula import prompts
    bead = {"title": task.title, "description": task.description, "acceptance": task.acceptance}
    return prompts.bead_prompt(repo=REPO, task_line=task.title, bead=bead, n=1, total=1,
                               done_titles=[], verify_command=bench_tasks.VERIFY_COMMAND,
                               new_repo=False, follow_ups=[], previous_failure=None,
                               workspace=workspace)


def judge_payload(task, model, diff, visible_ok, hidden_ok):
    items = "\n".join(f"{n}. {item}" for n, item in enumerate(task.rubric, 1))
    if len(diff) > DIFF_LIMIT:
        diff = diff[:DIFF_LIMIT] + "\n[diff truncated]"
    user = (f"Task: {task.title}\n{task.description}\nDone when: {task.acceptance}\n\n"
            f"Checklist:\n{items}\n\n"
            f"The task's tests {'passed' if visible_ok else 'failed'}. "
            f"A separate acceptance check {'passed' if hidden_ok else 'failed'}.\n\n"
            f"Diff:\n{diff or '(no change)'}")
    return {"model": model, "temperature": 0, "max_tokens": 1500,
            "messages": [{"role": "system", "content": JUDGE_PROMPT}, {"role": "user", "content": user}]}


def read_verdict(reply, rubric):
    """[(item, met, why)] from the judge's reply; ValueError when it is unusable."""
    content = reply["choices"][0]["message"]["content"] or ""
    content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL)
    match = re.search(r"\{.*\}", content, re.DOTALL)
    if not match:
        raise ValueError("the judge answered without JSON")
    entries = json.loads(match.group(0)).get("items")
    if not isinstance(entries, list) or len(entries) != len(rubric):
        raise ValueError(f"the judge graded {len(entries) if isinstance(entries, list) else 0} "
                         f"of {len(rubric)} items")
    return [{"item": item, "met": entry.get("met") is True, "why": str(entry.get("why", ""))[:300]}
            for item, entry in zip(rubric, entries)]


class Bench:
    """One bench run. The seams (launch, status, stop, verify, post) are the real fleet calls by default."""

    def __init__(self, *, endpoint, launch=None, status=None, stop=None, verify=None, post=None,
                 sleep=time.sleep, clock=time.monotonic, worker_seconds=WORKER_SECONDS):
        self.url, self.model = endpoint
        self.launch = launch or launch_local
        self.status = status or terminal_status
        self.stop = stop or stop_worker
        self.verify = verify or verify_isolated
        self.post = post or post_json
        self.sleep, self.clock, self.worker_seconds = sleep, clock, worker_seconds

    def run(self, task):
        with tempfile.TemporaryDirectory(prefix="vapula-bench-", ignore_cleanup_errors=True) as root:
            workspace, git, base = prepare(root)
            prompt = render_prompt(task, workspace)
            run = Run(task.id, task.kind, hashlib.sha256(prompt.encode()).hexdigest())
            started = self.clock()
            try:
                run.status = self.work(workspace, prompt)
            except Exception as exc:  # noqa: BLE001 - one failed launch is a failed run, not a failed bench
                run.status, run.error = "ERROR", f"worker: {exc}"[:500]
            run.seconds = round(self.clock() - started, 1)
            self.score(run, task, workspace, git, base)
            return run

    def work(self, workspace, prompt):
        worker = self.launch(workspace, prompt)
        try:
            deadline = self.clock() + self.worker_seconds
            while True:
                status = self.status(worker)
                if status:
                    return status
                if self.clock() >= deadline:
                    return "TIMEOUT"
                self.sleep(POLL_SECONDS)
        finally:
            self.stop(worker)

    def score(self, run, task, workspace, git, base):
        run.needs_owner = (workspace / ".fleet-needs-owner.md").exists()
        run.files, diff = changes(git, base)
        run.visible_ok, _ = self.verify(workspace, bench_tasks.VERIFY_COMMAND)
        tests = workspace / "tests"
        if tests.is_symlink() or (tests.exists() and not tests.is_dir()):
            run.hidden_ok, output = False, "tests/ is not a plain directory; the hidden check was not run"
        else:
            tests.mkdir(exist_ok=True)
            hidden = tests / HIDDEN_NAME
            if hidden.is_symlink() or hidden.exists():
                hidden.unlink()  # the worker cannot pre-empt the check by writing its file name
            shutil.copyfile(CHECKS / f"{task.id}.py", hidden)
            run.hidden_ok, output = self.verify(workspace, bench_tasks.VERIFY_COMMAND)
        run.hidden_output = output[-OUTPUT_TAIL:]
        try:
            reply = self.post(self.url.rstrip("/") + "/chat/completions",
                              judge_payload(task, self.model, diff, run.visible_ok, run.hidden_ok))
            run.rubric = read_verdict(reply, task.rubric)
            run.rubric_score = round(sum(item["met"] for item in run.rubric) / len(run.rubric), 2)
        except Exception as exc:  # noqa: BLE001 - an unusable verdict leaves the score empty, not the run
            run.error = (run.error + "; " if run.error else "") + f"judge: {exc}"[:300]


# --- The real fleet calls ----------------------------------------------------


def launch_local(workspace, prompt):
    from fleet import isolation, launch
    from fleet import settings as fleet_settings
    settings = fleet_settings.current(create=False)
    agent = settings.ticket_agent(TIER)
    engine = settings.engine_for(agent, TIER) if agent else None
    if engine is None:
        raise launch.MissingAgentEngine("no active settings agent takes local tickets")
    isolation.make_worker_writable(workspace)
    worker, _ = launch.start(str(workspace), prompt, TIER, settings={}, name=isolation.new_eval_name(),
                             engine=engine)
    return worker


def terminal_status(worker):
    from fleet import isolation
    return isolation.terminal_status(worker)


def stop_worker(worker):
    from fleet import launch
    launch.stop_and_revoke(worker.container)


def verify_isolated(workspace, command):
    from fleet import isolation
    return isolation.verify(workspace, command, timeout_seconds=VERIFY_SECONDS)


def post_json(url, payload):
    from fleet import review_mining
    return review_mining._post(url, payload, JUDGE_SECONDS)


def local_endpoint():
    from fleet import review_mining
    return review_mining.local_endpoint()


# --- Results -----------------------------------------------------------------


def summary(runs):
    """Per task: runs, hidden-check pass rate, mean rubric score."""
    out = {}
    for run in runs:
        entry = out.setdefault(run["task"], {"runs": 0, "hidden_passed": 0, "scores": []})
        entry["runs"] += 1
        entry["hidden_passed"] += bool(run["hidden_ok"])
        if run["rubric_score"] is not None:
            entry["scores"].append(run["rubric_score"])
    return {task: {"runs": e["runs"], "hidden_rate": round(e["hidden_passed"] / e["runs"], 2),
                   "rubric": round(sum(e["scores"]) / len(e["scores"]), 2) if e["scores"] else None}
            for task, e in out.items()}


def compare(old, new):
    """(lines, regressed) comparing two results files' summaries."""
    lines, regressed = [], False
    before, after = old["summary"], new["summary"]
    for task in sorted(set(before) | set(after)):
        a, b = before.get(task), after.get(task)
        if a is None or b is None:
            lines.append(f"{task}: only in the {'new' if a is None else 'old'} results")
            continue
        worse = b["hidden_rate"] < a["hidden_rate"] or (
            a["rubric"] is not None and b["rubric"] is not None and a["rubric"] - b["rubric"] > REGRESSION_DROP)
        regressed |= worse
        lines.append(f"{task}: hidden check {a['hidden_rate']:.0%} -> {b['hidden_rate']:.0%}, "
                     f"rubric {a['rubric']} -> {b['rubric']}{'  WORSE' if worse else ''}")
    return lines, regressed


def controller_commit():
    """The controller commit the bench ran: its own checkout's HEAD, else, when it runs from a
    copy against a deployed controller (controller host, vap-c9sx), the commit in that controller's
    DEPLOYED.json, beside the fleet package it imported. "" when neither says."""
    try:
        return subprocess.run(["git", "-C", str(HERE), "rev-parse", "HEAD"], text=True,
                              capture_output=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        pass
    import fleet
    try:
        stamp = json.loads((Path(fleet.__file__).resolve().parent.parent / "DEPLOYED.json").read_text())
    except (OSError, ValueError):
        return ""
    commit = stamp.get("commit") if isinstance(stamp, dict) else None
    return commit if isinstance(commit, str) else ""


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m evals.bench", description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    run_parser = commands.add_parser("run", help="run the bench on the local model")
    run_parser.add_argument("--out", required=True, help="results JSON to write")
    run_parser.add_argument("--task", action="append", help="run only this task (repeatable)")
    run_parser.add_argument("--repeat", type=int, default=1, help="runs per task (the local model varies)")
    compare_parser = commands.add_parser("compare", help="compare two results files")
    compare_parser.add_argument("old")
    compare_parser.add_argument("new")
    args = parser.parse_args(argv)

    if args.command == "compare":
        lines, regressed = compare(json.loads(Path(args.old).read_text()), json.loads(Path(args.new).read_text()))
        print("\n".join(lines))
        return 1 if regressed else 0

    endpoint = local_endpoint()
    if endpoint is None:
        print("no free local model: FLEET_OPENCODE_BASE_URL must reach only loopback or private "
              "addresses and must not be the subscription broker", file=sys.stderr)
        return 2
    bench = Bench(endpoint=endpoint)
    runs = []
    for task in bench_tasks.by_id(args.task):
        for attempt in range(max(1, args.repeat)):
            run = bench.run(task)
            runs.append(asdict(run))
            print(f"{task.id} #{attempt + 1}: {run.status}, tests {'ok' if run.visible_ok else 'failed'}, "
                  f"hidden check {'ok' if run.hidden_ok else 'failed'}, rubric {run.rubric_score}"
                  f"{', ' + run.error if run.error else ''}", flush=True)
    result = {"commit": controller_commit(), "model": endpoint[1], "tier": TIER,
              "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "runs": runs, "summary": summary(runs)}
    Path(args.out).write_text(json.dumps(result, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
