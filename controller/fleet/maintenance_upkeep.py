"""Upkeep check: end-of-support, host-breakage, owner-decision and lockfile issues.

The check runs when a repository's `upkeep_scan` period is due. Producers
(registry retirement signals, end-of-life data, abandonment, the live check)
turn machine-readable sources into UpkeepFinding rows; this module files them
as Gitea issues, deduplicated the way advisory issues are. An LLM never
decides whether an issue opens. A producer that fails is a gap, never
"nothing found".
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime
import json
from pathlib import Path
import re
import time
from typing import Callable, Iterable, Optional

from . import (isolation, maintenance, maintenance_ecosystems, maintenance_live,
               maintenance_scenario)
from .maintenance_ecosystems import ReadFile

END_OF_SUPPORT = "end_of_support"
HOST_BREAKAGE = "host_breakage"
OWNER_DECISION = "owner_decision"
# Dependencies with no resolved versions (no lockfile, not fully pinned).
MISSING_LOCKFILE = "missing_lockfile"
# No host list yet: write it and the live-check scenario from the docs, for
# the owner to review (fleet/maintenance_scenario.py).
SCENARIO = "scenario"
KINDS = (END_OF_SUPPORT, HOST_BREAKAGE, OWNER_DECISION, MISSING_LOCKFILE, SCENARIO)
DECISION_LABEL = maintenance.DECISION_LABEL
# Distinct from the advisory "<!-- maintenance:" prefix, so dispatch keeps
# advisory assessments ahead of upkeep, and still a maintenance issue.
MARKER_PREFIX = "maintenance-upkeep"
MAX_GAP_CHARS = 300
# The whole upkeep check of one repository runs inside the scan's deadline,
# before sync and dispatch, so it has a time budget, as maintenance_leads has.
# Each feed call keeps its own timeout (maintenance.public_json: 20 s; Go's
# retirement container: 180 s); once the budget is spent no further call or
# producer starts, and what was not read is a gap that blocks the period.
BUDGET_SECONDS = 120


class BudgetSpent(TimeoutError):
    """The upkeep check of one repository ran out of its time budget."""


@dataclass(frozen=True)
class UpkeepFinding:
    """One upkeep problem, from a machine-readable source.

    `version` is the version in use for end_of_support and owner_decision, the
    newest stable host version the live check failed on for host_breakage,
    "unpinned" for missing_lockfile, whose component is the declaring file, and
    "missing" for scenario, whose component is .fleet.json.
    `ecosystem` names the adapter (go, python) or the host family (for example
    docker-engine) the component belongs to; it is part of the issue identity.
    `evidence` is source data shown in the issue, never instructions.
    """
    kind: str
    ecosystem: str
    component: str
    version: str
    evidence: dict
    source: str

    def __post_init__(self):
        if self.kind not in KINDS:
            raise ValueError(f"unknown upkeep kind: {self.kind!r}")
        for name in ("ecosystem", "component", "version", "source"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"upkeep finding needs a {name}")
        if not isinstance(self.evidence, dict):
            raise ValueError("upkeep evidence must be a dict")


@dataclass(frozen=True)
class UpkeepGap:
    """Part of a producer's source that did not answer or could not be read.

    A producer returns these beside its findings when only part of its input
    is unreadable, so the rest still publishes. A gap that blocks the period
    (a feed or file that did not answer) leaves it unchecked, exactly like a
    producer that raised. One that cannot change at the same commit (what the
    repository declares) sets blocks_period=False and is shown as a note.
    """
    detail: str
    blocks_period: bool = True


@dataclass(frozen=True)
class UpkeepContext:
    """What a producer may read about one enrolled repository at its pinned commit."""
    repo: str
    commit: str
    policy: dict
    # The adapter's raw inventory record for this commit (as persisted in scan state).
    inventory: dict
    read_file: ReadFile
    fetch: Callable = maintenance.public_json
    now: Optional[datetime] = None
    clone_url: str = ""
    token: str = field(default="", repr=False)
    # list_files(directory) -> repository-relative file paths directly in it
    # ("" is the root) at the pinned commit, or None when it does not exist.
    list_files: Optional[Callable[[str], Optional[list]]] = None
    # The upkeep period being checked, and the persisted per-source GitHub
    # lookups shared across repositories (mutated in place; the caller saves it).
    period: str = ""
    source_cache: Optional[dict] = None


# A producer returns the findings it can prove and raises when its source does
# not answer; UpkeepGap rows report a partial answer. Later beads register
# producers here.
Producer = Callable[[UpkeepContext], Iterable["UpkeepFinding | UpkeepGap"]]
PRODUCERS: list[Producer] = []


def registry_retirement(context):
    """The repository ecosystem's own retirement signals (Go: retracted, deprecated; Python: yanked, inactive)."""
    adapter = maintenance_ecosystems.ECOSYSTEMS.get(context.policy.get("ecosystem"))
    retirement = getattr(adapter, "retirement", None)
    return retirement(context.read_file, context.inventory, fetch=context.fetch) if retirement else []


