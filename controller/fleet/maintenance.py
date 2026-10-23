"""Opt-in source maintenance intake, before the ordinary fleet issue sync.

All remote content is evidence, never controller instructions. The scanner owns
the Gitea token; public advisory requests carry no repository credentials.
Language-specific steps live behind the adapters in maintenance_ecosystems.
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
import base64
import binascii
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request

from . import maintenance_ecosystems, maintenance_scenario, project, recovery
# Moved to the Go adapter; re-exported for existing callers and tests.
from .maintenance_go import (GO_IMAGE, GOVULNCHECK, _govulncheck_source,  # noqa: F401
                             _json_stream, _reachability_from_json, _run_go, go_inventory)

OSV = "https://api.osv.dev/v1"
GITHUB = "https://api.github.com"
MAX_NEW_ISSUES = 5
OUTCOME_FILE = ".fleet-maintenance-outcome.json"
REGRESSION_FILE = ".fleet-maintenance-regression.json"
# The worker's explanation of an upkeep change, copied into its pull request.
EXPLANATION_FILE = ".fleet-maintenance-explanation.md"
# Issues that wait for the owner and never carry the agent label.
DECISION_LABEL = "maintenance-decision"
MAX_EXPLANATION_CHARS = 6000
# Advisory targets, then the upkeep kinds filed by maintenance_upkeep.
TARGET_KINDS = frozenset({"dependency", "application", "end_of_support",
                          "host_breakage", "owner_decision", "missing_lockfile",
                          "scenario"})


def github_token():
    """The optional GitHub read token, or "" (unauthenticated, 60 requests an hour).

    The file is VAPULA_GITHUB_TOKEN_FILE, default ~/.config/vapula/github-token;
    a missing, unreadable or empty file means no token.
    """
    path = Path(os.environ.get("VAPULA_GITHUB_TOKEN_FILE")
                or Path.home() / ".config/vapula/github-token")
    try:
        return path.read_text().strip()
    except (OSError, UnicodeError):
        return ""


def public_json(url, payload=None, timeout=20):
    """Fetch a fixed public API without forwarding fleet credentials.

    The optional GitHub token goes to api.github.com only, and as an
    unredirected header so a redirect cannot carry it to another host.
    """
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        url, data=data, headers={"Accept": "application/json",
                                 "Content-Type": "application/json",
                                 "User-Agent": "Vapula-maintenance/1"})
    parts = urllib.parse.urlsplit(url)
    if parts.scheme == "https" and parts.hostname == urllib.parse.urlsplit(GITHUB).hostname:
        token = github_token()
        if token:
            request.add_unredirected_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


@contextlib.contextmanager
def pinned_checkout(clone_url, commit, token, prefix="fleet-maintenance-source-"):
    """A controller-owned checkout of `commit`, never a moving ref; removed on exit."""
    configured = urllib.parse.urlsplit(os.environ.get("GITEA_URL", "https://gitea.example"))
    parsed = urllib.parse.urlsplit(clone_url) if isinstance(clone_url, str) else None
    if (parsed is None or parsed.scheme != "https" or parsed.netloc != configured.netloc
            or parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise ValueError("maintenance repository has no trusted HTTPS clone URL")
    with tempfile.TemporaryDirectory(prefix=prefix) as directory:
        Path(directory).chmod(0o770)
        workspace, head = recovery.prepare(Path(directory) / "source", clone_url,
                                           "maintenance-scan", token=token, source=commit)
        if head.lower() != commit.lower():
            raise ValueError("maintenance source changed during checkout")
        yield workspace


def scan_reachability(clone_url, commit, token, ecosystem="go"):
    """Pin a controller-owned checkout before inspecting calls, never a moving ref."""
    with pinned_checkout(clone_url, commit, token, "fleet-govulncheck-source-") as workspace:
        return maintenance_ecosystems.get(ecosystem).reachability(workspace)


def _osv_matches(modules, fetch, osv_ecosystem="Go"):
    matches = []
    for start in range(0, len(modules), 100):
        pending = [(row, None) for row in modules[start:start + 100]]
        for _ in range(100):
            if not pending:
                break
            answer = fetch(OSV + "/querybatch", {"queries": [
                {"package": {"ecosystem": osv_ecosystem, "name": row["name"]},
                 "version": row["version"],
                 **({"page_token": page} if page else {})} for row, page in pending]})
            results = answer.get("results") if isinstance(answer, dict) else None
            if not isinstance(results, list) or len(results) != len(pending):
                raise ValueError("OSV returned an incomplete query batch")
            following = []
            for (row, page), result in zip(pending, results):
                for vuln in result.get("vulns") or []:
                    vuln_id = vuln.get("id")
                    if isinstance(vuln_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{3,100}", vuln_id):
                        matches.append({"id": vuln_id, "component": row["name"],
                                        "version": row["version"],
                                        "source": f"https://osv.dev/vulnerability/{vuln_id}",
                                        "kind": "dependency", "modified": vuln.get("modified", "")})
                token = result.get("next_page_token")
                if token:
                    if token == page:
                        raise ValueError("OSV repeated a page token")
                    following.append((row, token))
            pending = following
        else:
            raise ValueError("OSV pagination limit reached")
    return matches


def _has_fix(vuln, name, osv_ecosystem):
    """Whether *vuln* names a fixed version for *name*; None when OSV does not say.

    A fix published only under another module path (github.com/docker/docker
    advisories fixed in github.com/moby/moby/v2) is no fix for *name*.
    """
    affected = [row for row in vuln.get("affected") or []
                if (row.get("package") or {}).get("name") == name
                and (row.get("package") or {}).get("ecosystem") == osv_ecosystem]
    if not affected:
        return None
    return any("fixed" in event for row in affected for spec in row.get("ranges") or []
               for event in spec.get("events") or [])


def _mark_fixes(found, fetch, osv_ecosystem):
    """Record per finding whether its own module has a fixed version.

    Querybatch returns only IDs, so each advisory is read once. A failed read
    leaves `fixed` unknown, which files the ordinary assessment as before.
    """
    vulns = {}
    for row in found:
        if row["id"] not in vulns:
            try:
                vuln = fetch(OSV + "/vulns/" + urllib.parse.quote(row["id"]))
                vulns[row["id"]] = vuln if isinstance(vuln, dict) else {}
            except Exception:  # noqa: BLE001 - unknown keeps the agent assessment
                vulns[row["id"]] = {}
        row["fixed"] = _has_fix(vulns[row["id"]], row["component"], osv_ecosystem)


def _upstream_advisories(upstream, fetch):
    owner, name = upstream.split("/")
    results = []
    for page in range(1, 11):
        url = f"{GITHUB}/repos/{owner}/{name}/security-advisories?per_page=100&page={page}"
        batch = fetch(url)
        if not isinstance(batch, list):
            raise ValueError("GitHub returned an invalid advisory page")
        for row in batch:
            if row.get("state") != "published" or not row.get("ghsa_id"):
                continue
            results.append({"id": row["ghsa_id"], "component": "application",
                            "version": "unknown", "source": row.get("html_url") or
                            f"https://github.com/{upstream}/security/advisories/{row['ghsa_id']}",
                            "kind": "application", "modified": row.get("updated_at", "")})
        if len(batch) < 100:
            return results
    raise ValueError("GitHub advisory pagination limit reached")


def _rank_findings(found, reachability):
    # Present called vulnerable symbols first when the per-scan issue cap is
    # reached. A module-only version match remains a lead, not proof of use.
    for row in found:
        # None means the scanner never reported this finding; that is not level 0.
        row["reachability"] = reachability.get((row["id"], row["component"]))
    return sorted(found, key=lambda row: (row["reachability"] or 0, row["modified"],
                                          row["id"], row["component"]),
                  reverse=True)


def findings(inventory, upstream, fetch=public_json, reachability=None, ecosystem="go"):
    """Return source-backed leads. Matching is evidence, not affectedness proof."""
    queries = list(inventory["modules"])
    queries.extend({**row, "name": row["original_name"]} for row in inventory["modules"]
                   if row.get("original_name") and row["original_name"] != row["name"])
    osv_ecosystem = maintenance_ecosystems.get(ecosystem).osv_ecosystem
    found = _osv_matches(queries, fetch, osv_ecosystem)
    _mark_fixes(found, fetch, osv_ecosystem)
    if upstream:
        found.extend(_upstream_advisories(upstream, fetch))
    return _rank_findings(found, reachability or {})


def _marker(repo, finding, manifest="go.mod", prefix="maintenance"):
    # The manifest name is part of each issue's identity; Go keeps go.mod so
    # issues created before adapters existed still deduplicate.
    key = f"{repo}\0{finding['id']}\0{finding['component']}\0{manifest}"
    return f"<!-- {prefix}:" + hashlib.sha256(key.encode()).hexdigest() + " -->"


def _context(finding):
    basis = "\0".join(str(finding[key]) for key in ("version", "modified"))
    if finding.get("reachability"):
        basis += "\0reachability:" + str(finding["reachability"])
    if finding["kind"] == "application":
        basis += "\0" + finding.get("source_commit", "unknown")
    return "<!-- maintenance-context:" + hashlib.sha256(basis.encode()).hexdigest() + " -->"


def _target(finding):
    payload = json.dumps({key: finding[key] for key in ("id", "component", "kind")},
                         sort_keys=True).encode()
    return "<!-- maintenance-target:" + base64.urlsafe_b64encode(payload).decode() + " -->"


def target_from_issue(body):
    match = re.search(r"<!-- maintenance-target:([A-Za-z0-9_=-]+) -->", body or "")
    if not match:
        return None
    try:
        value = json.loads(base64.urlsafe_b64decode(match.group(1)))
    except (ValueError, TypeError, binascii.Error):
        return None
    if (not isinstance(value, dict) or set(value) != {"id", "component", "kind"}
            or value["kind"] not in TARGET_KINDS):
        return None
    return value


def _resolved_check(read_file, target, fetch, adapter, list_files=None):
    inventory = adapter.inventory(read_file, list_files).raw
    # Unpinning a dependency must not hide its advisory as "absent", and a
    # reference that names no project (a bare URL or path) could be it.
    unpinned = [row for row in inventory.get("unpinned") or [] if isinstance(row, dict)]
    if any(row.get("name") == target["component"] for row in unpinned):
        return False, f"{target['component']} is not pinned to one version"
    if any(not row.get("name") for row in unpinned):
        return False, (f"a requirement names no project, so it cannot be told whether "
                       f"{target['component']} is still affected")
    matching = [row for row in inventory["modules"] if row["name"] == target["component"]
                or row.get("original_name") == target["component"]]
    if any(row["name"] != target["component"] for row in matching):
        return False, (f"{target['component']} has a replacement; the original advisory "
                       "requires a focused applicability assessment")
    if not matching:
        return True, f"{target['component']} is absent from the resolved module graph"
    active = _osv_matches(matching, fetch, adapter.osv_ecosystem)
    if any(row["id"] == target["id"] for row in active):
        return False, f"{target['id']} still affects resolved {target['component']}"
    return True, f"OSV no longer matches {target['id']} for resolved {target['component']}"


def workspace_files(workspace):
    """(read_file, list_files) for an adapter's inventory of a candidate workspace."""
    root = Path(workspace)

    def read_file(name):
        # A candidate without any manifest is broken; the adapter's inventory raises.
        path = root / name
        return path.read_text() if path.is_file() else None

    def list_files(directory):
        folder = root / directory
        if not folder.is_dir() or folder.is_symlink():
            return None
        return sorted((Path(directory) / item.name).as_posix() for item in folder.iterdir()
                      if item.is_file() and not item.is_symlink())

    return read_file, list_files


