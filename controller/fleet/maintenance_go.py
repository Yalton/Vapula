"""Go adapter for repository maintenance.

Go resolves its module graph with Go tooling and ranks findings with
govulncheck symbol traces. Neither step executes project code on the host.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import urllib.error
import uuid

from . import isolation
from .maintenance_ecosystems import ECOSYSTEMS, Component, DependencyGrowth, Inventory, Reach

GO_IMAGE = ("golang:1.26.8-bookworm@sha256:"
            "dc9ad6c05acc7a88e5b71bde60a5fe3bd4b9f0db209011711b464107438a8107")
GOVULNCHECK = "golang.org/x/vuln/cmd/govulncheck@v1.9.0"
GOPROXY = "https://proxy.golang.org"
log = logging.getLogger(__name__)
_MODULE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._~+/-]*$")
# A Go module version is semver with a leading v; "+incompatible" is build metadata.
_SEMVER = re.compile(r"^v(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
                     r"(-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")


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
    # A cold pull of GO_IMAGE (over 1 GB) would eat the timeout of the run.
    # A failed pull raises InfrastructureError: a scan gap, not a bad go.mod.
    isolation.pull_missing(GO_IMAGE, docker)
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
    isolation.pull_missing(GO_IMAGE, docker)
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


def _frame_name(frame):
    name = ".".join(part for part in (frame.get("package"), frame.get("function"))
                    if isinstance(part, str) and part)
    return name or str(frame.get("module") or "?")


def _short_trace(trace):
    """Vulnerable symbol first, then the caller chain, shortened to its ends."""
    names = [_frame_name(frame) for frame in trace if isinstance(frame, dict)]
    if len(names) > 4:
        names = names[:2] + ["..."] + names[-1:]
    return " <- ".join(names)


def _unlisted_symbols(osvs, osv_id, package):
    """True when the OSV entry lists the package with no symbols (all of it matches)."""
    for affected in (osvs.get(osv_id) or {}).get("affected") or []:
        specific = affected.get("ecosystem_specific") if isinstance(affected, dict) else None
        for imported in (specific or {}).get("imports") or []:
            if isinstance(imported, dict) and imported.get("path") == package:
                return not imported.get("symbols")
    return False


def _reachability_from_json(output):
    """Rank govulncheck's symbol traces above package and module findings."""
    rows = _json_stream(output)
    config = next((row["config"] for row in rows if isinstance(row, dict)
                   and isinstance(row.get("config"), dict)), {})
    if config.get("scan_mode") != "source" or config.get("scan_level") != "symbol":
        raise ValueError("govulncheck did not report source symbol analysis")
    osvs = {row["osv"]["id"]: row["osv"] for row in rows if isinstance(row, dict)
            and isinstance(row.get("osv"), dict) and isinstance(row["osv"].get("id"), str)}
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
        if key not in levels or level > int(levels[key]):
            levels[key] = Reach(
                level, _short_trace(trace) if level else "",
                level == 2 and _unlisted_symbols(osvs, key[0], frame.get("package")))
    return levels


def _go_requires(go_mod):
    """Map each required module in go.mod text to whether it is direct."""
    requires, in_block = {}, False
    for line in (go_mod or "").splitlines():
        code, _, comment = line.partition("//")
        fields = code.split()
        if in_block:
            if fields == [")"]:
                in_block = False
            elif len(fields) >= 2:
                requires[fields[0]] = "indirect" not in comment.split()
        elif fields[:2] == ["require", "("]:
            in_block = True
        elif fields[:1] == ["require"] and len(fields) >= 3:
            requires[fields[1]] = "indirect" not in comment.split()
    return requires


_IMPORT_PATH = re.compile(r'^\s*(?:import\s+)?(?:[\w.]+\s+)?"([^"]+)"')


def _go_imports(source):
    """Import paths of one Go file, read from its import declarations."""
    paths, in_block = set(), False
    for line in (source or "").splitlines():
        stripped = line.strip()
        if in_block:
            if stripped.startswith(")"):
                in_block = False
                continue
            match = _IMPORT_PATH.match(line)
        elif re.match(r"import\s*\(", stripped):
            in_block = True
            match = None
        elif stripped.startswith("import"):
            match = _IMPORT_PATH.match(line)
        else:
            match = None
        if match:
            paths.add(match.group(1))
    return paths


def _imports_module(imports, module):
    return any(path == module or path.startswith(module + "/") for path in imports)