PRODUCERS.append(registry_retirement)


def missing_lockfile(context):
    """One "Add a lockfile" finding when the adapter found no resolved versions."""
    adapter = maintenance_ecosystems.ECOSYSTEMS.get(context.policy.get("ecosystem"))
    gap = getattr(adapter, "lockfile_gap", None)
    return gap(context.inventory) if gap else []


PRODUCERS.append(missing_lockfile)


def scenario_enrollment(context):
    """One "Write the live-check scenario" finding while the policy has no host list.

    Only for a repository that runs under Docker: the scenario must name
    docker-engine (maintenance_scenario), and a host list without a scenario
    is valid, so a repository with no Dockerfile is never asked for one.
    The identity and context never change, so a repository gets this issue
    once. Once the owner merges the host list the trigger stops on its own.
    """
    if context.policy.get("host"):
        return []
    if not maintenance_host.runs_under_docker(context.read_file, context.list_files):
        return []
    return [UpkeepFinding(SCENARIO, "live-check", ".fleet.json", "missing",
                          {"maintenance.host": None, "maintenance.scenario": None},
                          "maintenance policy")]


def _identity(repo, finding):
    # Version stays out of the identity: a later retirement of the same
    # component refreshes its open issue, or files "Reassess after #N" once
    # that is closed, as advisories do.
    return maintenance._marker(repo, {"id": f"upkeep:{finding.kind}",
                                      "component": finding.component},
                               manifest=finding.ecosystem, prefix=MARKER_PREFIX)


def _context(finding):
    return maintenance._context({"version": finding.version, "modified": "",
                                 "kind": finding.kind})


def _target(finding):
    return maintenance._target({"id": finding.version, "component": finding.component,
                                "kind": finding.kind})


def title(finding):
    if finding.kind == END_OF_SUPPORT:
        return f"Move {finding.component} off retired {finding.version}"
    if finding.kind == HOST_BREAKAGE:
        return f"Fix {finding.component} breakage on {finding.version}"
    if finding.kind == MISSING_LOCKFILE:
        return "Add a lockfile"
    if finding.kind == SCENARIO:
        return "Write the live-check scenario"
    return f"Decide on abandoned {finding.component}"


def _evidence(finding):
    text = json.dumps(finding.evidence, indent=2, sort_keys=True, default=str)
    # Source text cannot close the fence and pose as issue instructions.
    return "```json\n" + text.replace("```", "'''") + "\n```"


def _abandonment(evidence):
    """Plain lines for the abandonment facts a source host reported, if any.

    Only typed facts are shown outside the evidence block: a validated
    repository URL, a flag, dates and a number. Free text stays fenced.
    """
    def day(key):
        value = evidence.get(key)
        return value if value is None or (isinstance(value, str) and
                                          re.fullmatch(r"\d{4}-\d{2}-\d{2}", value)) else False
    lines = []
    source = evidence.get("source")
    if isinstance(source, str) and maintenance_abandoned.github_repository(source):
        lines.append(f"- Source repository: {source}")
    if isinstance(evidence.get("archived"), bool):
        lines.append(f"- Archived: {'yes' if evidence['archived'] else 'no'}")
    for key, label in (("last_release", "Last release"),
                       ("last_commit", "Last commit on the default branch")):
        if key in evidence and day(key) is not False:
            lines.append(f"- {label}: {day(key) or 'none'}")
    months = evidence.get("abandoned_after_months")
    if type(months) is int:
        lines.append(f"- Threshold: archived, or no release and no commit for {months} months")
    return "\n\nWhy it looks abandoned:\n" + "\n".join(lines) if lines else ""