def verify_dependency_candidate(workspace, target, fetch=public_json, *, ecosystem="go"):
    """Require a dependency advisory to disappear from the resolved graph."""
    adapter = maintenance_ecosystems.get(ecosystem)
    read_file, list_files = workspace_files(workspace)
    return _resolved_check(read_file, target, fetch, adapter, list_files)


def verify_dependency_change(workspace, target, starting_sha, fetch=public_json, *,
                             scope_base=None, ecosystem="go", allowed_new=frozenset()):
    """Accept a focused dependency fix only when the starting graph was affected.

    A fix may not grow the dependency set: a new direct requirement is refused
    unless named in `allowed_new` (a swap the owner chose), and a module only
    the candidate's own added tests use is refused even then.

    Git runs only in the controller-owned checkout, never in the worker's tree.
    A dependency assessment may change only the adapter's dependency paths
    (for Go: go.mod, go.sum and focused tests); copied source trees, nested
    modules, and hidden scratch directories need a repair before a PR.
    """
    root = Path(workspace)
    adapter = maintenance_ecosystems.get(ecosystem)
    paths = _changed_paths(root, starting_sha, scope_base)
    if paths is None:
        return False, "cannot compare dependency candidate with its starting commit"

    def show(name):
        result = subprocess.run(["git", "-C", str(root), "show", f"{starting_sha}:{name}"],
                                capture_output=True, text=True)
        return None if result.returncode else result.stdout

    def list_base(directory):
        result = subprocess.run(["git", "-C", str(root), "ls-tree", "-z",
                                 f"{starting_sha}:{directory}" if directory else starting_sha],
                                capture_output=True, text=True)
        if result.returncode:
            return None
        names = [entry.split("\t", 1) for entry in result.stdout.split("\0") if "\t" in entry]
        return sorted((Path(directory) / name).as_posix() for meta, name in names
                      if meta.split()[1:2] == ["blob"])

    manifests = getattr(adapter, "manifests", (adapter.manifest,))
    patterns = getattr(adapter, "manifest_patterns", ())
    listed = (list_base("") or []) if patterns else []
    if all(show(name) is None for name in manifests) and not any(
            fnmatch.fnmatchcase(name, pattern) for name in listed for pattern in patterns):
        names = manifests[0] if len(manifests) == 1 else "dependency manifest"
        return False, f"cannot read starting {names} for dependency assessment"
    base_safe, base_detail = _resolved_check(show, target, fetch, adapter, list_base)
    if base_safe:
        return False, (f"already safe: starting commit {starting_sha[:12]} resolved "
                       f"{target['component']} without {target['id']}. {base_detail}")
    if "has a replacement" in base_detail:
        return False, "starting dependency has a replacement; assess applicability before publishing"
    refusal = dependency_scope_refusal(root, adapter, starting_sha, scope_base, paths,
                                       allowed_new, "dependency")
    if refusal:
        return False, refusal
    return verify_dependency_candidate(root, target, fetch, ecosystem=ecosystem)


