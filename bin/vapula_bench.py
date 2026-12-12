"""`vapula bench`: run Vapula's benchmark suites and read their results
(/api/v1/bench/*). A suite replays past beads, each pinned to the commit
before its accepted fix, and a task passes when the accepted tests pass on
the agent's result. Loaded by bin/vapula; standard library only."""
from __future__ import annotations

import json


def add_parser(commands, get, post):
    benching = commands.add_parser("bench", help="run benchmark suites and read their results")
    cmds = benching.add_subparsers(dest="bench_command", required=True)
    b_suites = cmds.add_parser("suites", help="list the suites and their configurations")
    b_suites.add_argument("--json", action="store_true", help="print the API's JSON")
    b_suites.set_defaults(run=lambda args: bench_suites(args, get))
    b_start = cmds.add_parser(
        "start", help="queue every task of SUITE for CONFIGURATION",
        description="Queue every task of SUITE on the agent CONFIGURATION names. Benchmark tasks wait "
                    "behind all real work and never push or open a PR. A configuration that runs a hosted "
                    "Claude or Codex model costs money: it needs the owner's OK and --allow-paid.")
    b_start.add_argument("suite")
    b_start.add_argument("configuration")
    b_start.add_argument("--allow-paid", action="store_true", help="the owner has approved a paid run")
    b_start.set_defaults(run=lambda args: bench_start(args, post))
    b_results = cmds.add_parser("results", help="pass counts per run, newest first")
    b_results.add_argument("--run", dest="run_id", default="", help="one run's tasks")
    b_results.add_argument("--json", action="store_true", help="print the API's JSON")
    b_results.set_defaults(run=lambda args: bench_results(args, get))


def bench_suites(args, get):
    body = get("bench/suites")
    if args.json:
        print(json.dumps(body, indent=2))
        return
    for suite in body.get("suites") or []:
        configs = ", ".join(c.get("name", "") for c in suite.get("configurations") or [])
        line = f"{suite.get('name')}  {suite.get('tasks')} tasks  configurations: {configs}"
        if suite.get("invalid"):
            line += f"  INVALID: {suite['invalid']}"
        print(line)


def bench_start(args, post):
    body = post("bench/runs", {"suite": args.suite, "configuration": args.configuration,
                               "allow_paid": args.allow_paid})
    print(f"run {body.get('run_id')}: {body.get('tasks')} tasks of {body.get('suite')} queued on "
          f"{body.get('configuration')}; see `vapula bench results --run {body.get('run_id')}`")


def bench_results(args, get):
    body = get("bench/runs", {"run": args.run_id} if args.run_id else None)
    if args.json:
        print(json.dumps(body, indent=2))
        return
    runs = body.get("runs") or []
    if not runs:
        print("no benchmark runs")
        return
    for run in runs:
        print(f"{run.get('run_id')}  {run.get('suite')}/{run.get('configuration')}  "
              f"passed {run.get('passed')}/{run.get('tasks')}  failed {run.get('failed')}  "
              f"errors {run.get('errors')}  queued {run.get('queued')}  {run.get('seconds')}s  "
              f"release {run.get('release') or '?'}")
    if args.run_id:
        for r in body.get("results") or []:
            took = r["ended_at"] - r["started_at"] if r.get("started_at") and r.get("ended_at") else 0
            print(f"  {r.get('task_id')}  {r.get('outcome')}  verify {r.get('verify_state') or '-'}  "
                  f"{took}s  model {r.get('model') or '-'}")
            if r.get("detail"):
                print("    " + r["detail"].strip().replace("\n", "\n    ")[:600])