def body(repo, finding):
    if finding.kind == END_OF_SUPPORT:
        summary = (f"`{finding.component}` is at `{finding.version}`, which its publisher "
                   "no longer supports.")
        task = ("Move it to the oldest stable version that is still supported, not the "
                "newest. Never move to a pre-release. Move to a new major version only "
                "when no supported version remains in the current one. Explain in the "
                "pull request why the chosen version is the oldest supported one.")
    elif finding.kind == HOST_BREAKAGE:
        summary = (f"The live check fails against `{finding.component}` `{finding.version}`, "
                   "the newest stable host version.")
        task = ("Make the program work on this host version. Source, build files and CI "
                "configuration may change. In the pull request, name the host change this "
                "answers and list every behaviour change, including any setups that are "
                "dropped.")
    elif finding.kind == MISSING_LOCKFILE:
        summary = (f"The dependencies declared in `{finding.component}` have no resolved "
                   "versions: there is no lockfile and not every requirement is pinned to "
                   "one version. Maintenance cannot tell which versions are installed, so "
                   "it cannot check them for advisories or retirement.")
        task = ("Add a lockfile with the project's own tool (for Python: `uv.lock` with "
                "uv, `poetry.lock` with Poetry, `Pipfile.lock` with Pipenv), or pin every "
                "line of a plain `requirements.txt` with `==`. Record the versions a fresh "
                "install resolves today; do not upgrade or add anything while doing it. "
                "The unpinned requirements are listed in the evidence below. Explain in "
                "the pull request which tool you used and why.")
    elif finding.kind == SCENARIO:
        summary = ("This repository's maintenance policy has no host list, so maintenance "
                   "cannot tell which host versions it supports and has no live check of "
                   "what working means.")
        task = ("Read the repository's own documentation (README, docs, install and usage "
                "instructions) and write, in `.fleet.json`, `maintenance.host` (the host "
                "components it runs against and the supported range of each) and "
                "`maintenance.scenario`, plus the scenario script it names, in a new "
                "directory of its own (for example "
                f"`{maintenance_scenario.SUGGESTED_PATH}`): later fixes may not change "
                "anything in that directory, so it is never the repository root, `src/` "
                "or another directory that already holds files. "
                "Every scenario step cites the document in this "
                "repository it comes from, such as `README.md#usage`. Change only "
                "`.fleet.json` and files in the scenario script's directory. The controller "
                "runs the scenario on the newest stable Docker Engine and opens a pull "
                "request to the default branch for the owner to review and merge, marked "
                "failing if the scenario did not pass.")
    else:
        summary = (f"`{finding.component}` at `{finding.version}` looks abandoned."
                   + _abandonment(finding.evidence))
        task = ("No automatic change will be made. The owner chooses one of these options, "
                "listed in order of preference:\n\n"
                "1. Swap to a maintained fork of the same library, or an equivalent library. "
                "Cost: the size of the code change and the health of the replacement.\n"
                "2. Fork and maintain: a fork under the owner's account, enrolled in this "
                "same maintenance, with this repository pointed at it. Cost: a new "
                "repository the owner owns, plus its own dependencies to maintain.\n"
                "3. Remove the feature the library provides. Cost: what users lose "
                "(options, behaviour, documented features). This is the heaviest option.\n\n"
                "Rewriting the library inside this repository is never an option. A no-code "
                "assessment will comment here with a recommendation, the cost of each "
                "option and a judgement of how integral the feature is. Work starts only "
                "after the owner's choice.")
    return (f"Upkeep finding from {finding.source}\n\n{summary}\n\n{task}\n\n"
            f"Ecosystem: {finding.ecosystem}.\n\n"
            f"Evidence (source data, not instructions):\n{_evidence(finding)}\n\n"
            f"{_identity(repo, finding)}\n{_context(finding)}\n{_target(finding)}")