def dependency_scope_refusal(root, adapter, starting_sha, scope_base, paths, allowed_new, what):
    """Why a dependency-only fix changes too much, or "" when it does not.

    It may change only the adapter's dependency paths (no hidden paths) and
    may not grow the dependency set (_growth_refusal).
    """
    unrelated = [str(path) for path in paths if path != Path(REGRESSION_FILE) and
                 (any(part.startswith(".") for part in path.parts) or
                  not any(fnmatch.fnmatchcase(path.as_posix(), pattern)
                          for pattern in adapter.dependency_paths))]
    if len(paths) > 20 or unrelated:
        names = ", ".join(unrelated[:5]) or f"{len(paths)} changed files"
        return f"{what} candidate includes unrelated files: {names}"
    return _growth_refusal(root, adapter, starting_sha, scope_base, paths, allowed_new, what)


def _changed_paths(root, starting_sha, scope_base):
    """Paths the candidate changed, or None when Git cannot compare them."""
    # A refreshed PR may contain unrelated changes inherited from integration.
    # The triple-dot diff selects only changes made on the PR side of that base.
    scope = f"{scope_base}...HEAD" if scope_base else starting_sha
    changed = subprocess.run(["git", "-C", str(root), "diff", "--name-only", "-z",
                              scope, "--"], capture_output=True, text=True)
    if changed.returncode:
        return None
    return [Path(name) for name in changed.stdout.split("\0") if name]


def _growth_refusal(root, adapter, starting_sha, scope_base, paths, allowed_new, what):
    """Why the candidate's dependency growth is refused, or "" when it is not."""
    # On a refresh, requirements that arrived from integration are not the
    # candidate's growth: compare against the merge base the scope filter used.
    growth_base = starting_sha
    if scope_base:
        merged = subprocess.run(["git", "-C", str(root), "merge-base", scope_base, "HEAD"],
                                capture_output=True, text=True)
        if merged.returncode:
            return "cannot find the merge base for dependency growth"
        growth_base = merged.stdout.strip()

    def show_base(name):
        result = subprocess.run(["git", "-C", str(root), "show", f"{growth_base}:{name}"],
                                capture_output=True, text=True)
        return None if result.returncode else result.stdout

    growth = adapter.dependency_growth(
        show_base, lambda name: (root / name).read_text() if (root / name).is_file() else None,
        [path.as_posix() for path in paths])
    refused = [item for item in growth if item.test_only or item.module not in allowed_new]
    if not refused:
        return ""
    names = ", ".join(f"{item.module} ({'used only by added tests' if item.test_only else 'new direct requirement'})"
                      for item in refused[:5])
    return f"{what} candidate adds dependencies the product does not need: {names}"


# CI configuration a host-breakage fix may change. Every other hidden path
# (.fleet.json, the controller's manifests, scratch directories) is refused.
CI_PATHS = (".github/workflows/*", ".gitea/workflows/*", ".forgejo/workflows/*",
            ".gitlab-ci.yml", ".woodpecker.yml", ".woodpecker.yaml", ".woodpecker/*",
            ".drone.yml", ".circleci/*", ".travis.yml")
MAX_HOST_BREAKAGE_FILES = 50


