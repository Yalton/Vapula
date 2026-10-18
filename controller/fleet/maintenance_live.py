"""The live check in maintenance: noticing host breakage and proving fixes.

Noticing (upkeep spec, "Noticing problems"): once per upkeep period, an
enrolled repository with a scenario runs it against the newest stable Docker
Engine. Only a scenario that really ran and failed is host breakage; a run
that failed on our side is a gap (the period is retried), and a repository
that cannot be set up is a note.

Proving ("Proving fixes"): every maintenance candidate in a repository with a
scenario, and every host-breakage fix, must pass the scenario at both ends of
the supported range before it is published or a refreshed head is merged.
The scenario comes from the policy on the protected default branch and its
script must be the one the candidate started from, so a candidate cannot
prove itself with a scenario it rewrote.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path
import subprocess

from . import eol, live_check, maintenance

SOURCE = "live check"
# Evidence and refusals carry the end of the run's log, where the failure is.
LOG_TAIL_CHARS = 4000
REFUSAL_LOG_CHARS = 1500
# Room a scan makes for both proof runs (two engines, one image pull) on top
# of the verifier's own timeout.
PROOF_SECONDS = 600

# Proof.status values.
PASSED = "passed"
# No live check applies: the repository has no scenario.
NONE = "none"
# The candidate failed the scenario, or could not be set up: a repair's job.
REFUSED = "refused"
# No repair can make it provable (no scenario for a host-breakage fix, no
# supported engine cycle, an unreadable base): left for a human.
UNPROVABLE = "unprovable"
# Our side failed (Sysbox, a pull, a timeout, endoflife.date): retry later.
DEFERRED = "deferred"


@dataclass(frozen=True)
class Proof:
    status: str
    detail: str


def _last_line(log):
    lines = [line for line in (log or "").splitlines() if line.strip()]
    return lines[-1].strip() if lines else "no output"


def live_host_breakage(context):
    """Upkeep producer: the scenario at the newest stable Docker Engine.

    One run per period. A scenario failure is a host_breakage finding whose
    evidence is the log tail; a setup failure is the repository's own problem
    (a note); an infrastructure failure, including a scenario timeout, is a
    gap that leaves the period unchecked.
    """
    from .maintenance_upkeep import HOST_BREAKAGE, UpkeepFinding, UpkeepGap
    policy = context.policy or {}
    scenario = policy.get("scenario")
    if not scenario:
        return []
    today = context.now.date() if context.now else date.today()
    ends = live_check.matrix(policy, today, eol.client(context.fetch))
    if ends is None:
        return [UpkeepGap("the scenario has no supported docker-engine cycle to run against",
                          blocks_period=False)]
    newest = ends[1]
    with maintenance.pinned_checkout(context.clone_url, context.commit, context.token,
                                     "fleet-live-check-source-") as snapshot:
        result = live_check.run_scenario(snapshot, policy, newest)
    if result.passed:
        return []
    if result.host_breakage:
        return [UpkeepFinding(
            HOST_BREAKAGE, live_check.COMPONENT, live_check.COMPONENT, newest,
            {"engine_version": result.engine_version, "image": live_check.dind_image(newest),
             "scenario": scenario["path"], "commit": context.commit,
             "log_tail": result.log[-LOG_TAIL_CHARS:]},
            SOURCE)]
    if result.reason == live_check.SETUP:
        return [UpkeepGap(f"the scenario could not be set up on docker-engine {newest}: "
                          f"{_last_line(result.log)}", blocks_period=False)]
    return [UpkeepGap(f"the live check on docker-engine {newest} did not finish: "
                      f"{_last_line(result.log)}")]


def declares_scenario(policy):
    return bool((policy or {}).get("scenario"))


def _base(root, base, scope_base):
    if not scope_base:
        return base
    merged = subprocess.run(["git", "-C", str(root), "merge-base", scope_base, "HEAD"],
                            capture_output=True, text=True)
    return merged.stdout.strip() if merged.returncode == 0 else None


def prove(workspace, policy, base, *, scope_base=None, required=False, today=None,
          client=None):
    """Run the policy's scenario on a candidate at both ends of its engine range.

    `policy` is the maintenance policy from the protected default branch.
    `base` is the candidate's starting commit; on a refresh `scope_base`
    (origin/<integration>) narrows it to the merge base, as the dependency
    scope check does. `required` makes a missing scenario UNPROVABLE rather
    than NONE (host-breakage fixes need one). The newest engine runs first:
    breakage shows there.
    """
    scenario = (policy or {}).get("scenario")
    if not scenario:
        if required:
            return Proof(UNPROVABLE, "host-breakage fixes need a scenario in .fleet.json "
                                     "to prove them")
        return Proof(NONE, "")
    root = Path(workspace)
    start = _base(root, base, scope_base)
    changed = subprocess.run(["git", "-C", str(root), "diff", "--name-only", "-z", start, "--",
                              scenario["path"]], capture_output=True, text=True) if start else None
    if changed is None or changed.returncode:
        return Proof(UNPROVABLE, "cannot compare the scenario script with the candidate's "
                                 "starting commit")
    if changed.stdout.strip("\0"):
        return Proof(REFUSED, f"the candidate changes the live-check scenario {scenario['path']}; "
                              "the scenario proves the fix and may not change with it")
    try:
        ends = live_check.matrix(policy, today, client or eol.client())
    except Exception as exc:  # noqa: BLE001 - a feed outage is ours, retried later
        return Proof(DEFERRED, f"endoflife.date did not answer for docker-engine ({exc})")
    if ends is None:
        return Proof(UNPROVABLE, "the scenario has no supported docker-engine cycle to run "
                                 "against")
    oldest, newest = ends
    for cycle in dict.fromkeys((newest, oldest)):
        result = live_check.run_scenario(root, policy, cycle)
        if result.passed:
            continue
        if result.reason == live_check.INFRASTRUCTURE:
            return Proof(DEFERRED, f"the live check on docker-engine {cycle} did not finish: "
                                   f"{_last_line(result.log)}")
        what = "failed" if result.host_breakage else "could not be set up"
        return Proof(REFUSED, f"the live-check scenario {what} on docker-engine {cycle}:\n"
                              f"{result.log[-REFUSAL_LOG_CHARS:]}")
    ends_text = newest if oldest == newest else f"{oldest} and {newest}"
    return Proof(PASSED, f"Live check passed on docker-engine {ends_text}.")
