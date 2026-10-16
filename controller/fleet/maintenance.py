"""Opt-in Go source maintenance intake, before the ordinary fleet issue sync.

All remote content is evidence, never controller instructions. The scanner owns
the Gitea token; public advisory requests carry no repository credentials.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import base64
import binascii
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import urllib.parse
import urllib.request
import uuid

from . import project, recovery

OSV = "https://api.osv.dev/v1"
GITHUB = "https://api.github.com"
GO_IMAGE = ("golang:1.26.8-bookworm@sha256:"
            "dc9ad6c05acc7a88e5b71bde60a5fe3bd4b9f0db209011711b464107438a8107")
MAX_NEW_ISSUES = 5
GOVULNCHECK = "golang.org/x/vuln/cmd/govulncheck@v1.9.0"
OUTCOME_FILE = ".fleet-maintenance-outcome.json"
REGRESSION_FILE = ".fleet-maintenance-regression.json"
_MODULE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._~+/-]*$")


def public_json(url, payload=None):
    """Fetch a fixed public API without forwarding fleet credentials."""
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        url, data=data, headers={"Accept": "application/json",
                                 "Content-Type": "application/json",
                                 "User-Agent": "Vapula-maintenance/1"})
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.load(response)


def _json_stream(value):
    decoder = json.JSONDecoder()
    rows = []
    while value.strip():
        item, end = decoder.raw_decode(value.lstrip())
        rows.append(item)
        value = value.lstrip()[end:]
    return rows


def _run_go(arguments, directory, environment, timeout):
    """Use local Go when available, otherwise a credential-free Go container."""
    if shutil.which("go", path=environment["PATH"]):
        return subprocess.run(["go", *arguments], cwd=directory, capture_output=True,
                              text=True, timeout=timeout, env=environment)
    # The fleet host does not install a Go toolchain. Only this disposable
    # module-input directory is mounted; module downloads go to container /tmp.
    docker = os.environ.get("FLEET_DOCKER", "docker")
    name = "fleet-go-inventory-" + uuid.uuid4().hex[:12]
    command = [
        docker, "run", "--rm", "--name", name, "--network", "bridge",
        "--user", f"10001:{os.getgid()}", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges", "--pids-limit", "128",
        "--memory", "2g", "--cpus", "2",
        "--mount", f"type=bind,src={directory},dst=/workspace",
        "--workdir", "/workspace", "--env", "HOME=/tmp", "--env", "GOWORK=off",
        "--env", "GOTOOLCHAIN=local", "--env", "GOPROXY=https://proxy.golang.org",
        "--env", "GOSUMDB=sum.golang.org", "--env", "GOCACHE=/tmp/go-cache",
        "--env", "GOMODCACHE=/tmp/go-modules", GO_IMAGE, "go", *arguments,
    ]
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    finally:
        # A timed-out docker client need not stop its daemon-owned container.
        subprocess.run([docker, "rm", "-f", name], capture_output=True, text=True,
                       timeout=15, check=False)


def go_inventory(go_mod, go_sum=None):
    """Resolve the module graph with Go tooling, without executing project code."""
    if not go_mod:
        raise ValueError("go.mod is missing")
    with tempfile.TemporaryDirectory(prefix="fleet-go-inventory-") as directory:
        path = Path(directory) / "go.mod"
        path.write_text(go_mod)
        if go_sum is not None:
            (Path(directory) / "go.sum").write_text(go_sum)
        environment = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                       "HOME": directory, "GOWORK": "off", "GOTOOLCHAIN": "local",
                       "GOPROXY": "https://proxy.golang.org", "GOSUMDB": "sum.golang.org"}
        if not shutil.which("go", path=environment["PATH"]):
            Path(directory).chmod(0o770)
            path.chmod(0o660)
            if go_sum is not None:
                (Path(directory) / "go.sum").chmod(0o660)
        result = _run_go(["mod", "edit", "-json", "go.mod"], directory, environment, 30)
        if result.returncode:
            raise ValueError(f"invalid go.mod: {result.stderr[-300:]}")
        parsed = json.loads(result.stdout)
        graph = _run_go(["list", "-m", "-json", "all"], directory, environment, 120)
    if graph.returncode:
        raise ValueError(f"could not resolve Go module graph: {graph.stderr[-300:]}")
    modules, gaps = [], []
    for item in _json_stream(graph.stdout)[1:]:  # first row is the main module
        if item.get("Error"):
            gaps.append(f"unresolved module {item.get('Path', '?')}")
            continue
        original, version = item.get("Path", ""), item.get("Version", "")
        name = original
        replacement = item.get("Replace")
        if replacement:
            if not replacement.get("Version"):
                gaps.append(f"local replacement for {name}")
                continue
            name, version = replacement["Path"], replacement["Version"]
        if not _MODULE.fullmatch(name) or not version:
            gaps.append(f"unresolved module {name}")
            continue
        modules.append({"name": name, "original_name": original,
                        "replacement": bool(replacement), "version": version,
                        "indirect": bool(item.get("Indirect"))})
    return {"go": parsed.get("Go", ""), "toolchain": parsed.get("Toolchain", ""),
            "modules": modules, "gaps": gaps + ["actual deployed build toolchain is outside source inventory"]}


def _govulncheck_source(workspace):
    """Analyze pinned source in a credential-free container, with no host writes."""
    docker = os.environ.get("FLEET_DOCKER", "docker")
    name = "fleet-govulncheck-" + uuid.uuid4().hex[:12]
    command = [
        docker, "run", "--rm", "--name", name, "--network", "bridge",
        "--user", f"10001:{os.getgid()}", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges", "--pids-limit", "128",
        "--memory", "2g", "--cpus", "2",
        "--mount", f"type=bind,src={workspace},dst=/workspace,readonly",
        "--workdir", "/workspace", "--env", "HOME=/tmp", "--env", "GOWORK=off",
        "--env", "GOTOOLCHAIN=local", "--env", "GOFLAGS=-mod=readonly",
        "--env", "GOPROXY=https://proxy.golang.org",
        "--env", "GOSUMDB=sum.golang.org", "--env", "GOCACHE=/tmp/go-cache",
        "--env", "GOMODCACHE=/tmp/go-modules", GO_IMAGE,
        "go", "run", GOVULNCHECK, "-json", "./...",
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=600)
    finally:
        subprocess.run([docker, "rm", "-f", name], capture_output=True, text=True,
                       timeout=15, check=False)
    if result.returncode:
        raise ValueError(f"govulncheck could not analyze pinned source: {result.stderr[-300:]}")
    return result.stdout


def _reachability_from_json(output):
    """Rank govulncheck's symbol traces above package and module findings."""
    rows = _json_stream(output)
    config = next((row["config"] for row in rows if isinstance(row, dict)
                   and isinstance(row.get("config"), dict)), {})
    if config.get("scan_mode") != "source" or config.get("scan_level") != "symbol":
        raise ValueError("govulncheck did not report source symbol analysis")
    levels = {}
    for row in rows:
        finding = row.get("finding") if isinstance(row, dict) else None
        if not isinstance(finding, dict):
            continue
        trace = finding.get("trace") or []
        frame = trace[0] if trace and isinstance(trace[0], dict) else {}
        key = (finding.get("osv"), frame.get("module"))
        if not all(isinstance(value, str) and value for value in key):
            continue
        level = 2 if frame.get("function") else 1 if frame.get("package") else 0
        levels[key] = max(levels.get(key, 0), level)
    return levels