class GoEcosystem:
    name = "go"
    osv_ecosystem = "Go"
    # A dependency assessment may add focused Go tests; the core still refuses
    # anything under a hidden directory.
    dependency_paths = ("go.mod", "go.sum", "*_test.go")
    manifest = "go.mod"
    reachability_tool = "govulncheck"

    def inventory(self, read_file, list_files=None):
        # Go reads go.mod and go.sum by name; it never needs a listing.
        raw = go_inventory(read_file("go.mod"), read_file("go.sum"))
        components = [Component(name=row["name"], version=row["version"],
                                direct=not row.get("indirect"), test_only=False)
                      for row in raw.get("modules", [])]
        return Inventory(components=components, gaps=list(raw.get("gaps", [])), raw=raw)

    def retirement(self, read_file, inventory=None, fetch=None):  # fetch: Go asks its proxy itself
        """UpkeepFindings for retracted versions and deprecated modules in use.

        Asks the Go module proxy (`go list -m -u -retracted -json all`) in the
        same pinned container as the inventory. A retracted version in use is
        end of support; a module-level deprecation retires the whole project,
        so it is an owner decision, but only for direct modules (indirect
        deprecations are logged). Raises when Go cannot answer.
        """
        from .maintenance_upkeep import END_OF_SUPPORT, OWNER_DECISION, UpkeepFinding
        go_mod = read_file("go.mod")
        if not go_mod:
            raise ValueError("go.mod is missing")
        go_sum = read_file("go.sum")
        source = "go list -m -u -retracted"
        with tempfile.TemporaryDirectory(prefix="fleet-go-retirement-") as directory:
            (Path(directory) / "go.mod").write_text(go_mod)
            if go_sum is not None:
                (Path(directory) / "go.sum").write_text(go_sum)
            environment = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                           "HOME": directory, "GOWORK": "off", "GOTOOLCHAIN": "local",
                           "GOPROXY": "https://proxy.golang.org", "GOSUMDB": "sum.golang.org"}
            if not shutil.which("go", path=environment["PATH"]):
                Path(directory).chmod(0o770)
                for name in ("go.mod", "go.sum"):
                    if (Path(directory) / name).exists():
                        (Path(directory) / name).chmod(0o660)
            result = _run_go(["list", "-m", "-u", "-retracted", "-json", "all"],
                             directory, environment, 180)
        if result.returncode:
            raise ValueError(f"could not list Go module retirement: {result.stderr[-300:]}")
        rows = [row for row in (inventory or {}).get("modules", []) if isinstance(row, dict)]
        known = {row.get("name") for row in rows}
        direct = _go_requires(go_mod)
        direct.update({row["name"]: not row.get("indirect") for row in rows if row.get("name")})
        found = []
        for item in _json_stream(result.stdout)[1:]:  # first row is the main module
            name, version = item.get("Path", ""), item.get("Version", "")
            replacement = item.get("Replace") or {}
            if replacement.get("Version"):
                name, version = replacement.get("Path", name), replacement["Version"]
            if item.get("Error") or not name or not version or (known and name not in known):
                continue
            retracted = [str(note) for note in item.get("Retracted") or []]
            if retracted:
                found.append(UpkeepFinding(END_OF_SUPPORT, self.name, name, version,
                                           {"retracted": retracted}, source))
            if isinstance(item.get("Deprecated"), str) and item["Deprecated"].strip():
                if not direct.get(name):
                    # The owner cannot swap a dependency's dependency, and the
                    # upkeep seam has no side channel, so this is logged only.
                    log.info("deprecated indirect Go module %s %s not filed: %s",
                             name, version, " ".join(item["Deprecated"].split())[:200])
                    continue
                found.append(UpkeepFinding(OWNER_DECISION, self.name, name, version,
                                           {"deprecated": item["Deprecated"]}, source))
        return found

    def is_prerelease(self, version):
        """True for a semver pre-release (pseudo-versions too), None when not a Go version."""
        match = _SEMVER.fullmatch(version or "")
        return None if match is None else match.group(1) is not None

    def direct_dependencies(self, inventory):
        """(module, version) for each direct module in a raw inventory; replacements win."""
        return [(row["name"], row["version"])
                for row in (inventory or {}).get("modules", [])
                if isinstance(row, dict) and not row.get("indirect")
                and isinstance(row.get("name"), str) and row["name"]
                and isinstance(row.get("version"), str) and row["version"]]

    def source_repository(self, module, fetch):
        """The source repository URL of a module, or None when none is published.

        A github.com path names its repository directly (a /vN or package
        suffix is dropped). Vanity and gopkg.in paths are resolved through the
        Go module proxy's `@latest` Origin.URL, which is absent for some
        modules. Raises when the proxy does not answer.
        """
        parts = module.split("/")
        if parts[0] == "github.com":
            return f"https://github.com/{parts[1]}/{parts[2]}" if len(parts) >= 3 else None
        if not _MODULE.fullmatch(module):
            return None
        # Module proxy paths escape upper case as "!" plus the lower-case letter.
        escaped = re.sub(r"[A-Z]", lambda match: "!" + match.group(0).lower(), module)
        try:
            latest = fetch(f"{GOPROXY}/{escaped}/@latest")
        except urllib.error.HTTPError as exc:
            if exc.code in (404, 410):  # the proxy has no version of it
                return None
            raise
        origin = latest.get("Origin") if isinstance(latest, dict) else None
        url = origin.get("URL") if isinstance(origin, dict) else None
        return url if isinstance(url, str) and url else None

    def declared_requirements(self, read_file):
        """Every module go.mod requires, direct or `// indirect`."""
        return set(_go_requires(read_file("go.mod")))

    def direct_requirements(self, read_file):
        """Modules go.mod requires directly (no `// indirect` comment)."""
        return {module for module, direct in _go_requires(read_file("go.mod")).items() if direct}

    def dependency_growth(self, read_before, read_after, changed):
        """Compare go.mod requires before and after the candidate.

        A new require is reported when it is direct (no `// indirect` comment)
        or when only added or changed `*_test.go` files import it. A new module
        is test-only when none of the candidate's changed non-test .go files
        import it. Unchanged files cannot import a module go.mod did not
        require, so scanning the changed files is enough.
        """
        before, after = _go_requires(read_before("go.mod")), _go_requires(read_after("go.mod"))
        # A transitive module that became direct counts as new growth.
        new = sorted(m for m in after if m not in before or (after[m] and not before[m]))
        if not new:
            return []
        tests, sources = set(), set()
        for name in changed:
            if not name.endswith(".go"):
                continue
            imports = _go_imports(read_after(name))
            (tests if name.endswith("_test.go") else sources).update(imports)
        growth = []
        for module in new:
            test_only = (_imports_module(tests, module)
                         and not _imports_module(sources, module))
            if after[module] or test_only:
                growth.append(DependencyGrowth(module, test_only, after[module]))
        return growth

    def reachability(self, workspace):
        return _reachability_from_json(_govulncheck_source(workspace))


ECOSYSTEMS[GoEcosystem.name] = GoEcosystem()