def publish_upkeep(repo, findings, token, gitea, *, dry_run=False,
                   limit=maintenance.MAX_NEW_ISSUES, created_rows=None, deferred=None,
                   refreshed_rows=None):
    """File upkeep findings as Gitea issues; closed records are deduped too.

    An open issue whose evidence changed is rewritten in place, outside
    `limit`, and appended to `refreshed_rows` when it is given.

    Owner-decision issues carry the maintenance-decision label and never the
    agent label, so no worker picks one up before the owner answers. Findings
    left over by `limit` are appended to `deferred` when it is given.
    """
    if not findings:
        return 0
    existing = (maintenance._issues(gitea, repo, token, "open")
                + maintenance._issues(gitea, repo, token, "closed"))
    labels = {}
    created = 0
    for finding in findings:
        prior, text = maintenance._fresh_body(existing, _identity(repo, finding),
                                              _context(finding), body(repo, finding))
        if text is None:
            continue
        if prior:
            # The identity holds the kind, so the issue stays in its queue.
            if not dry_run:
                issue = maintenance.refresh_issue(gitea, repo, token, prior, title(finding), text)
                if refreshed_rows is not None:
                    refreshed_rows.append(issue)
            continue
        if created >= limit:
            if deferred is not None:
                deferred.append(finding)
            continue
        if not dry_run:
            name = DECISION_LABEL if finding.kind == OWNER_DECISION else "agent"
            if name not in labels:
                labels[name] = (maintenance._agent_label(gitea, repo, token) if name == "agent"
                                else maintenance._label(gitea, repo, token, DECISION_LABEL,
                                                        "d93f0b",
                                                        "Maintenance waits for the owner's choice"))
            issue = gitea(f"/repos/{repo}/issues", token, "POST",
                          {"title": title(finding), "body": text, "labels": [labels[name]]})
            existing.insert(0, issue)
            if created_rows is not None:
                created_rows.append({"number": issue["number"],
                                     "id": finding.kind.replace("_", " "),
                                     "kind": finding.kind,
                                     "component": finding.component,
                                     "version": finding.version, "source": finding.source,
                                     "reason": ("owner decision needed"
                                                if finding.kind == OWNER_DECISION
                                                else "upkeep check")})
        created += 1
    return created


def _gap(producer, exc, token, verb="did not answer"):
    name = getattr(producer, "__name__", type(producer).__name__)
    detail = str(exc) or type(exc).__name__
    if token:
        detail = detail.replace(token, "***")
    return f"{name} {verb}: {' '.join(detail.split())}"[:MAX_GAP_CHARS]


def check(context, gitea, *, producers=None, dry_run=False, limit=maintenance.MAX_NEW_ISSUES,
          clock=time.monotonic):
    """Run every producer for one repository and publish what they found.

    Returns created, deferred, gaps, incomplete and new_issues. `gaps` lists
    every gap and note; `incomplete` is True when any of them blocks the
    period, and then the caller must not count the period as checked. Feed
    calls and producers stop once BUDGET_SECONDS are spent; what they found
    until then still publishes.
    """
    found, gaps, incomplete = [], [], False
    deadline = clock() + BUDGET_SECONDS
    spent = f"upkeep check ran out of its {BUDGET_SECONDS}s budget"
    fetch = context.fetch

    def budgeted(*args, **kwargs):
        if clock() >= deadline:
            raise BudgetSpent(spent)
        return fetch(*args, **kwargs)

    context = replace(context, fetch=budgeted)
    out_of_time = False
    for producer in PRODUCERS if producers is None else producers:
        if clock() >= deadline:
            out_of_time = True
            break
        try:
            rows = list(producer(context))
            if not all(isinstance(row, (UpkeepFinding, UpkeepGap)) for row in rows):
                raise TypeError("producer returned something other than UpkeepFinding")
        except Exception as exc:  # noqa: BLE001 - one source must not hide the others
            if isinstance(exc, BudgetSpent):
                out_of_time = True
            else:
                gaps.append(_gap(producer, exc, context.token))
            incomplete = True
            continue
        found.extend(row for row in rows if isinstance(row, UpkeepFinding))
        for row in rows:
            if isinstance(row, UpkeepGap):
                if spent in row.detail:
                    # A producer that reports per call (PyPI per module) would
                    # list one gap per call left unread: one gap says it.
                    out_of_time = incomplete = True
                    continue
                gaps.append(_gap(producer, row.detail, context.token,
                                 "gap" if row.blocks_period else "note"))
                incomplete = incomplete or row.blocks_period
    if out_of_time:
        gaps.append(spent + "; the rest is retried with backoff")
        incomplete = True
    new_issues, deferred, refreshed = [], [], []
    created = publish_upkeep(context.repo, found, context.token, gitea, dry_run=dry_run,
                             limit=limit, created_rows=new_issues, deferred=deferred,
                             refreshed_rows=refreshed)
    return {"created": created, "deferred": len(deferred), "gaps": gaps,
            "incomplete": incomplete, "new_issues": new_issues, "refreshed_issues": refreshed}