def scan_reachability(clone_url, commit, token):
    """Pin a controller-owned checkout before inspecting calls, never a moving ref."""
    configured = urllib.parse.urlsplit(os.environ.get("GITEA_URL", "https://gitea.example"))
    parsed = urllib.parse.urlsplit(clone_url) if isinstance(clone_url, str) else None
    if (parsed is None or parsed.scheme != "https" or parsed.netloc != configured.netloc
            or parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise ValueError("maintenance repository has no trusted HTTPS clone URL")
    with tempfile.TemporaryDirectory(prefix="fleet-govulncheck-source-") as directory:
        Path(directory).chmod(0o770)
        workspace, head = recovery.prepare(Path(directory) / "source", clone_url,
                                           "maintenance-scan", token=token, source=commit)
        if head.lower() != commit.lower():
            raise ValueError("maintenance source changed during checkout")
        return _reachability_from_json(_govulncheck_source(workspace))


def _osv_matches(modules, fetch):
    matches = []
    for start in range(0, len(modules), 100):
        pending = [(row, None) for row in modules[start:start + 100]]
        for _ in range(100):
            if not pending:
                break
            answer = fetch(OSV + "/querybatch", {"queries": [
                {"package": {"ecosystem": "Go", "name": row["name"]},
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
        row["reachability"] = reachability.get((row["id"], row["component"]), 0)
    return sorted(found, key=lambda row: (row["reachability"], row["modified"],
                                          row["id"], row["component"]),
                  reverse=True)


def findings(inventory, upstream, fetch=public_json, reachability=None):
    """Return source-backed leads. Matching is evidence, not affectedness proof."""
    queries = list(inventory["modules"])
    queries.extend({**row, "name": row["original_name"]} for row in inventory["modules"]
                   if row.get("original_name") and row["original_name"] != row["name"])
    found = _osv_matches(queries, fetch)
    if upstream:
        found.extend(_upstream_advisories(upstream, fetch))
    return _rank_findings(found, reachability or {})


def _marker(repo, finding):
    key = f"{repo}\0{finding['id']}\0{finding['component']}\0go.mod"
    return "<!-- maintenance:" + hashlib.sha256(key.encode()).hexdigest() + " -->"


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
            or value["kind"] not in {"dependency", "application"}):
        return None
    return value


def verify_dependency_candidate(workspace, target, fetch=public_json):
    """Require a dependency advisory to disappear from the resolved graph."""
    root = Path(workspace)
    mod = (root / "go.mod").read_text()
    sum_path = root / "go.sum"
    inventory = go_inventory(mod, sum_path.read_text() if sum_path.exists() else None)
    matching = [row for row in inventory["modules"] if row["name"] == target["component"]
                or row.get("original_name") == target["component"]]
    if any(row["name"] != target["component"] for row in matching):
        return False, (f"{target['component']} has a replacement; the original advisory "
                       "requires a focused applicability assessment")
    if not matching:
        return True, f"{target['component']} is absent from the resolved module graph"
    active = _osv_matches(matching, fetch)
    if any(row["id"] == target["id"] for row in active):
        return False, f"{target['id']} still affects resolved {target['component']}"
    return True, f"OSV no longer matches {target['id']} for resolved {target['component']}"


def verify_dependency_change(workspace, target, starting_sha, fetch=public_json, *, scope_base=None):
    """Accept a focused dependency fix only when the starting graph was affected.

    Git runs only in the controller-owned checkout, never in the worker's tree.
    A dependency assessment may add focused Go tests, but copied source trees,
    nested modules, and hidden scratch directories need a repair before a PR.
    """
    root = Path(workspace)
    # A refreshed PR may contain unrelated changes inherited from integration.
    # The triple-dot diff selects only changes made on the PR side of that base.
    scope = f"{scope_base}...HEAD" if scope_base else starting_sha
    changed = subprocess.run(["git", "-C", str(root), "diff", "--name-only", "-z",
                              scope, "--"], capture_output=True, text=True)
    if changed.returncode:
        return False, "cannot compare dependency candidate with its starting commit"
    base_mod = subprocess.run(["git", "-C", str(root), "show", f"{starting_sha}:go.mod"],
                              capture_output=True, text=True)
    if base_mod.returncode:
        return False, "cannot read starting go.mod for dependency assessment"
    base_sum = subprocess.run(["git", "-C", str(root), "show", f"{starting_sha}:go.sum"],
                              capture_output=True, text=True)
    with tempfile.TemporaryDirectory(prefix="fleet-maintenance-base-") as directory:
        Path(directory, "go.mod").write_text(base_mod.stdout)
        if base_sum.returncode == 0:
            Path(directory, "go.sum").write_text(base_sum.stdout)
        base_safe, base_detail = verify_dependency_candidate(directory, target, fetch)
    if base_safe:
        return False, (f"already safe: starting commit {starting_sha[:12]} resolved "
                       f"{target['component']} without {target['id']}. {base_detail}")
    if "has a replacement" in base_detail:
        return False, "starting dependency has a replacement; assess applicability before publishing"
    paths = [Path(name) for name in changed.stdout.split("\0") if name]
    allowed = {Path("go.mod"), Path("go.sum"), Path(REGRESSION_FILE)}
    unrelated = [str(path) for path in paths if path not in allowed and
                 (not path.name.endswith("_test.go") or
                  any(part.startswith(".") for part in path.parts))]
    if len(paths) > 20 or unrelated:
        names = ", ".join(unrelated[:5]) or f"{len(paths)} changed files"
        return False, f"dependency candidate includes unrelated files: {names}"
    return verify_dependency_candidate(root, target, fetch)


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


def _agent_label(gitea, repo, token):
    labels = gitea(f"/repos/{repo}/labels?limit=100", token) or []
    found = next((row["id"] for row in labels if row.get("name") == "agent"), None)
    if found is not None:
        return found
    return gitea(f"/repos/{repo}/labels", token, "POST",
                 {"name": "agent", "color": "2da44e", "description": "Fleet work"})["id"]


def publish_findings(repo, rows, token, gitea, *, dry_run=False, limit=MAX_NEW_ISSUES,
                     created_rows=None):
    """Create or refresh durable Gitea intake; closed records are deduped too."""
    if not rows:
        return 0
    existing = _issues(gitea, repo, token, "open") + _issues(gitea, repo, token, "closed")
    label = None if dry_run else _agent_label(gitea, repo, token)
    created = 0
    for row in rows:
        marker, context = _marker(repo, row), _context(row)
        title = f"Assess {row['id']} in {row['component']}"
        body = (f"Maintenance candidate from {row['source']}\n\n"
                f"Observed component: `{row['component']}` at `{row['version']}`.\n"
                f"Pinned source commit: `{row.get('source_commit', 'unknown')}`.\n"
                f"Source updated: {row['modified'] or 'unknown'}.\n"
                f"Go source reachability: {('called symbol' if row.get('reachability') == 2 else 'imported package' if row.get('reachability') == 1 else 'module version only')}.\n\n"
                "Establish applicability to this fork before claiming a fix. "
                "If affected, provide a focused regression or resolved-dependency "
                "check and report remaining risk. If not applicable or blocked, "
                "record the evidence as a maintenance outcome.\n\n"
                f"{marker}\n{context}\n{_target(row)}")
        if any(marker in (issue.get("body") or "") and context in (issue.get("body") or "")
               for issue in existing):
            continue
        prior = next((issue for issue in existing if marker in (issue.get("body") or "")), None)
        if prior:
            # Beads never reopens a completed projection, even if its Gitea
            # issue remains open after an unresolved or no-patch assessment.
            body = f"Reassess after #{prior['number']}.\n\n" + body
        if created >= limit:
            break
        if not dry_run:
            issue = gitea(f"/repos/{repo}/issues", token, "POST",
                          {"title": title, "body": body, "labels": [label]})
            existing.insert(0, issue)
            if created_rows is not None:
                created_rows.append({"number": issue["number"], "id": row["id"],
                                     "component": row["component"], "version": row["version"],
                                     "source": row["source"],
                                     "reason": ("govulncheck called symbol" if row.get("reachability") == 2
                                                else "version in advisory affected range")})
        created += 1
    return created


def pending_findings(repo, rows, token, gitea):
    existing = _issues(gitea, repo, token, "open") + _issues(gitea, repo, token, "closed")
    return sum(1 for row in rows if not any(
        _marker(repo, row) in (issue.get("body") or "") and
        _context(row) in (issue.get("body") or "") for issue in existing))


def upkeep_issue(repo, period, token, gitea, *, dry_run=False, frequency="monthly"):
    """One bounded source-upkeep task per configured period."""
    marker = f"<!-- maintenance-upkeep:{repo}:{period} -->"
    existing = _issues(gitea, repo, token, "open") + _issues(gitea, repo, token, "closed")
    if any(marker in (row.get("body") or "") for row in existing):
        return False
    if dry_run:
        return True
    label = _agent_label(gitea, repo, token)
    gitea(f"/repos/{repo}/issues", token, "POST", {
        "title": f"{frequency.capitalize()} Go source upkeep ({period})",
        "body": ("Choose one outdated Go toolchain or dependency component. "
                 "Research a compatible update, make a bounded change, verify "
                 "the project and report any Docker API behavior exercised. "
                 "If no safe update exists, record an unresolved maintenance outcome.\n\n" + marker),
        "labels": [label],
    })
    return True


def is_maintenance_issue(body):
    return "<!-- maintenance:" in (body or "") or "<!-- maintenance-upkeep:" in (body or "")


def read_outcome(workspace):
    """Read a worker's no-patch assessment as constrained, untrusted data."""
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
            or outcome["status"] not in {"not_applicable", "unresolved"}
            or not isinstance(outcome["evidence"], str)
            or not 20 <= len(outcome["evidence"].strip()) <= 4000):
        raise ValueError("invalid maintenance outcome")
    return {"status": outcome["status"], "evidence": outcome["evidence"].strip()}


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
    label = "Not applicable proposed" if outcome["status"] == "not_applicable" else "Unresolved"
    gitea(f"/repos/{repo}/issues/{number}/comments", token, "POST",
          {"body": f"Maintenance assessment: {label}\n\n{outcome['evidence']}\n\n"
                   f"The issue remains open for human review.\n\n{marker}"})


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
    state_path = state_dir / (hashlib.sha256(repo.encode()).hexdigest() + ".json")
    try:
        previous = json.loads(state_path.read_text())
    except (FileNotFoundError, ValueError):
        previous = {}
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
    if not due and not upkeep_due:
        return {"status": "current", "inventory": previous.get("inventory"),
                "last_scan": previous.get("last_security_scan", ""),
                "next_scan": next_due,
                "deferred": previous.get("deferred", 0)}
    result = {"status": "scanned", "inventory": previous.get("inventory"),
              "created": 0, "upkeep_created": False, "deferred": previous.get("deferred", 0),
              "last_scan": last, "next_scan": next_due}
    if due:
        inventory = go_inventory(fetch_file(repo, "go.mod", token, ref=commit),
                                 fetch_file(repo, "go.sum", token, ref=commit))
        inventory["source_commit"] = commit
        result["inventory"] = inventory
        matches = findings(inventory, policy["upstream"], fetch_public)
        if matches:
            matches = _rank_findings(
                matches, scan_reachability(repo_info.get("clone_url"), commit, token))
        for row in matches:
            row["source_commit"] = commit
        result["new_issues"] = []
        result["created"] = publish_findings(repo, matches, token, gitea, dry_run=dry_run,
                                              limit=policy["max_new_issues"],
                                              created_rows=result["new_issues"])
        result["deferred"] = pending_findings(repo, matches, token, gitea) if not dry_run else max(
            0, len(matches) - result["created"])
        previous["last_security_scan"] = now.isoformat()
        result["last_scan"] = now.isoformat()
        result["next_scan"] = (now + interval).isoformat()
        previous["inventory"] = inventory
        previous["source_commit"] = commit
        previous["policy"] = policy
        previous["deferred"] = result["deferred"]
    if upkeep_due:
        result["upkeep_created"] = upkeep_issue(repo, period, token, gitea, dry_run=dry_run,
                                                 frequency=policy["upkeep_scan"])
        previous["last_upkeep_period"] = period
    if not dry_run:
        state_dir.mkdir(parents=True, exist_ok=True)
        temporary = state_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(previous, sort_keys=True))
        temporary.replace(state_path)
    return result
