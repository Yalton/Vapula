"""The live check in maintenance: noticing host breakage and proving fixes.

Live checks never run inside the scan's ordinary deadline. The scanner's
live phase (agent-fleet-scan.py, after dispatch) runs at most one live job
per scan under its own alarm: a pending proof first, otherwise one due
detection. Everything here is what that phase calls.

Noticing (upkeep spec, "Noticing problems"): once per upkeep period, an
enrolled repository with a scenario runs it against the newest stable Docker
Engine (`detect`). Only a scenario that really ran and failed is host
breakage; a run that failed on our side is deferred with backoff, and a
repository that cannot be set up is a note.

Proving ("Proving fixes"): every maintenance candidate in a repository with a
scenario, and every host-breakage fix, must pass the scenario at both ends of
the supported range (`prove`) before it is published, merged as a refreshed
head or pushed as a conflict resolution. The scenario comes from the policy
on the protected default branch, and nothing under the scenario script's
directory may change with the candidate (`scope`), so a candidate cannot
prove itself with a scenario it rewrote. Only host-breakage fixes may change
Dockerfiles, and a host end-of-support fix only the image tags of their FROM
lines (`base_image_change`); when they do it is recorded for the pull request.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path, PurePosixPath
import subprocess

from . import eol, live_check, maintenance, maintenance_host, maintenance_scenario

SOURCE = "live check"
# Evidence and refusals carry the end of the run's log, where the failure is.
LOG_TAIL_CHARS = 4000
REFUSAL_LOG_CHARS = 1500
NO_CYCLE = "no supported docker-engine cycle in the policy range"
# For the pull request of a host end-of-support fix in a repository without one.
NO_SCENARIO = "No live check: no scenario."
DRY_RUN_NOTE = "live check skipped in dry run"
# A deferred live job (ours failed) waits 1 h, then 4 h, then 24 h between tries.
# agent-fleet-watchdog.py keeps a copy, so a waiting proof is not reported stalled.
BACKOFF_SECONDS = (3600, 4 * 3600, 24 * 3600)

# Proof.status values.
PASSED = "passed"
# No live check applies: the repository has no scenario.
NONE = "none"
# The candidate failed the scenario, could not be set up, or changed what it
# may not: a repair's job.
REFUSED = "refused"
# No repair can make it provable (no scenario for a host-breakage fix, no
# supported engine cycle, an unreadable base): left for a human.
UNPROVABLE = "unprovable"
# Our side failed (Sysbox, a pull, a timeout, endoflife.date): retry later.
DEFERRED = "deferred"
# A scenario candidate's own scenario failed or could not be set up: it still
# goes to the owner, marked failing (prove_scenario).
FAILING = "failing"

# Detection.status values (besides DEFERRED).
FOUND, CLEAR, NOTE = "found", "clear", "note"


@dataclass(frozen=True)
class Proof:
    status: str
    detail: str
    # Dockerfiles a host-breakage fix changed, for its pull request.
    dockerfiles: tuple = ()
    # The end of the run's log, for a scenario candidate that did not pass.
    log: str = ""


@dataclass(frozen=True)
class Detection:
    status: str
    detail: str
    finding: object = None


def retry_at(deferrals, deferred_at):
    """When a job deferred `deferrals` times, last at `deferred_at` (ISO), may run again."""
    if not deferrals or not deferred_at:
        return None
    try:
        last = datetime.fromisoformat(deferred_at)
    except (TypeError, ValueError):
        return None
    delay = BACKOFF_SECONDS[min(int(deferrals), len(BACKOFF_SECONDS)) - 1]
    return last + timedelta(seconds=delay)


def backoff_due(deferrals, deferred_at, now):
    when = retry_at(deferrals, deferred_at)
    return when is None or now >= when


def declares_scenario(policy):
    return bool((policy or {}).get("scenario"))


def needs_proof(policy, kind):
    """Whether a maintenance candidate of `kind` must pass the live check."""
    return kind == "host_breakage" or declares_scenario(policy)


def _last_line(log):
    lines = [line for line in (log or "").splitlines() if line.strip()]
    return lines[-1].strip() if lines else "no output"


def _engine_range(policy, today, client):
    return live_check.matrix(policy, today, client or eol.client())


def detect(repo, commit, policy, clone_url, token, *, today=None, client=None):
    """One detection run: the scenario at the newest stable engine, at `commit`.

    FOUND carries a host_breakage finding whose evidence is the log tail.
    NOTE (the repository cannot be set up, or no engine cycle is in range)
    and CLEAR finish the period; DEFERRED (ours, including a scenario
    timeout) retries it with backoff.
    """
    from .maintenance_upkeep import HOST_BREAKAGE, UpkeepFinding
    scenario = (policy or {}).get("scenario")
    if not scenario:
        return Detection(CLEAR, "")
    try:
        ends = _engine_range(policy, today or date.today(), client)
    except Exception as exc:  # noqa: BLE001 - a feed outage is ours, retried later
        return Detection(DEFERRED, f"endoflife.date did not answer for docker-engine ({exc})")
    if ends is None:
        return Detection(NOTE, NO_CYCLE)
    newest = ends[1]
    with maintenance.pinned_checkout(clone_url, commit, token,
                                     "fleet-live-check-source-") as snapshot:
        result = live_check.run_scenario(snapshot, policy, newest)
    if result.passed:
        return Detection(CLEAR, f"live check passed on docker-engine {newest}")
    if result.host_breakage:
        return Detection(FOUND, f"live check failed on docker-engine {newest}", UpkeepFinding(
            HOST_BREAKAGE, live_check.COMPONENT, live_check.COMPONENT, newest,
            {"engine_version": result.engine_version, "image": live_check.dind_image(newest),
             "scenario": scenario["path"], "commit": commit,
             "log_tail": result.log[-LOG_TAIL_CHARS:]},
            SOURCE))
    if result.reason == live_check.SETUP:
        return Detection(NOTE, f"the scenario could not be set up on docker-engine {newest}: "
                               f"{_last_line(result.log)}")
    return Detection(DEFERRED, f"the live check on docker-engine {newest} did not finish: "
                               f"{_last_line(result.log)}")


def _base(root, base, scope_base):
    if not scope_base:
        return base
    merged = subprocess.run(["git", "-C", str(root), "merge-base", scope_base, "HEAD"],
                            capture_output=True, text=True)
    return merged.stdout.strip() if merged.returncode == 0 else None


def _dockerfile(path):
    return PurePosixPath(path).name.lower().startswith("dockerfile")


def base_image_change(workspace, base, component, *, scope_base=None):
    """(refusal, moves): whether the candidate changed Dockerfiles only in their base images.

    The rule for a host end-of-support fix of `component` (upkeep spec, "What
    a fix may change"): each changed Dockerfile may change only the image tag
    or digest of the FROM lines that declare `component`
    (maintenance_host.base_image_moves). A Dockerfile added, deleted or
    renamed is refused, and so is one outside the directories the host
    inventory reads, where the proof could not see the move. `moves` lists
    "path: old -> new".
    """
    root = Path(workspace)
    start = _base(root, base, scope_base)
    changed = subprocess.run(["git", "-C", str(root), "diff", "--name-status", "--no-renames",
                              "-z", start, "--"], capture_output=True, text=True) if start else None
    if changed is None or changed.returncode:
        return "cannot compare the candidate's Dockerfiles with its starting commit", []
    fields = [field for field in changed.stdout.split("\0") if field]
    moves = []
    for status, path in zip(fields[::2], fields[1::2]):
        if not _dockerfile(path):
            continue
        if status != "M" or (root / path).is_symlink():
            what = {"A": "adds", "D": "deletes"}.get(status, "replaces")
            return (f"an end-of-support fix may change only the base image of an existing "
                    f"Dockerfile, but it {what} {path}"), []
        folder = PurePosixPath(path).parent.as_posix()
        read = maintenance_host.DOCKERFILE_DIRECTORIES
        if (folder if folder != "." else "") not in read:
            return (f"{path} is outside the directories the host inventory reads "
                    f"({', '.join(name or '.' for name in read)}), so its base image "
                    "move cannot be proven"), []
        before = subprocess.run(["git", "-C", str(root), "show", f"{start}:{path}"],
                                capture_output=True)
        if before.returncode:
            return f"cannot read the starting {path}", []
        refusal, found = maintenance_host.base_image_moves(path, before.stdout,
                                                           (root / path).read_bytes(), component)
        if refusal:
            return refusal, []
        moves.extend(f"{path}: {move}" for move in found)
    return "", moves


def scope(workspace, policy, base, *, scope_base=None, required=False, base_image_of=""):
    """What the candidate may not change for its live proof; cheap, no containers.

    Returns a Proof: NONE (no live check applies), PASSED (scope is fine;
    `dockerfiles` lists Dockerfiles a host-breakage fix changed, or whose base
    image a host end-of-support fix moved), REFUSED or UNPROVABLE. `base` is
    the candidate's starting commit; on a refresh or a conflict merge
    `scope_base` narrows it to the merge base, as the dependency scope check
    does. `base_image_of` (the component of a host end-of-support fix) lets
    Dockerfiles move that component's base image only (base_image_change).
    """
    scenario = (policy or {}).get("scenario")
    if not scenario:
        if required:
            return Proof(UNPROVABLE, "host-breakage fixes need a scenario in .fleet.json "
                                     "to prove them")
        return Proof(NONE, "")
    root = Path(workspace)
    start = _base(root, base, scope_base)
    changed = subprocess.run(["git", "-C", str(root), "diff", "--name-only", "-z", start, "--"],
                             capture_output=True, text=True) if start else None
    if changed is None or changed.returncode:
        return Proof(UNPROVABLE, "cannot compare the candidate with its starting commit for "
                                 "the live check")
    paths = [name for name in changed.stdout.split("\0") if name]
    script = PurePosixPath(scenario["path"])
    folder = script.parent.as_posix()
    protected = [path for path in paths if path == script.as_posix()
                 or (folder not in ("", ".") and path.startswith(folder + "/"))]
    if protected:
        where = f"{folder}/" if folder not in ("", ".") else script.as_posix()
        return Proof(REFUSED, f"the candidate changes {', '.join(protected[:5])} in the "
                              f"live-check scenario's {where}; the scenario proves the fix "
                              "and may not change with it")
    dockerfiles = tuple(path for path in paths if _dockerfile(path))
    if dockerfiles and not required:
        if not base_image_of:
            return Proof(REFUSED, f"only host-breakage fixes may change Dockerfiles: "
                                  f"{', '.join(dockerfiles[:5])}")
        refusal, _ = base_image_change(root, start, base_image_of)
        if refusal:
            return Proof(REFUSED, refusal)
    return Proof(PASSED, "", dockerfiles)


def prove(workspace, policy, base, *, scope_base=None, required=False, base_image_of="",
          today=None, client=None):
    """Run the policy's scenario on a candidate at both ends of its engine range.

    The scope check runs first. The newest engine runs before the oldest:
    breakage shows there. Only the live phase calls this.
    """
    checked = scope(workspace, policy, base, scope_base=scope_base, required=required,
                    base_image_of=base_image_of)
    if checked.status != PASSED:
        return checked
    try:
        ends = _engine_range(policy, today, client)
    except Exception as exc:  # noqa: BLE001 - a feed outage is ours, retried later
        return Proof(DEFERRED, f"endoflife.date did not answer for docker-engine ({exc})")
    if ends is None:
        return Proof(UNPROVABLE, f"the live check cannot run: {NO_CYCLE}")
    oldest, newest = ends
    for cycle in dict.fromkeys((newest, oldest)):
        result = live_check.run_scenario(Path(workspace), policy, cycle)
        if result.passed:
            continue
        if result.reason == live_check.INFRASTRUCTURE:
            return Proof(DEFERRED, f"the live check on docker-engine {cycle} did not finish: "
                                   f"{_last_line(result.log)}")
        what = "failed" if result.host_breakage else "could not be set up"
        return Proof(REFUSED, f"the live-check scenario {what} on docker-engine {cycle}:\n"
                              f"{result.log[-REFUSAL_LOG_CHARS:]}")
    ends_text = newest if oldest == newest else f"{oldest} and {newest}"
    detail = f"Live check passed on docker-engine {ends_text}."
    if checked.dockerfiles:
        # The worker chose these names and the detail reaches the pull request:
        # fenced, with comments broken, like other worker text there.
        names = ", ".join(checked.dockerfiles).replace("<!--", "<!- -")
        detail += f" Dockerfiles changed:\n{maintenance_scenario.fence(names)}"
    return Proof(PASSED, detail, checked.dockerfiles)


def prove_scenario(workspace, policy, *, today=None, client=None):
    """Run a scenario candidate's own scenario once, at the newest stable engine.

    Used only for the enrollment candidate (maintenance_scenario), whose
    policy comes from the candidate itself. PASSED and FAILING (the scenario
    failed, could not be set up, or no engine cycle is in its range) both go
    to the owner; DEFERRED (ours) retries with backoff.
    """
    try:
        ends = _engine_range(policy, today, client)
    except Exception as exc:  # noqa: BLE001 - a feed outage is ours, retried later
        return Proof(DEFERRED, f"endoflife.date did not answer for docker-engine ({exc})")
    if ends is None:
        # The candidate's host list names docker-engine (maintenance_scenario
        # refuses one that does not), so its range left no supported cycle.
        return Proof(FAILING, f"the live check cannot run: {NO_CYCLE}")
    newest = ends[1]
    result = live_check.run_scenario(Path(workspace), policy, newest)
    if result.passed:
        return Proof(PASSED, f"passed on docker-engine {newest}.")
    if result.reason == live_check.INFRASTRUCTURE:
        return Proof(DEFERRED, f"the live check on docker-engine {newest} did not finish: "
                               f"{_last_line(result.log)}")
    what = "failed" if result.host_breakage else "could not be set up"
    return Proof(FAILING, f"the scenario {what} on docker-engine {newest}: "
                          f"{_last_line(result.log)}", log=result.log[-LOG_TAIL_CHARS:])