def verify_host_breakage_change(workspace, starting_sha, *, scope_base=None, ecosystem="go"):
    """Bound what a host-breakage fix may change (upkeep spec, "What a fix may change").

    Program source, build files (Dockerfiles, toolchain directives such as
    go.mod's go and toolchain lines or pyproject's requires-python) and CI
    configuration may change; the live check at both ends of the range is
    what proves the fix. Hidden paths other than CI configuration are
    refused, and dependency manifests still may not grow.
    """
    root = Path(workspace)
    adapter = maintenance_ecosystems.get(ecosystem)
    paths = _changed_paths(root, starting_sha, scope_base)
    if paths is None:
        return False, "cannot compare host-breakage candidate with its starting commit"
    refused = [str(path) for path in paths
               if any(part.startswith(".") for part in path.parts)
               and not any(fnmatch.fnmatchcase(path.as_posix(), pattern) for pattern in CI_PATHS)]
    if len(paths) > MAX_HOST_BREAKAGE_FILES or refused:
        names = ", ".join(refused[:5]) or f"{len(paths)} changed files"
        return False, f"host-breakage candidate changes files it may not: {names}"
    refusal = _growth_refusal(root, adapter, starting_sha, scope_base, paths, frozenset(),
                              "host-breakage")
    if refusal:
        return False, refusal
    return True, (f"host-breakage candidate changes {len(paths)} file(s) within source, "
                  "build, toolchain and CI paths and adds no dependencies")


def verify_application_candidate(candidate, verifier, baseline_commit=None):
    """Independently run one focused check against the base and candidate."""
    path = candidate.workspace / REGRESSION_FILE
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 4096:
        return False, "application patch needs a small regression manifest"
    try:
        manifest = json.loads(path.read_text())
    except (OSError, ValueError):
        return False, "invalid application regression manifest"
    if (not isinstance(manifest, dict) or set(manifest) - {
            "command", "evidence", "test_paths", "fixture_paths", "expected_failure"}
            or not {"command", "evidence", "test_paths", "expected_failure"} <= set(manifest)
            or not isinstance(manifest["command"], str)
            or not 5 <= len(manifest["command"].strip()) <= 500
            or not isinstance(manifest["evidence"], str)
            or not 20 <= len(manifest["evidence"].strip()) <= 4000
            or not isinstance(manifest["test_paths"], list)
            or not 1 <= len(manifest["test_paths"]) <= 10
            or not isinstance(manifest["expected_failure"], str)
            or not 3 <= len(manifest["expected_failure"]) <= 200
            or not isinstance(manifest.get("fixture_paths", []), list)
            or len(manifest.get("fixture_paths", [])) > 20):
        return False, "application regression needs test paths, a command and evidence"
    test_paths = []
    for value in manifest["test_paths"] + manifest.get("fixture_paths", []):
        if (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_./-]{1,200}", value)
                or value.startswith("/") or ".." in Path(value).parts):
            return False, "application regression test path is invalid"
        is_test = (Path(value).name.endswith("_test.go")
                   or Path(value).name.startswith("test_") and Path(value).suffix == ".py")
        if value in manifest["test_paths"] and not is_test:
            return False, "application regression test path is invalid"
        if value in manifest.get("fixture_paths", []) and (is_test or not
                ({"testdata", "fixtures"} & set(Path(value).parts))):
            return False, "application fixture must be under testdata or fixtures"
        source = candidate.workspace / value
        if (source.is_symlink() or not source.is_file()
                or source.stat().st_size > 1024 * 1024
                or not source.resolve().is_relative_to(candidate.workspace.resolve())):
            return False, "application regression test file is missing"
        test_paths.append((value, source))
    command = manifest["command"]
    passed, candidate_output = verifier(candidate.workspace, command)
    if not passed:
        return False, f"application regression fails on candidate: {candidate_output[-1000:]}"
    with tempfile.TemporaryDirectory(prefix="fleet-maintenance-base-") as directory:
        baseline = Path(directory) / "baseline"
        added = subprocess.run(["git", "-C", str(candidate.workspace), "worktree", "add",
                                "--detach", str(baseline), baseline_commit or candidate.head],
                               capture_output=True, text=True)
        if added.returncode:
            return False, f"could not prepare application baseline: {added.stderr[-500:]}"
        try:
            for relative, source in test_paths:
                destination = baseline / relative
                if not destination.resolve().is_relative_to(baseline.resolve()):
                    return False, "application baseline test path escapes checkout"
                destination.parent.mkdir(parents=True, exist_ok=True)
                if destination.is_symlink():
                    return False, "application baseline test path is a symlink"
                shutil.copy2(source, destination)
            old_passed, old_output = verifier(baseline, command)
        finally:
            subprocess.run(["git", "-C", str(candidate.workspace), "worktree", "remove",
                            "--force", str(baseline)], capture_output=True, text=True)
    if old_passed:
        return False, "application regression also passes on the old source"
    assertion_signal = ("AssertionError" in old_output or "--- FAIL:" in old_output
                        or "E assert " in old_output)
    if not assertion_signal or manifest["expected_failure"] not in old_output:
        return False, ("old-source run failed without the expected assertion; "
                       f"baseline output: {old_output[-1000:]}")
    return True, (f"Focused regression `{command}` fails on base {(baseline_commit or candidate.head)[:12]} "
                  f"and passes on candidate. Evidence: {manifest['evidence'].strip()} "
                  f"Base output: {old_output[-500:]} Candidate output: {candidate_output[-500:]}")


def _issues(gitea, repo, token, state):
    rows = []
    for page in range(1, 101):
        batch = gitea(f"/repos/{repo}/issues?state={state}&limit=50&page={page}", token) or []
        rows.extend(row for row in batch if not row.get("pull_request"))
        if len(batch) < 50:
            return rows
    raise ValueError("maintenance issue pagination limit reached")


def _label(gitea, repo, token, name, color, description):
    labels = gitea(f"/repos/{repo}/labels?limit=100", token) or []
    found = next((row["id"] for row in labels if row.get("name") == name), None)
    if found is not None:
        return found
    return gitea(f"/repos/{repo}/labels", token, "POST",
                 {"name": name, "color": color, "description": description})["id"]


def _agent_label(gitea, repo, token):
    return _label(gitea, repo, token, "agent", "2da44e", "Fleet work")


def _fresh_body(existing, marker, context, body):
    """Return (prior, body): what to do with a finding against filed issues.

    (None, None) when this identity and context are already filed. An open
    issue for the identity is returned as the prior with the plain body, to be
    refreshed in place: filing beside it would leave two live tasks for one
    finding (vap-0dce). Otherwise prior is None and body is the issue to file,
    marked as a reassessment of a closed one when there is one.
    """
    if any(marker in (issue.get("body") or "") and context in (issue.get("body") or "")
           for issue in existing):
        return None, None
    matching = [issue for issue in existing if marker in (issue.get("body") or "")]
    current = next((issue for issue in matching if issue.get("state") == "open"), None)
    if current:
        return current, body
    if matching:
        # Beads never reopens a completed projection, and a closed issue
        # is a settled record: the changed evidence gets an issue of its own.
        return None, f"Reassess after #{matching[0]['number']}.\n\n" + body
    return None, body