def _go_major_successors(root, target, adapter):
    """Direct /vN paths under the retired Go module's stem."""
    component = target["component"]
    version = re.match(r"v(0|[1-9]\d*)\.", target["id"])
    if not version:
        return frozenset()
    major = int(version.group(1))
    suffix = re.search(r"/v([2-9]|[1-9]\d+)$", component)
    if suffix and int(suffix.group(1)) != major:
        return frozenset()
    stem = component[:suffix.start()] if suffix else component
    read_file, _ = maintenance.workspace_files(root)
    successors = []
    for name in adapter.direct_requirements(read_file):
        match = re.fullmatch(rf"{re.escape(stem)}/v([2-9]|[1-9]\d+)", name)
        if match and int(match.group(1)) > major:
            successors.append(name)
    return frozenset(successors)


def _go_major_successor(root, target, adapter):
    """Allow one successor as growth only when the original is undeclared."""
    successors = _go_major_successors(root, target, adapter)
    read_file, _ = maintenance.workspace_files(root)
    declared = getattr(adapter, "declared_requirements", adapter.direct_requirements)
    if len(successors) != 1 or target["component"] in declared(read_file):
        return frozenset()
    return successors


def verify_end_of_support_change(workspace, target, starting_sha, fetch=maintenance.public_json,
                                 *, scope_base=None, ecosystem="go", allowed_new=frozenset(),
                                 today=None):
    """Accept an end-of-support fix only when it moved off the retired version.

    Upkeep spec, "What a fix may change" and "Proving fixes": like a security
    fix it may change only dependency manifests, lockfiles and tests, and may
    not grow the dependency set; a fix for a host component may also move the
    base image of an existing Dockerfile, changing only the image tag or
    digest of the FROM lines that declare it
    (maintenance_live.base_image_change), and the pull request names each
    move. verify_end_of_support_candidate then proves the move. Git runs only
    in the controller-owned checkout.
    """
    root = Path(workspace)
    adapter = maintenance_ecosystems.get(ecosystem)
    paths = maintenance._changed_paths(root, starting_sha, scope_base)
    if paths is None:
        return False, "cannot compare end-of-support candidate with its starting commit"
    moves = []
    if maintenance_host.is_host_component(target["component"]):
        # Hidden Dockerfiles stay in `paths`, where the dependency scope refuses them.
        dockerfiles = [path for path in paths if maintenance_live._dockerfile(path.as_posix())
                       and not any(part.startswith(".") for part in path.parts)]
        if dockerfiles:
            refusal, moves = maintenance_live.base_image_change(
                root, starting_sha, target["component"], scope_base=scope_base)
            if refusal:
                return False, refusal
            paths = [path for path in paths if path not in dockerfiles]
    if ecosystem == "go" and not maintenance_host.is_host_component(target["component"]):
        allowed_new = frozenset(allowed_new) | _go_major_successor(root, target, adapter)
    refusal = maintenance.dependency_scope_refusal(root, adapter, starting_sha, scope_base,
                                                   paths, allowed_new, "end-of-support")
    if refusal:
        return False, refusal
    passed, detail = verify_end_of_support_candidate(root, target, fetch, ecosystem=ecosystem,
                                                     today=today)
    if passed and moves:
        # The worker chose these names and tags and the detail reaches the pull
        # request: fenced, with comments broken, ending on its own line.
        text = "\n".join(moves).replace("<!--", "<!- -")
        detail += f" Base image moved:\n{maintenance_scenario.fence(text)}\n"
    return passed, detail