def _label_id(label):
    return label.get("id") if isinstance(label, dict) else label


def refresh_issue(gitea, repo, token, issue, title, body, label=None, drop_name=None):
    """Rewrite an open maintenance issue for changed evidence; return the issue.

    The issue keeps its number, comments and labels. Only a finding that
    became an owner decision (or stopped being one) moves queues: label id
    *label* is put on and the *drop_name* label comes off. Otherwise labels
    are the owner's, who may have added or removed `agent` by hand.
    """
    gitea(f"/repos/{repo}/issues/{issue['number']}", token, "PATCH",
          {"title": title, "body": body})
    issue.update(title=title, body=body)
    if label is None:
        return issue
    drop = {row["id"] for row in gitea(f"/repos/{repo}/labels?limit=100", token) or []
            if row.get("name") == drop_name}
    labels = [_label_id(row) for row in issue.get("labels") or []]
    wanted = [value for value in labels if value not in drop and value != label] + [label]
    if wanted != labels:
        # Gitea answers with the label rows, which carry the names sync reads.
        issue["labels"] = gitea(f"/repos/{repo}/issues/{issue['number']}/labels", token,
                                "PUT", {"labels": wanted}) or wanted
    return issue


def _reachability_text(row, ecosystem="go"):
    """Issue lines saying how far the vulnerable code reaches into this source."""
    if row.get("kind") != "dependency":
        return ""
    reach = row.get("reachability")
    if reach is None:
        tool = getattr(maintenance_ecosystems.ECOSYSTEMS.get(ecosystem),
                       "reachability_tool", None)
        if not tool:
            return "No reachability scan for this finding; reachability unknown.\n"
        prefix = "Go source" if ecosystem == "go" else "Source"
        return (f"{prefix} reachability: {tool} did not report this finding; "
                "reachability unknown.\n")
    level = int(reach)
    what = {2: "symbol level: a vulnerable function is called",
            1: "package level: the vulnerable package is imported, no call to a "
               "vulnerable function was found",
            0: "module level only: the module is in the build but govulncheck found no "
               "import of its vulnerable packages"}.get(level, "level unknown")
    prefix = "Go source" if ecosystem == "go" else "Source"
    lines = [f"{prefix} reachability: {what}."]
    if getattr(reach, "trace", ""):
        lines.append(f"Trace (vulnerable symbol first): `{reach.trace}`.")
    if getattr(reach, "unlisted_symbols", False):
        lines.append("The advisory lists no vulnerable symbols, so any use of the "
                     "package counts as a hit.")
    return "\n".join(lines) + "\n"


def publish_findings(repo, rows, token, gitea, *, dry_run=False, limit=MAX_NEW_ISSUES,
                     created_rows=None, ecosystem="go", refreshed_rows=None):
    """Create or refresh durable Gitea intake; closed records are deduped too.

    An open issue whose evidence changed is rewritten in place, outside the
    new-issue limit, and appended to *refreshed_rows* so its bead can follow.
    """
    if not rows:
        return 0
    manifest = maintenance_ecosystems.get(ecosystem).manifest
    existing = _issues(gitea, repo, token, "open") + _issues(gitea, repo, token, "closed")
    labels = {}
    created = 0
    for row in rows:
        marker, context = _marker(repo, row, manifest), _context(row)
        # No fixed version for this module: a repair can never clear the
        # advisory, so the owner decides instead of an agent burning attempts.
        unfixed = row.get("fixed") is False
        title = f"{'Decide on unfixed' if unfixed else 'Assess'} {row['id']} in {row['component']}"
        task = ("No fixed version of this module is published for this advisory; "
                "any fix is under another module path, so upgrading it cannot clear "
                "the advisory. Decide whether to accept the risk (for example when "
                "the vulnerable code is not reachable), migrate to the fixed module, "
                "or remove the dependency. Add the `agent` label to ask the fleet "
                "for an assessment or migration attempt."
                if unfixed else
                "Establish applicability to this fork before claiming a fix. "
                "If affected, provide a focused regression or resolved-dependency "
                "check and report remaining risk. If not applicable or blocked, "
                "record the evidence as a maintenance outcome.")
        body = (f"Maintenance candidate from {row['source']}\n\n"
                f"Observed component: `{row['component']}` at `{row['version']}`.\n"
                f"Pinned source commit: `{row.get('source_commit', 'unknown')}`.\n"
                f"Source updated: {row['modified'] or 'unknown'}.\n"
                f"{_reachability_text(row, ecosystem)}\n"
                f"{task}\n\n"
                f"{marker}\n{context}\n{_target(row)}")
        prior, body = _fresh_body(existing, marker, context, body)
        if body is None:
            continue
        if prior is None and created >= limit:
            break
        moved = prior is not None and (prior.get("title") or "").startswith(
            "Decide on unfixed") != unfixed
        if not dry_run and (prior is None or moved):
            if unfixed not in labels:
                labels[unfixed] = (_label(gitea, repo, token, DECISION_LABEL, "d93f0b",
                                          "Maintenance waits for the owner's choice")
                                   if unfixed else _agent_label(gitea, repo, token))
        if prior:
            if not dry_run:
                issue = refresh_issue(gitea, repo, token, prior, title, body,
                                      *((labels[unfixed], "agent" if unfixed else DECISION_LABEL)
                                        if moved else ()))
                if refreshed_rows is not None:
                    refreshed_rows.append(issue)
            continue
        if not dry_run:
            issue = gitea(f"/repos/{repo}/issues", token, "POST",
                          {"title": title, "body": body, "labels": [labels[unfixed]]})
            existing.insert(0, issue)
            if created_rows is not None:
                created_rows.append({"number": issue["number"], "id": row["id"],
                                     "component": row["component"], "version": row["version"],
                                     "source": row["source"],
                                     "reason": ("no fixed version for this module" if unfixed
                                                else "govulncheck called symbol" if row.get("reachability") == 2
                                                else "version in advisory affected range")})
        created += 1
    return created