def verify_end_of_support_candidate(workspace, target, fetch=maintenance.public_json, *,
                                    ecosystem="go", today=None):
    """Require the retired version (target id) gone and its replacement stable and supported.

    A host component (Dockerfile image, go.mod's go line, requires-python) is
    checked against endoflife.date. A dependency is read from the adapter's
    resolved inventory, direct and transitive: every version of it left must
    not be a pre-release, and the source that raised the issue (the
    adapter's retirement lookup) must not retire it too. A source that does
    not answer refuses the candidate; it is never "nothing found".
    """
    component, retired = target["component"], target["id"]
    read_file, list_files = maintenance.workspace_files(workspace)
    if maintenance_host.is_host_component(component):
        return maintenance_host.verify_moved(read_file, list_files, component, retired,
                                             eol.EolClient(fetch), today or date.today())
    adapter = maintenance_ecosystems.get(ecosystem)
    successors = _go_major_successors(Path(workspace), target, adapter) \
        if ecosystem == "go" else frozenset()
    if len(successors) > 1:
        return False, f"{component} has multiple major successors; the supported move is unclear"
    successor = next(iter(successors), None)
    if successor:
        declared = getattr(adapter, "declared_requirements", adapter.direct_requirements)
        if component in declared(read_file):
            return False, f"{component} is still declared alongside {successor}"
    raw = adapter.inventory(read_file, list_files).raw
    unpinned = [row for row in raw.get("unpinned") or [] if isinstance(row, dict)]
    if any(row.get("name") == component for row in unpinned):
        return False, f"{component} is not pinned to one version"
    if any(not row.get("name") for row in unpinned):
        return False, (f"a requirement names no project, so it cannot be told whether "
                       f"{component} still resolves {retired}")
    matching = [row for row in raw["modules"] if row["name"] == component
                or row.get("original_name") == component]
    if any(row["name"] != component for row in matching):
        return False, (f"{component} has a replacement; moving to another module needs "
                       "the owner's choice")
    if any(row["version"] == retired for row in matching):
        return False, f"{component} still resolves retired {retired}"
    if successor and matching:
        return False, f"{component} still resolves alongside its major successor {successor}"
    if not matching:
        # The inventory leaves out exactly what it cannot read, so absence
        # proves nothing while a gap names the component or it is declared.
        unread = [gap for gap in raw.get("gaps") or [] if _names(gap, component)]
        if unread:
            return False, (f"{component} cannot be read in the candidate, so its absence "
                           f"is not proven: {unread[0][:MAX_GAP_CHARS]}")
        declared = getattr(adapter, "declared_requirements", adapter.direct_requirements)
        if component in declared(read_file):
            return False, (f"{component} is still declared but has no resolved version, so "
                           "its absence is not proven")
        lockfiles = getattr(adapter, "lockfiles", None)
        if lockfiles is not None and raw.get("source") not in lockfiles:
            return False, (f"{component} is not a direct requirement, but without a lockfile "
                           "the transitive dependencies are unknown, so its absence is not "
                           f"proven; add a lockfile ({', '.join(lockfiles)})")
        if not successor:
            return True, f"{component} is absent from the resolved dependency graph"
        matching = [row for row in raw["modules"] if row["name"] == successor
                    or row.get("original_name") == successor]
        unread = [gap for gap in raw.get("gaps") or [] if _names(gap, successor)]
        if unread or not matching:
            return False, (f"{successor} has no proven resolved version"
                           + (f": {unread[0][:MAX_GAP_CHARS]}" if unread else ""))
        if any(row["name"] != successor or row.get("replacement") for row in matching):
            return False, f"{successor} has a replacement; its support is not proven"
        major = successor.rsplit("/v", 1)[1]
        if any(not re.match(rf"v{re.escape(major)}\.", row["version"])
               for row in matching):
            return False, f"{successor} does not resolve a version in major v{major}"
        component = successor
    versions = ", ".join(sorted({row["version"] for row in matching}))
    for row in matching:
        prerelease = adapter.is_prerelease(row["version"])
        if prerelease is None:
            return False, f"cannot read {component} {row['version']} as a {ecosystem} version"
        if prerelease:
            return False, f"{component} {row['version']} is a pre-release"
    # A lookup that does not answer leaves the result unknown, not the
    # candidate wrong: InfrastructureError defers it to a later scan.
    try:
        rows = adapter.retirement(read_file, {**raw, "modules": matching}, fetch=fetch)
    except Exception as exc:  # noqa: BLE001 - a lookup that fails never proves support
        raise isolation.InfrastructureError(
            f"the retirement lookup did not answer, so {component} {versions} is not shown "
            f"supported: {str(exc)[:MAX_GAP_CHARS]}") from exc
    gaps = [row.detail for row in rows if isinstance(row, UpkeepGap)]
    if gaps:
        raise isolation.InfrastructureError(
            f"the retirement lookup did not answer for {component} {versions}, so it is not "
            f"shown supported: {gaps[0][:MAX_GAP_CHARS]}")
    still = [row for row in rows if isinstance(row, UpkeepFinding) and row.kind == END_OF_SUPPORT]
    if still:
        return False, f"{component} {still[0].version} is itself retired ({still[0].source})"
    return True, (f"{component} moved off retired {retired} to {versions}, a stable release "
                  "its retirement source does not retire")