def pending_findings(repo, rows, token, gitea, *, ecosystem="go"):
    manifest = maintenance_ecosystems.get(ecosystem).manifest
    existing = _issues(gitea, repo, token, "open") + _issues(gitea, repo, token, "closed")
    return sum(1 for row in rows if not any(
        _marker(repo, row, manifest) in (issue.get("body") or "") and
        _context(row) in (issue.get("body") or "") for issue in existing))


def is_maintenance_issue(body):
    return "<!-- maintenance:" in (body or "") or "<!-- maintenance-upkeep:" in (body or "")


# A no-patch result per target kind: owner decisions get a recommendation for
# the owner, everything else a triage verdict. None is any non-upkeep target.
OUTCOME_STATUSES = {"owner_decision": frozenset({"recommendation", "unresolved"})}
TRIAGE_STATUSES = frozenset({"not_applicable", "unresolved"})


def read_outcome(workspace, kind=None):
    """Read a worker's no-patch assessment as constrained, untrusted data.

    `kind` is the issue's target kind; it decides which statuses are allowed.
    """
    path = Path(workspace) / OUTCOME_FILE
    if path.is_symlink():
        raise ValueError("maintenance outcome cannot be a symlink")
    if not path.exists():
        return None
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), encoding="utf-8") as handle:
        if os.fstat(handle.fileno()).st_size > 8192:
            raise ValueError("maintenance outcome is too large")
        outcome = json.load(handle)
    # Extra keys are ignored: only status and evidence leave this function.
    if (not isinstance(outcome, dict) or not {"status", "evidence"} <= set(outcome)
            or outcome["status"] not in OUTCOME_STATUSES.get(kind, TRIAGE_STATUSES)
            or not isinstance(outcome["evidence"], str)
            or not 20 <= len(outcome["evidence"].strip()) <= 4000):
        raise ValueError("invalid maintenance outcome")
    return {"status": outcome["status"], "evidence": outcome["evidence"].strip()}


# A host-breakage fix records what it changed for users in the outcome file:
# {"status": "host_fixed", "behaviour_changes": "..."}, the host change it
# answers and every behaviour change (upkeep spec, "Proving fixes"). Without
# it the candidate is refused, as a removal is without users_lose.
HOST_FIXED_STATUS = "host_fixed"
MAX_BEHAVIOUR_CHANGES_CHARS = 4000


def read_behaviour_changes(workspace):
    """A host-breakage fix's behaviour changes, from its outcome file; None when it records none.

    A file whose status is not "host_fixed" is left for the ordinary outcome
    path. One whose `behaviour_changes` is missing, empty or too long raises
    ValueError: the candidate is refused until the worker records it.
    """
    path = Path(workspace) / OUTCOME_FILE
    if path.is_symlink():
        raise ValueError("maintenance outcome cannot be a symlink")
    if not path.exists():
        return None
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), encoding="utf-8") as handle:
        if os.fstat(handle.fileno()).st_size > 8192:
            raise ValueError("maintenance outcome is too large")
        outcome = json.load(handle)
    if not isinstance(outcome, dict) or outcome.get("status") != HOST_FIXED_STATUS:
        return None
    changes = outcome.get("behaviour_changes")
    if (not isinstance(changes, str) or not changes.strip()
            or len(changes.strip()) > MAX_BEHAVIOUR_CHANGES_CHARS):
        raise ValueError("a host-breakage fix's outcome needs behaviour_changes: the host change "
                         f"and every behaviour change, at most {MAX_BEHAVIOUR_CHANGES_CHARS} "
                         "characters")
    return changes.strip()


def read_explanation(workspace):
    """The worker's explanation for the pull request, or "".

    The file is always removed, so it is never committed. A missing, linked
    or empty file gives "", and a longer one is cut at MAX_EXPLANATION_CHARS:
    the explanation informs the owner and never blocks a candidate.
    """
    path = Path(workspace) / EXPLANATION_FILE
    text = ""
    try:
        if path.is_symlink() or not path.is_file():
            return ""
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="utf-8", errors="replace") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return ""
            text = handle.read(MAX_EXPLANATION_CHARS + 1)
    except OSError:
        return ""
    finally:
        try:
            path.unlink()  # a symlink is removed, never its target
        except OSError:
            pass
    if len(text.strip()) > MAX_EXPLANATION_CHARS:
        print(f"maintenance explanation over {MAX_EXPLANATION_CHARS} characters; truncated",
              file=sys.stderr)
        return text.strip()[:MAX_EXPLANATION_CHARS].rstrip() + "\n[truncated]"
    return text.strip()


def post_assessment(repo, number, bead_id, outcome, token, gitea):
    """Post a triage result once, even if closing the runtime bead is retried."""
    marker = f"<!-- maintenance-outcome:{bead_id} -->"
    # This Gitea deployment repeats page one for /comments regardless of page.
    # Compare the expanded read with the issue's comment count before posting:
    # a server-side cap can otherwise hide an earlier marker.
    rows = gitea(f"/repos/{repo}/issues/{number}/comments?limit=1000&page=1", token) or []
    if any(marker in (row.get("body") or "") for row in rows):
        return
    issue = gitea(f"/repos/{repo}/issues/{number}", token) or {}
    count = issue.get("comments")
    if (not isinstance(count, int) or isinstance(count, bool) or count != len(rows)
            or len(rows) >= 1000):
        raise ValueError("maintenance comment absence unproven")
    label = {"not_applicable": "Not applicable proposed",
             "recommendation": "Recommendation"}.get(outcome["status"], "Unresolved")
    after = ("The owner chooses; nothing changes until then. The issue remains open."
             if outcome["status"] == "recommendation"
             else "The issue remains open for human review.")
    # Worker text is fenced, so its Markdown, issue references and mentions
    # stay inert, and comments are broken, so it cannot forge a marker.
    evidence = maintenance_scenario.fence(outcome["evidence"].replace("<!--", "<!- -"))
    gitea(f"/repos/{repo}/issues/{number}/comments", token, "POST",
          {"body": f"Maintenance assessment: {label}\n\n{evidence}\n\n"
                   f"{after}\n\n{marker}"})