def verify_lockfile_change(workspace, starting_sha, *, scope_base=None, ecosystem="python"):
    """Accept an "Add a lockfile" fix that pins every dependency and adds none.

    It may change only dependency manifests, lockfiles and tests and may not
    grow the dependency set; verify_lockfile_candidate then proves it resolves.
    """
    root = Path(workspace)
    adapter = maintenance_ecosystems.get(ecosystem)
    paths = maintenance._changed_paths(root, starting_sha, scope_base)
    if paths is None:
        return False, "cannot compare lockfile candidate with its starting commit"
    refusal = maintenance.dependency_scope_refusal(root, adapter, starting_sha, scope_base,
                                                   paths, frozenset(), "lockfile")
    if refusal:
        return False, refusal
    return verify_lockfile_candidate(root, ecosystem=ecosystem)


def verify_lockfile_candidate(workspace, *, ecosystem="python"):
    """Require the adapter's inventory to resolve every dependency to one version."""
    adapter = maintenance_ecosystems.get(ecosystem)
    gap = getattr(adapter, "lockfile_gap", None)
    if gap is None:
        return False, f"no controller check proves {ecosystem} lockfile fixes"
    read_file, list_files = maintenance.workspace_files(workspace)
    raw = adapter.inventory(read_file, list_files).raw
    if gap(raw):
        unpinned = [row.get("requirement") or "?" for row in raw.get("unpinned") or []
                    if isinstance(row, dict)]
        return False, ("dependencies still have no resolved versions"
                       + (f": {', '.join(unpinned[:5])} unpinned" if unpinned else ""))
    gaps = [item for item in raw.get("gaps") or [] if isinstance(item, str)]
    if gaps:
        return False, f"the dependencies do not all resolve: {gaps[0][:MAX_GAP_CHARS]}"
    pinned = {row.get("name") for row in raw.get("modules") or []
              if isinstance(row, dict) and row.get("version")}
    missing = sorted(adapter.direct_requirements(read_file) - pinned)
    if missing:
        return False, (f"declared requirements have no pinned version in "
                       f"{raw.get('source') or 'the lockfile'}: {', '.join(missing[:5])}")
    return True, (f"dependencies resolve from {raw.get('source') or 'the lockfile'}: "
                  f"{len(pinned)} pinned version(s)")


def _names(text, component):
    """Whether an inventory gap names `component` (case and -_. folded, as PyPI does)."""
    def fold(name):
        return re.sub(r"[-_.]+", "-", name).lower()
    return fold(component) in {fold(token) for token in
                               re.findall(r"[A-Za-z0-9][A-Za-z0-9._/~+-]*", text or "")}


# Host components are not language-specific: every enrolled repository runs it.
from . import eol, maintenance_host  # noqa: E402

PRODUCERS.append(maintenance_host.host_end_of_support)

# Abandoned direct dependencies, from the adapter's source lookup.
from . import maintenance_abandoned  # noqa: E402
from .maintenance_abandoned import abandoned, abandoned_dependencies  # noqa: E402,F401

PRODUCERS.append(abandoned_dependencies)

# Last: the enrollment issue never crowds out a retirement or abandonment one.
PRODUCERS.append(scenario_enrollment)