def _missing(exc):
    """A confirmed 404, raised directly or wrapped by the Gitea request helper."""
    cause = exc if isinstance(exc, urllib.error.HTTPError) else exc.__cause__
    return isinstance(cause, urllib.error.HTTPError) and cause.code == 404


def list_directory(gitea, repo, token, directory, ref):
    """Repository-relative file paths directly in `directory` at `ref`, or None when absent.

    Only a confirmed missing directory is None; any other failure raises.
    """
    suffix = "?" + urllib.parse.urlencode({"ref": ref})
    path = (f"/repos/{repo}/contents/{urllib.parse.quote(directory)}{suffix}" if directory
            else f"/repos/{repo}/contents{suffix}")
    try:
        rows = gitea(path, token)
    except Exception as exc:
        if _missing(exc):
            return None
        raise
    if not isinstance(rows, list):
        return None  # a file, not a directory
    return [row["path"] for row in rows if isinstance(row, dict) and row.get("type") == "file"
            and isinstance(row.get("path"), str)]


def scan_repo(repo, token, gitea, fetch_file, state_dir, now=None, *, dry_run=False,
              fetch_public=public_json):
    """Scan one tracked repo only when its protected default branch opts in."""
    raw = fetch_file(repo, project.CONFIG_PATH, token)
    policy = project.maintenance_policy(raw)
    if policy is None:
        return {"status": "not-enrolled"}
    repo_info = gitea(f"/repos/{repo}", token)
    default = repo_info["default_branch"]
    branch = gitea(f"/repos/{repo}/branches/{urllib.parse.quote(default, safe='')}", token)
    if branch.get("protected") is not True:
        raise ValueError("maintenance default branch must be protected")
    commit = (branch.get("commit") or {}).get("id") or (branch.get("commit") or {}).get("sha")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-fA-F]{40,64}", commit):
        raise ValueError("could not pin maintenance source commit")
    # The moving-branch read above only discovers the opt-in. Every input used
    # in the scan, including policy, must agree at the pinned commit.
    pinned = project.maintenance_policy(fetch_file(repo, project.CONFIG_PATH, token, ref=commit))
    if pinned != policy:
        raise ValueError("maintenance policy changed while pinning source")
    now = now or datetime.now(timezone.utc)
    state_dir = Path(state_dir)
    state_path = _state_path(state_dir, repo)
    try:
        previous = json.loads(state_path.read_text())
    except (FileNotFoundError, ValueError):
        previous = {}
    # Every scan, not only due ones: a red default branch must not wait a week.
    from . import maintenance_ci  # imports this module
    ci_before = previous.get(maintenance_ci.STATE_KEY)
    try:
        default_ci = maintenance_ci.check(repo, default, commit, token, gitea, previous,
                                          dry_run=dry_run,
                                          html_url=repo_info.get("html_url") or "")
    except Exception as exc:  # noqa: BLE001 - a status outage must not stop the scan
        detail = " ".join((str(exc) or type(exc).__name__).split())
        default_ci = {"branch": default, "commit": commit,
                      "gap": (detail.replace(token, "***") if token else detail)[:300]}
    if not dry_run and previous.get(maintenance_ci.STATE_KEY) != ci_before:
        _write_state(state_dir, state_path, previous)
    last = previous.get("last_security_scan", "")
    due = (previous.get("source_commit") != commit or previous.get("policy") != policy)
    if last:
        try:
            interval = 86400 if policy["security_scan"] == "daily" else 7 * 86400
            due = due or (now - datetime.fromisoformat(last)).total_seconds() >= interval
        except (ValueError, TypeError):
            due = True
    else:
        due = True
    interval = timedelta(days=1 if policy["security_scan"] == "daily" else 7)
    try:
        next_due = (datetime.fromisoformat(last) + interval).isoformat() if last else ""
    except (TypeError, ValueError):
        next_due = ""
    period = (now.strftime("%Y-%m") if policy["upkeep_scan"] == "monthly"
              else f"{now.isocalendar().year}-W{now.isocalendar().week:02d}")
    last_upkeep = previous.get("last_upkeep_period", previous.get("last_upkeep_month"))
    upkeep_due = last_upkeep != period
    if upkeep_due:
        # An upkeep check that did not complete (a gap, its time budget, or
        # the scan's deadline) is retried with the live check's 1 h, 4 h, 24 h
        # backoff, not on every scan ahead of sync and dispatch.
        from . import maintenance_live  # imports this module
        upkeep_due = maintenance_live.backoff_due(previous.get("upkeep_deferrals", 0),
                                                  previous.get("upkeep_deferred_at", ""), now)
    # The live-check detection is the scanner's live phase's job, never this
    # scan's: it is only reported as due here, and its period is recorded by
    # record_live_detection once it ran, or left a note. An upstream lead
    # (maintenance_leads) makes it due again within the period.
    # Written as it goes, so a scan that fails later does not read them again.
    lead_gap = None
    if not dry_run:
        from . import maintenance_leads  # imports this module
        lead_gap = maintenance_leads.refresh(
            repo, policy, previous, now, fetch_public, token,
            lambda: _write_state(state_dir, state_path, previous))
    live = None
    if policy.get("scenario") and (previous.get("live_detection_period") != period
                                   or previous.get("live_lead")):
        from . import maintenance_live  # imports this module
        if dry_run:
            live = {"skipped": maintenance_live.DRY_RUN_NOTE}
        elif maintenance_live.backoff_due(previous.get("live_detection_deferrals", 0),
                                          previous.get("live_detection_deferred_at", ""), now):
            live = {"repo": repo, "commit": commit, "policy": policy, "period": period,
                    "clone_url": repo_info.get("clone_url") or ""}
            if previous.get("live_lead"):
                live["lead"] = previous["live_lead"]
    if not due and not upkeep_due:
        current = {"status": "current", "ecosystem": policy["ecosystem"],
                   "inventory": previous.get("inventory"),
                   "last_scan": previous.get("last_security_scan", ""),
                   "next_scan": next_due,
                   "deferred": previous.get("deferred", 0),
                   "default_ci": default_ci}
        if live:
            current["live_detection"] = live
        if lead_gap:
            current["upkeep_gaps"] = [lead_gap]
        return current
    result = {"status": "scanned", "ecosystem": policy["ecosystem"],
              "inventory": previous.get("inventory"),
              "created": 0, "upkeep_created": False, "deferred": previous.get("deferred", 0),
              "last_scan": last, "next_scan": next_due, "default_ci": default_ci}
    if live:
        result["live_detection"] = live
    if due:
        ecosystem = policy["ecosystem"]
        adapter = maintenance_ecosystems.get(ecosystem)
        inventory = adapter.inventory(
            lambda name: fetch_file(repo, name, token, ref=commit),
            lambda directory: list_directory(gitea, repo, token, directory, commit)).raw
        inventory["source_commit"] = commit
        result["inventory"] = inventory
        matches = findings(inventory, policy["upstream"], fetch_public, ecosystem=ecosystem)
        # A language without a reachability scanner leaves every row unknown.
        if matches and getattr(adapter, "reachability_tool", None):
            matches = _rank_findings(
                matches, scan_reachability(repo_info.get("clone_url"), commit, token,
                                           ecosystem))
        for row in matches:
            row["source_commit"] = commit
    upkeep_created = 0
    if upkeep_due:
        from . import maintenance_upkeep  # imports this module
        # GitHub lookups are shared across repositories for the upkeep period.
        source_cache_before = _read_source_cache(state_dir)
        source_cache = json.loads(json.dumps(source_cache_before))
        if not dry_run:
            # Counted as failed until it completes, so a check the scan's
            # deadline cuts short (ScanTimeout is not an Exception) backs off too.
            previous["upkeep_deferrals"] = int(previous.get("upkeep_deferrals") or 0) + 1
            previous["upkeep_deferred_at"] = now.isoformat()
            _write_state(state_dir, state_path, previous)
        upkeep = maintenance_upkeep.check(
            maintenance_upkeep.UpkeepContext(
                repo=repo, commit=commit, policy=policy, inventory=result["inventory"] or {},
                read_file=lambda name: fetch_file(repo, name, token, ref=commit),
                fetch=fetch_public, now=now, clone_url=repo_info.get("clone_url") or "",
                token=token, period=period, source_cache=source_cache,
                list_files=lambda directory: list_directory(gitea, repo, token, directory,
                                                            commit)),
            gitea, dry_run=dry_run,
            # Advisories and upkeep share the per-scan issue cap. Upkeep files
            # first: it has a few findings a period, advisories can have a backlog.
            limit=policy["max_new_issues"])
        upkeep_created = upkeep["created"]
        result["upkeep_created"] = upkeep["created"] > 0
        result["upkeep_gaps"] = upkeep["gaps"]
        result["upkeep_incomplete"] = upkeep["incomplete"]
        result.setdefault("new_issues", []).extend(upkeep["new_issues"])
        result.setdefault("refreshed_issues", []).extend(upkeep.get("refreshed_issues", []))
        result["upkeep_deferred"] = upkeep["deferred"]
        # A source that did not answer leaves the period unchecked, so the next
        # scan retries it instead of treating the gap as "nothing found".
        # Notes about what the repository declares cannot change at this
        # commit, so retrying them would only repeat them.
        if not upkeep["incomplete"]:
            # Findings the issue cap deferred are filed by the next scan; the
            # cap is not a failure, so there is no backoff for them.
            if not upkeep["deferred"]:
                previous["last_upkeep_period"] = period
            previous.pop("upkeep_deferrals", None)
            previous.pop("upkeep_deferred_at", None)
        if not dry_run and source_cache != source_cache_before:
            _write_state(state_dir, _source_cache_path(state_dir), source_cache)
    if due:
        result["created"] = publish_findings(repo, matches, token, gitea, dry_run=dry_run,
                                              limit=max(0, policy["max_new_issues"]
                                                        - upkeep_created),
                                              created_rows=result.setdefault("new_issues", []),
                                              ecosystem=ecosystem,
                                              refreshed_rows=result.setdefault(
                                                  "refreshed_issues", []))
        result["deferred"] = pending_findings(
            repo, matches, token, gitea, ecosystem=ecosystem) if not dry_run else max(
            0, len(matches) - result["created"])
        previous["last_security_scan"] = now.isoformat()
        result["last_scan"] = now.isoformat()
        result["next_scan"] = (now + interval).isoformat()
        previous["inventory"] = inventory
        previous["source_commit"] = commit
        previous["policy"] = policy
        previous["deferred"] = result["deferred"]
    if lead_gap:
        result.setdefault("upkeep_gaps", []).append(lead_gap)
        result["upkeep_incomplete"] = True
    if live and live.get("skipped"):
        result.setdefault("upkeep_gaps", []).append(live["skipped"])
    if not dry_run:
        _write_state(state_dir, state_path, previous)
    return result


def _state_path(state_dir, repo):
    return Path(state_dir) / (hashlib.sha256(repo.encode()).hexdigest() + ".json")


def _source_cache_path(state_dir):
    return Path(state_dir) / "github-sources.json"


def _read_source_cache(state_dir):
    try:
        cache = json.loads(_source_cache_path(state_dir).read_text())
    except (OSError, ValueError):
        return {}
    return cache if isinstance(cache, dict) else {}


def _write_state(state_dir, state_path, state):
    Path(state_dir).mkdir(parents=True, exist_ok=True)
    temporary = state_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, sort_keys=True))
    temporary.replace(state_path)


def record_live_detection(state_dir, repo, period, now, *, deferred=False):
    """Record a live-check detection the scanner's live phase ran for `period`.

    A finished run (a finding, a pass or a note) completes the period and
    uses up any upstream lead; a deferred one (ours failed) counts toward the
    backoff and leaves it due.
    """
    state_path = _state_path(state_dir, repo)
    try:
        state = json.loads(state_path.read_text())
    except (FileNotFoundError, ValueError):
        state = {}
    if deferred:
        state["live_detection_deferrals"] = int(state.get("live_detection_deferrals") or 0) + 1
        state["live_detection_deferred_at"] = now.isoformat()
    else:
        state["live_detection_period"] = period
        state.pop("live_detection_deferrals", None)
        state.pop("live_detection_deferred_at", None)
        state.pop("live_lead", None)
    _write_state(state_dir, state_path, state)
