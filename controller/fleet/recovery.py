"""Deterministic recovery and publication of an agent candidate workspace.

Agents are allowed to make a candidate; this module is the controller-owned
boundary that decides whether it is proven well enough to publish.  All git
operations are deliberately non-force and are safe to replay after a scanner
crash: a successfully-created commit is discovered before another is made.
"""

from __future__ import annotations

from dataclasses import dataclass
import shutil
import json
import subprocess
import base64
import os
import re
import tempfile
import tomllib
from urllib.parse import urlsplit
from pathlib import Path

from fleet import core_dumps, evidence, flaky, isolation, project, verify_env


@dataclass(frozen=True)
class Candidate:
    workspace: Path
    head: str
    changed: bool
    detail: str


@dataclass(frozen=True)
class Verification:
    passed: bool
    detail: str
    # The verifier ran out of time: a slow or loaded host as often as the candidate (vap-jxf7).
    timed_out: bool = False
    # Tests that failed once and passed when rerun alone (vap-p82y); empty when none did.
    flaky: tuple[str, ...] = ()
    # Non-empty when verification passed with a caveat (e.g. pre-existing base failure or no tests/, vap-v352).
    note: str = ""
    exit_code: int | None = None
    # SHA-256 of the primary command's whole output, elapsed times masked (isolation.output_digest).
    output_digest: str | None = None
    # Non-empty when verification could not run because the environment is broken, naming the missing piece.
    environment_fault: str = ""
    # Set when the verify ran out of time and its repository's limit grew to this for the next one (vap-vel1).
    raised_timeout: int = 0


# The most a rerun of a failed verification's failing tests may take (vap-p82y): a few
# tests, not the suite. Less than FLAKY_RERUN_MINIMUM left is not worth a rerun.
FLAKY_RERUN_TIMEOUT = 600
FLAKY_RERUN_MINIMUM = 60


def flaky_rerun_timeout(timeout, left=None):
    """The rerun's timeout, or None when *left* (seconds the caller can spare) is too short."""
    seconds = min(timeout, FLAKY_RERUN_TIMEOUT, *(() if left is None else (left,)))
    return seconds if seconds >= FLAKY_RERUN_MINIMUM else None


def _timed_out(passed, detail):
    return not passed and detail.rsplit("\n", 1)[-1].startswith(isolation.TIMED_OUT)


# Tool caches the worker image keeps inside the checkout (CARGO_HOME lives
# here), so downloaded dependencies reach the offline verifier. Every prepared
# checkout excludes it from Git: it is never committed, whatever the
# repository's own .gitignore says.
TOOL_CACHE = ".fleet-cache"
VERIFY_TIMEOUT_SECONDS = int(os.environ.get("FLEET_VERIFY_TIMEOUT", "300"))
_ZERO_UNITTESTS = re.compile(r"\bRan\s+0\s+tests?\b")
_ENV_MISSING_MODULE = re.compile(r"ModuleNotFoundError:\s*No module named ['\"]([^'\"]+)['\"]")
_ENV_IMPORT_MODULE = re.compile(r"ImportError:\s*No module named ([^\s'\"]+)")
_ENV_MISSING_CMD = re.compile(r"(?:^|\n)(?:/bin/sh:\s*\d+:\s*)?([^\s:]+):\s*(?:command )?not found\b")


def detect_environment_fault(detail: str) -> str | None:
    """Return a short description naming the missing piece when verification could not run."""
    if not detail:
        return None
    match = _ENV_MISSING_MODULE.search(detail) or _ENV_IMPORT_MODULE.search(detail)
    if match:
        return f"missing Python package '{match.group(1)}'"
    match = _ENV_MISSING_CMD.search(detail)
    if match:
        return f"missing command '{match.group(1)}'"
    match = verify_env.NETWORK_FAULT.search(detail)
    if match:
        return f"the offline verifier has no network ({match.group(0)})"
    for prefix in ("could not create verifier:", "verifier could not be created",
                   "no Python image for this candidate:",
                   "offline install from the prefetched wheelhouse failed", verify_env.PREPARE_FAILED):
        if prefix in detail:
            for line in detail.splitlines():
                if prefix in line:
                    return line.strip()[:200]
            return prefix.rstrip(":")
    return None


def run_toml_timeout(workspace: Path) -> int | None:
    """Return the per-repo verification timeout from .vapula/run.toml when valid, else None."""
    run_toml = Path(workspace) / ".vapula" / "run.toml"
    if not run_toml.is_file():
        return None
    try:
        parsed = tomllib.loads(run_toml.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    raw = parsed.get("timeout")
    low, high = project.VERIFY_TIMEOUT_RANGE
    if isinstance(raw, int) and not isinstance(raw, bool) and low <= raw <= high:
        return raw
    return None


def _worker_runtime_path(path: Path) -> bool:
    """Keep LEGACY agent-server conversation state out of the code candidate.

    ``openhands-agent-server`` wrote private, worker-owned conversation state
    below its working directory; a checkout such a worker left may still hold it.  It is neither source nor an allowed result
    to publish; treating it as a change also makes a stopped worker impossible
    to import once its restrictive files are encountered.
    """
    return isolation.is_runtime_path(path)


def _candidate_paths(source: Path):
    """Yield candidate-relative entries, skipping Git metadata and runtime state.

    This never runs Git in *source*: a worker controls its ``.git`` directory
    and could configure hooks or ``core.fsmonitor`` to execute on the host.
    """
    def unreadable(error: OSError):
        # Silently skipping an unreadable directory would import the candidate
        # without its contents and delete the matching tracked files.
        raise RuntimeError(f"candidate path is unreadable: {error.filename}") from error

    for root, directories, files in os.walk(source, topdown=True, onerror=unreadable,
                                            followlinks=False):
        current = Path(root).relative_to(source)
        directories[:] = [
            name for name in directories
            if name != ".git" and not (current == Path(".") and name in (".fleet-repos", evidence.ROOT, ".fleet-discoveries.json"))
            and not _worker_runtime_path(current / name)
        ]
        for name in [*directories, *files]:
            if name != ".git" and not (current == Path(".") and name in (".fleet-repos", evidence.ROOT, ".fleet-discoveries.json")):
                yield current / name


_SCP_URL = re.compile(r"^(?:[^@/\s]+@)?([^:/\s]+):(.+)$")


def _credential_env(token: str, remote_url: str) -> dict[str, str]:
    parsed = urlsplit(remote_url)
    if parsed.scheme != "https" or not parsed.netloc:
        return dict(os.environ)
    credential = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {**os.environ, "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"http.{parsed.scheme}://{parsed.netloc}/.extraheader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Basic {credential}"}


def _parse_gitmodules(workspace: Path) -> list[tuple[str, str]]:
    """Read (path, url) pairs from .gitmodules without running repository hooks."""
    gitmodules = workspace / ".gitmodules"
    if not gitmodules.is_file():
        return []
    res = subprocess.run(
        ["git", "config", "--file", str(gitmodules), "--get-regexp", r"^submodule\..*\.(path|url)$"],
        text=True, capture_output=True, check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return []
    entries: dict[str, dict[str, str]] = {}
    for line in res.stdout.splitlines():
        key, sep, value = line.partition(" ")
        if not sep:
            continue
        if key.startswith("submodule.") and key.endswith(".path"):
            name = key[len("submodule."):-len(".path")]
            entries.setdefault(name, {})["path"] = value.strip()
        elif key.startswith("submodule.") and key.endswith(".url"):
            name = key[len("submodule."):-len(".url")]
            entries.setdefault(name, {})["url"] = value.strip()
    return [(item["path"], item["url"]) for item in entries.values() if item.get("path") and item.get("url")]


def _submodule_same_host(sub_url: str, clean_url: str) -> bool:
    """True when *sub_url* targets the same host as *clean_url* (or is relative to it)."""
    sub_url = (sub_url or "").strip()
    if not sub_url:
        return False
    parsed = urlsplit(clean_url)
    if parsed.scheme in ("http", "https") and parsed.hostname:
        host = parsed.hostname.casefold()
        if sub_url.startswith(("./", "../")):
            return True
        if "://" in sub_url:
            sub_parsed = urlsplit(sub_url)
            return sub_parsed.scheme in ("http", "https", "ssh") and (sub_parsed.hostname or "").casefold() == host
        scp = _SCP_URL.match(sub_url)
        if scp:
            return scp.group(1).casefold() == host
        return False
    if parsed.scheme in ("", "file"):
        if sub_url.startswith(("./", "../", "file://")):
            return True
        if "://" not in sub_url and not _SCP_URL.match(sub_url):
            return True
    return False


def _submodule_env(token: str, clean_url: str) -> dict[str, str]:
    """Ephemeral GIT_CONFIG_* env for same-host submodule fetch (never persisted to .git/config)."""
    parsed = urlsplit(clean_url)
    pairs: list[tuple[str, str]] = []
    if parsed.scheme in ("http", "https") and parsed.netloc and parsed.hostname:
        base = f"{parsed.scheme}://{parsed.netloc}/"
        host = parsed.hostname
        if token and parsed.scheme == "https":
            credential = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            pairs.append((f"http.{base}.extraheader", f"Authorization: Basic {credential}"))
        pairs.append((f"url.{base}.insteadOf", f"git@{host}:"))
        pairs.append((f"url.{base}.insteadOf", f"ssh://git@{host}/"))
        if parsed.port:
            pairs.append((f"url.{base}.insteadOf", f"ssh://git@{host}:{parsed.port}/"))
    elif parsed.scheme in ("", "file"):
        pairs.append(("protocol.file.allow", "always"))
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG_")}
    if pairs:
        env["GIT_CONFIG_COUNT"] = str(len(pairs))
        for idx, (key, value) in enumerate(pairs):
            env[f"GIT_CONFIG_KEY_{idx}"] = key
            env[f"GIT_CONFIG_VALUE_{idx}"] = value
    return env


def _init_same_host_submodules(workspace: Path, clean_url: str, *, token: str) -> list[str]:
    """Initialize same-host git submodules on the host using ephemeral credentials/URL rewrites."""
    entries = _parse_gitmodules(workspace)
    paths = [path for path, url in entries if _submodule_same_host(url, clean_url)]
    if not paths:
        return []
    subprocess.run(
        ["git", "-c", "maintenance.auto=false", "-C", str(workspace),
         "submodule", "update", "--init", "--recursive", "--", *paths],
        check=True, capture_output=True, text=True,
        env=_submodule_env(token, clean_url),
    )
    return paths


def _git(workspace: Path, *args: str, check: bool = True,
         token: str | None = None, remote_url: str | None = None) -> subprocess.CompletedProcess[str]:
    """Run git without ever writing authentication into a repository remote.

    The extra HTTP header exists only in the subprocess environment.  In
    particular, do not replace this with a token-bearing origin URL: that URL
    is visible to the worker and can survive a controller crash in .git/config.
    """
    env = None
    if token:
        if remote_url is None:
            remote_url = _git(workspace, "remote", "get-url", "origin").stdout.strip()
        env = _credential_env(token, remote_url)
    return subprocess.run(
        ["git", "-c", "maintenance.auto=false", "-C", str(workspace), *args], text=True, capture_output=True,
        check=check, env=env,
    )


def inspect_trusted(workdir: str | Path) -> Candidate | None:
    """Stage and describe changes in a controller-owned checkout.

    Never call this on a worker checkout: Git honours repository configuration
    such as ``core.fsmonitor``, so running it there executes worker code.
    """
    workspace = Path(workdir)
    _git(workspace, "add", "-A")
    head = _git(workspace, "rev-parse", "HEAD").stdout.strip()
    if _git(workspace, "diff", "--cached", "--quiet", check=False).returncode == 0:
        return None
    changed_paths = _git(workspace, "diff", "--cached", "--name-only",
                         "--diff-filter=ACMRT", "-z").stdout.split("\0")
    generated = [name for name in changed_paths if name and _generated_artifact(name)]
    if generated:
        names = ", ".join(sorted(generated)[:10])
        return Candidate(workspace, head, True, f"generated artifacts rejected: {names}")
    leaked = credential_leaks(workspace)
    if leaked:
        return Candidate(workspace, head, True, f"credential rejected: {', '.join(leaked[:10])}")
    checked = _git(workspace, "diff", "--cached", "--check", check=False)
    if checked.returncode:
        return Candidate(workspace, head, True, f"git diff --check failed: {checked.stdout}{checked.stderr}".strip())
    return Candidate(workspace, head, True, "candidate changes found")


class CredentialFound(RuntimeError):
    """A staged change carries a sign-in token or an agent's credential home."""


# Google OAuth tokens as Antigravity stores them: an access token (ya29.) and a
# refresh token (1//0...). Long minimums keep code such as ``n 1//2`` out.
_GOOGLE_TOKEN = re.compile(rb"ya29\.[A-Za-z0-9_-]{20,}|1//0[A-Za-z0-9_-]{30,}")
# Google sign-in files (agy's and Gemini CLI's file storage), refused anywhere. A
# repository's own Gemini CLI config under .gemini/ (settings.json, commands/) is
# not: the token scan above still catches a token written into it.
_CREDENTIAL_FILES = {"oauth_creds.json", "google_accounts.json", "mcp-oauth-tokens.json"}


def _credential_path(name: str) -> bool:
    """Whether *name* is a sign-in file, agy's own directory, or the worker's home mount."""
    parts = Path(name).parts
    return (Path(name).name in _CREDENTIAL_FILES or "fleet-agy" in parts
            or any(a == ".gemini" and b.startswith("antigravity") for a, b in zip(parts, parts[1:])))


def credential_leaks(workdir: str | Path) -> list[str]:
    """Staged paths that hold a Google token or sit in a credential home, sorted.

    Only names are returned, never the matched text: the result is shown to the owner.
    """
    workspace = Path(workdir)
    names = _git(workspace, "diff", "--cached", "--name-only", "--diff-filter=ACMRT", "-z").stdout.split("\0")
    found = {name for name in names if name and _credential_path(name)}
    diff = subprocess.run(["git", "-c", "maintenance.auto=false", "-C", str(workspace), "diff", "--cached", "--text", "--no-color",
                           "--no-ext-diff", "--no-textconv", "-U0", "--diff-filter=ACMRT"],
                          capture_output=True, check=True).stdout
    current = ""
    for line in diff.splitlines():
        if line.startswith(b"+++ "):
            current = line[4:].decode(errors="replace").removeprefix("b/")
        elif line.startswith(b"+") and _GOOGLE_TOKEN.search(line):
            found.add(current)
    return sorted(found)


def _refuse_credentials(workspace: Path) -> None:
    leaked = credential_leaks(workspace)
    if leaked:
        raise CredentialFound(f"credential rejected: {', '.join(leaked[:10])}")


def tracked(workdir: str | Path, sha: str, name: str) -> bool:
    """Whether *name* is in commit *sha* of a controller-owned checkout."""
    return _git(Path(workdir), "cat-file", "-e", f"{sha}:{name}", check=False).returncode == 0


def _generated_artifact(name: str) -> bool:
    parts = Path(name).parts
    return (any(part == "__pycache__" or part.endswith(".egg-info") for part in parts)
            or name.endswith((".pyc", ".pyo")))


def publication_rejected(candidate: Candidate) -> bool:
    return candidate.detail.startswith(("git diff --check failed", "generated artifacts rejected:",
                                        "credential rejected:"))


def _heal_environment(candidate, command, timeout, rerun_seconds, primary, first, env_fault):
    """Fix the environment after an environment failure and verify once more (vap-4vqk.8).

    Returns (passed, detail, exit_code, digest, environment_fault). A missing
    module that is the checkout's own or not on PyPI, or a network need that a
    warm-up could not satisfy, is the candidate's own fault: the fault is
    cleared so it is repaired. Anything else that still fails stays an
    environment fault. When the scan has no room for the fix and a second
    verify, the fix is left to the next verify's preparation (defer_heal).
    """
    if verify_env.PREPARE_FAILED in first[1]:
        return (*first, env_fault)  # an infrastructure failure, retried next scan
    room = rerun_seconds() if rerun_seconds else None
    try:
        if room is not None and room < 2 * timeout:
            healed = verify_env.defer_heal(candidate.workspace, first[1])
            return (*first, "" if healed == "" else env_fault)
        healed = verify_env.heal(isolation, candidate.workspace, command, first[1], timeout)
    except verify_env.PrepareError as exc:
        return (*first, f"{env_fault}; {exc}")
    if not healed:
        return (*first, "" if healed == "" else env_fault)
    passed, detail, exit_code, digest = primary()
    if passed:
        return True, f"environment: {healed}\n{detail}", None, None, ""
    fault = "" if _timed_out(passed, detail) else (detect_environment_fault(detail) or "")
    if fault.startswith("the offline verifier has no network"):
        fault = ""  # the tests need network at run time even with everything fetched: the candidate's fault
    return passed, f"environment: {healed}, then:\n{detail}"[-12000:], exit_code, digest, fault


def verify(candidate: Candidate, command: str, *, timeout_seconds: float | None = None,
           ecosystem: str | None = None, e2e_command: str | None = None,
           e2e_timeout_seconds: float | None = None, rerun_seconds=None,
           capture_exit_code: bool = False, skip_tests: bool = False) -> Verification:
    """Verify a frozen candidate copy in a fresh no-network container.

    *timeout_seconds* is the project's .fleet.json verify_timeout_seconds;
    None means the fleet-wide limit. *ecosystem* is a maintenance candidate's
    enrolled ecosystem (isolation.verify); None for every other candidate.
    *rerun_seconds*, when given, returns how long a rerun of failing tests may take
    (the scanner's deadline); see fleet/flaky.py.
    *capture_exit_code* records the primary command's status for base comparison.
    *skip_tests* runs only the configured E2E check after a publication waiver.
    """
    timeout = (run_toml_timeout(candidate.workspace) or VERIFY_TIMEOUT_SECONDS) if timeout_seconds is None else timeout_seconds
    # What this repository has needed before, when that is more (vap-vel1).
    timeout = max(timeout, verify_env.learned_timeout(source=candidate.workspace))
    options = {"timeout_seconds": timeout, **({"ecosystem": ecosystem} if ecosystem else {})}
    exit_code = digest = None

    def primary():
        if capture_exit_code:
            return isolation.verify_with_status(candidate.workspace, command, **options)
        return (*isolation.verify(candidate.workspace, command, **options), None, None)

    if skip_tests:
        passed, detail = True, ""
    else:
        passed, detail, exit_code, digest = primary()
    timed_out = _timed_out(passed, detail)
    env_fault = "" if (passed or timed_out) else (detect_environment_fault(detail) or "")
    if env_fault and not ecosystem:
        passed, detail, exit_code, digest, env_fault = _heal_environment(
            candidate, command, timeout, rerun_seconds, primary, (passed, detail, exit_code, digest), env_fault)
        timed_out = _timed_out(passed, detail)
    raised = verify_env.note_timeout(candidate.workspace, timeout) if timed_out else 0
    flaky_tests = ()
    rerun = None if (passed or timed_out or env_fault) else flaky.rerun_command(command, detail)
    rerun_timeout = rerun and flaky_rerun_timeout(timeout, rerun_seconds() if rerun_seconds else None)
    if rerun and rerun_timeout:
        # One second opinion for the tests that failed (vap-p82y): a pass means the host,
        # not the candidate, failed them. Any other result keeps the first failure.
        again, again_detail = isolation.verify(candidate.workspace, rerun[0],
                                               timeout_seconds=rerun_timeout,
                                               **({"ecosystem": ecosystem} if ecosystem else {}))
        if again:
            flaky_tests = tuple(rerun[1])
            header = (f"flaky: {', '.join(flaky_tests)} failed, then passed when rerun "
                      f"with `{rerun[0]}`")
            passed, detail = True, f"{header}\n" + f"{again_detail}\n--- first run ---\n{detail}"[-12000:]
    # ``unittest discover`` exits successfully when it finds no tests. That
    # cannot be accepted as evidence that a candidate is fit to publish.
    if passed and "unittest" in command and _ZERO_UNITTESTS.search(detail):
        return Verification(False, f"verification rejected: unittest discovered zero tests\n{detail}".strip())
    if not passed or not e2e_command:
        return Verification(passed, detail, _timed_out(passed, detail), flaky_tests,
                            exit_code=None if passed else exit_code,
                            output_digest=None if passed else digest,
                            environment_fault="" if passed else env_fault, raised_timeout=raised)
    try:
        destination = evidence.new_run(candidate.workspace)
    except ValueError as exc:
        return Verification(False, f"E2E evidence destination rejected: {exc}")
    e2e_passed, e2e_detail = isolation.verify(candidate.workspace, e2e_command,
                                              timeout_seconds=e2e_timeout_seconds,
                                              evidence_dir=destination,
                                              **({"ecosystem": ecosystem} if ecosystem else {}))
    return Verification(e2e_passed, f"E2E {'passed' if e2e_passed else 'failed'}:\n{e2e_detail}".strip(),
                        _timed_out(e2e_passed, e2e_detail), flaky_tests)


def _destination(trusted: Path, relative: Path) -> Path:
    """Return *relative* in the trusted clone, refusing a symlinked ancestor.

    Every write and removal goes through this, so no parent directory link can
    redirect the controller outside its clone.
    """
    current = trusted
    for part in relative.parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise RuntimeError(f"candidate path crosses a symlink: {relative}")
    return trusted / relative


def _link_escapes(relative: Path, target: str) -> bool:
    """Whether a link target is absolute or leaves the checkout lexically."""
    if os.path.isabs(target):
        return True
    resolved = os.path.normpath(os.path.join(os.path.dirname(relative), target))
    return resolved == ".." or resolved.startswith("../")


def import_candidate(worker_workdir: str | Path, workdir: str | Path, clean_url: str, branch: str,
                     *, token: str, starting_sha: str, allow_unchanged: bool = False) -> Candidate | None:
    """Copy a stopped worker's files into a fresh controller-owned checkout.

    The worker checkout is read only as plain files; its Git configuration,
    hooks, and object database are never used.  Changes and deletions are
    derived by Git in the trusted clone at *starting_sha*, so commits the
    worker made are imported as their resulting tree.  Worker symlinks are
    recreated as links and never followed, and every destination is removed
    before it is written, so neither the worker nor a tracked symlink can make
    the controller read or write outside its checkout.  A link pointing
    outside the checkout is dropped when Git ignores it (a local virtualenv)
    and otherwise refused, so it can never be published.  Special files are
    refused.  A core dump a crashing worker process left is dropped
    (fleet.core_dumps), so a candidate holding nothing else is no candidate.
    """
    source = Path(worker_workdir)
    if not source.is_dir():
        return None
    directories, files, links = set(), set(), {}
    for relative in _candidate_paths(source):
        path = source / relative
        if path.is_symlink():
            links[relative] = os.readlink(path)
        elif path.is_dir():
            directories.add(relative)
        elif path.is_file():
            files.add(relative)
        else:
            raise RuntimeError(f"candidate contains special file: {relative}")
    trusted, head = prepare(workdir, clean_url, branch, token=token, source=starting_sha)
    # Remove tracked files the worker deleted or replaced with a directory.
    # Runtime paths are never read from the worker, so any tracked copy stays
    # as the clean clone has it rather than being treated as deleted.
    tracked = _git(trusted, "ls-files", "-z").stdout.split("\0")
    for name in filter(None, tracked):
        relative = Path(name)
        if (relative.parts[0] in (".fleet-repos", evidence.ROOT) or relative in files or relative in links
                or _worker_runtime_path(relative)):
            continue
        target = _destination(trusted, relative)
        if target.is_symlink() or target.is_file():
            target.unlink()
        elif target.is_dir():
            shutil.rmtree(target)
    for relative in sorted(directories):
        target = _destination(trusted, relative)
        if target.is_symlink() or target.is_file():
            target.unlink()
        target.mkdir(exist_ok=True)
    # Regular files first: the worker's .gitignore decides which escaping
    # links are ignored local state.
    for relative in [*files, *links]:
        # A tracked symlink here would redirect the write outside the clone.
        target = _destination(trusted, relative)
        if target.is_symlink() or target.is_file():
            target.unlink()
        elif target.is_dir():
            shutil.rmtree(target)
        if relative in links:
            if _link_escapes(relative, links[relative]):
                ignored = _git(trusted, "check-ignore", "-q", "--no-index", str(relative),
                               check=False).returncode == 0
                if not ignored:
                    raise RuntimeError(f"candidate symlink points outside the checkout: {relative}")
                continue
            target.symlink_to(links[relative])
        else:
            shutil.copy2(source / relative, target, follow_symlinks=False)
    candidate = inspect_trusted(trusted)
    if candidate and core_dumps.drop(trusted):
        candidate = inspect_trusted(trusted)
    if candidate is None and allow_unchanged:
        return Candidate(trusted, head, False, "no candidate changes")
    return candidate


def prepare(workdir: str | Path, clean_url: str, branch: str, *, token: str,
            source: str | None = None, fetch_ref: str | None = None) -> tuple[Path, str]:
    """Controller-only clone; the worker sees a usable repo with no credential.

    *fetch_ref* names a ref outside the default refspec (a WIP ref) to fetch
    from origin first, so a *source* SHA that only it reaches can be checked out.
    """
    workspace = Path(workdir)
    if workspace.exists():
        try:
            make_writable(workspace)
            shutil.rmtree(workspace)
        except PermissionError:
            # Workers run as UID 10001 and may leave mode-0600 runtime state.
            # Reclaim only this controller-prepared checkout, then retry.
            prefix = [] if os.geteuid() == 0 else ["sudo"]
            subprocess.run([*prefix, "chown", "-h", "-R", "-P",
                            f"{os.getuid()}:{os.getgid()}", str(workspace)],
                           check=True, capture_output=True, text=True)
            make_writable(workspace)
            shutil.rmtree(workspace)
    # Clone the clean URL while the controller supplies a one-process header.
    # Git stores only `clean_url` in .git/config.
    parent = workspace.parent
    parent.mkdir(parents=True, exist_ok=True)
    # Local clones hardlink Git objects by default. Worker write access would
    # then also grant write access to the controller's verified repository.
    subprocess.run(["git", "-c", "maintenance.auto=false", "clone", "--no-local", clean_url, str(workspace)], check=True,
                   capture_output=True, text=True,
                   env=_credential_env(token, clean_url))
    source_ref = source or f"origin/{branch}"
    # Named branches live on the freshly cloned origin; CI passes an immutable
    # SHA and must retain that exact source instead.
    if (source and not source.startswith(("origin/", "refs/remotes/origin/"))
            and not all(char in "0123456789abcdef" for char in source.lower())):
        source_ref = f"origin/{source}"
    if fetch_ref is not None:
        _git(workspace, "fetch", "origin", fetch_ref, token=token, remote_url=clean_url)
    _git(workspace, "checkout", "-B", branch, source_ref)
    _init_same_host_submodules(workspace, clean_url, token=token)
    with (workspace / ".git" / "info" / "exclude").open("a") as exclude:
        exclude.write(f"\n/{TOOL_CACHE}/\n")
    # This is a fresh controller-owned checkout.  Do not repeat this after a
    # worker has created files it owns; the controller may not chmod those.
    isolation.make_worker_writable(workspace)
    return workspace, _git(workspace, "rev-parse", "HEAD").stdout.strip()


def make_read_only(workspace: str | Path) -> None:
    """Remove write permission from a controller-prepared reference checkout."""
    root = Path(workspace)
    for directory, directories, files in os.walk(root):
        for name in [*directories, *files]:
            path = Path(directory) / name
            if not path.is_symlink():
                path.chmod(path.stat().st_mode & ~0o222)
    root.chmod(root.stat().st_mode & ~0o222)


def make_writable(workspace: str | Path) -> None:
    """Restore owner write bits before replacing a prior reference checkout.

    Git's detached auto-maintenance may still be adding and removing lock
    files under .git after a commit, so an entry that vanishes is skipped.
    """
    root = Path(workspace)
    for directory, directories, files in os.walk(root):
        for name in [*directories, *files]:
            path = Path(directory) / name
            try:
                if not path.is_symlink():
                    path.chmod(path.stat().st_mode | 0o200)
            except FileNotFoundError:
                continue
    root.chmod(root.stat().st_mode | 0o200)


def wip_ref(thread_id: str, attempt_id: int) -> str:
    """The hidden ref that holds a paused attempt's work; no branch, so no CI."""
    return f"refs/vapula/wip/{thread_id}/{attempt_id}"


def wip_bead_ref(bead_id: str, run_id: str) -> str:
    """The hidden ref that holds a scanner bead run's paused work: one per bead and worker run."""
    def part(value):
        return re.sub(r"[^A-Za-z0-9._-]+", "-", str(value)).strip("-.") or "run"
    return f"refs/vapula/wip/bead-{part(bead_id)}/{part(run_id)}"


def remote_ref_sha(clean_url: str, ref: str, *, token: str) -> str | None:
    """The commit *ref* names on the remote, or None when it is not there; an
    unreachable remote raises rather than reading as missing."""
    listed = subprocess.run(["git", "-c", "maintenance.auto=false", "ls-remote", "--exit-code", clean_url, ref],
                            text=True, capture_output=True, env=_credential_env(token, clean_url))
    if listed.returncode == 2:  # --exit-code: the remote answered and has no such ref
        return None
    if listed.returncode:
        raise subprocess.CalledProcessError(listed.returncode, listed.args, listed.stdout, listed.stderr)
    return listed.stdout.split()[0]


def remote_ref_exists(clean_url: str, ref: str, *, token: str) -> bool:
    """Whether *ref* is on the remote; an unreachable remote raises rather than reading as missing."""
    listed = subprocess.run(["git", "-c", "maintenance.auto=false", "ls-remote", "--exit-code", clean_url, ref],
                            text=True, capture_output=True, env=_credential_env(token, clean_url))
    if listed.returncode == 2:  # --exit-code: the remote answered and has no such ref
        return False
    if listed.returncode:
        raise subprocess.CalledProcessError(listed.returncode, listed.args, listed.stdout, listed.stderr)
    return True


def prepare_resume(workdir: str | Path, clean_url: str, branch: str, *, token: str, base: str,
                   wip_ref: str, wip_sha: str) -> tuple[Path, str]:
    """A fresh worker checkout at *base* with a saved WIP commit's tree laid over it uncommitted.

    HEAD (and the returned starting SHA) stays *base*, so the candidate later
    imported against it is the whole change and never carries the WIP commit.
    The WIP ref is fetched first: its commit, and the base it was made on, may be
    reachable from nothing else on origin.
    """
    workspace, head = prepare(workdir, clean_url, branch, token=token, source=base, fetch_ref=wip_ref)
    _git(workspace, "read-tree", "-u", "--reset", wip_sha)
    _git(workspace, "reset", "-q")
    isolation.make_worker_writable(workspace)
    return workspace, head


def save_wip(workspace: Path, ref: str, message: str, *, token: str, remote_url: str) -> str:
    """Commit everything in a controller-owned *workspace* and force-push it to *ref*.

    The commit is allowed to be empty so a paused attempt with no changes still
    records a ref at its starting point.  Returns the pushed SHA.
    """
    _stage_evidence(workspace)
    _git(workspace, "add", "-A")
    _refuse_credentials(workspace)
    _git(workspace, *_identity(workspace), "commit", "--allow-empty", "-m", message)
    sha = _git(workspace, "rev-parse", "HEAD").stdout.strip()
    try:
        _git(workspace, "push", "--force", remote_url, f"{sha}:{ref}", token=token, remote_url=remote_url)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"could not save work to {ref}: {exc.stderr.strip()}") from exc
    return sha


def list_bead_wip_refs(remote_url: str, bead_id: str, *, token: str) -> list[str]:
    """Every scanner WIP ref the remote holds for *bead_id*, sorted.

    Only the latest ref is recorded on a paused bead, so earlier pauses are
    found by asking the remote. Raises RuntimeError when it cannot be asked.
    """
    prefix = wip_bead_ref(bead_id, "run").rsplit("/", 1)[0] + "/"
    with tempfile.TemporaryDirectory(prefix="vapula-wip-") as scratch:
        listed = _git(Path(scratch), "ls-remote", remote_url, f"{prefix}*",
                      check=False, token=token, remote_url=remote_url)
    if listed.returncode:
        raise RuntimeError(f"could not list WIP refs on the remote: {listed.stderr.strip()}")
    refs = (line.split("\t", 1)[1].strip() for line in listed.stdout.splitlines() if "\t" in line)
    return sorted(ref for ref in refs if ref.startswith(prefix))


def delete_wip_refs(remote_url: str, refs, *, token: str) -> None:
    """Delete WIP *refs* on *remote_url* in one push; refs already gone count as deleted.

    Raises RuntimeError when the remote refuses and any of the refs is still there.
    """
    refs = list(dict.fromkeys(refs))
    if not refs:
        return
    stray = [ref for ref in refs if not ref.startswith("refs/vapula/wip/")]
    if stray:
        raise ValueError(f"not a WIP ref: {stray[0]}")
    with tempfile.TemporaryDirectory(prefix="vapula-wip-") as scratch:
        workspace = Path(scratch)
        _git(workspace, "init", "-q")  # git push needs a repository, not its objects
        result = _git(workspace, "push", remote_url, *(f":{ref}" for ref in refs),
                      check=False, token=token, remote_url=remote_url)
        if result.returncode == 0:
            return
        # Some git versions refuse a delete of a ref the remote does not have; the
        # others were still deleted. Ask the remote what is left before reporting.
        listed = _git(workspace, "ls-remote", remote_url, *refs,
                      check=False, token=token, remote_url=remote_url)
        if listed.returncode == 0 and not listed.stdout.strip():
            return
    raise RuntimeError(f"could not delete WIP refs on the remote: {result.stderr.strip()}")


RELEASED_BRANCH_PREFIX = "refs/heads/vapula/released/"


def copy_remote_ref(remote_url: str, source_ref: str, sha: str, ref: str, *, token: str) -> None:
    """Point *ref* on the remote at *sha*, fetched from *source_ref* there: a saved WIP
    commit put on a released-work branch without a worker checkout. Only released-work
    branches are written, and never forced: another commit already there is refused. Raises RuntimeError when the fetch or the push fails."""
    if not ref.startswith(RELEASED_BRANCH_PREFIX):
        raise ValueError(f"not a released-work branch: {ref}")
    with tempfile.TemporaryDirectory(prefix="vapula-release-") as scratch:
        workspace = Path(scratch)
        _git(workspace, "init", "-q")
        fetched = _git(workspace, "fetch", "-q", remote_url, source_ref, check=False, token=token, remote_url=remote_url)
        if fetched.returncode or _git(workspace, "rev-parse", "FETCH_HEAD", check=False).stdout.strip() != sha:
            raise RuntimeError(f"could not read {source_ref} at {sha[:12]}: {fetched.stderr.strip()}")
        there = _git(workspace, "ls-remote", remote_url, ref, check=False, token=token, remote_url=remote_url)
        if there.returncode:
            raise RuntimeError(f"could not read {ref}: {there.stderr.strip()}")
        if there.stdout.split()[:1] == [sha]:
            return  # pushed already
        # Expected absent: whatever is there, even a descendant, is never moved.
        pushed = _git(workspace, "push", f"--force-with-lease={ref}:", remote_url, f"{sha}:{ref}",
                      check=False, token=token, remote_url=remote_url)
        if pushed.returncode:
            raise RuntimeError(f"could not push {ref}: {pushed.stderr.strip()}")


# Who controller commits are by when the fleet account has no Git identity of
# its own (a fresh account has none, and Git then refuses to commit).
# spec_uploads.py commits as the same identity.
COMMIT_IDENTITY = {"user.name": "Vapula", "user.email": "vapula@localhost"}


def _identity(workspace: Path) -> list[str]:
    """`-c` options for the parts of COMMIT_IDENTITY the account's Git configuration lacks."""
    options = []
    for key, value in COMMIT_IDENTITY.items():
        if _git(workspace, "config", "--get", key, check=False).returncode:
            options += ["-c", f"{key}={value}"]
    return options


def _stage_evidence(workspace: Path) -> None:
    if (workspace / evidence.ROOT).is_dir():
        # The controller produced this tree after verification. Keep it even
        # when the repository ignores generated evidence by default.
        _git(workspace, "add", "-f", "--", evidence.ROOT)


def commit(candidate: Candidate, message: str) -> str:
    """Create a commit if required and return its SHA, without publishing it."""
    _stage_evidence(candidate.workspace)
    status = _git(candidate.workspace, "status", "--porcelain=v1").stdout.strip()
    if status:
        _git(candidate.workspace, "add", "-A")
        _refuse_credentials(candidate.workspace)
        _git(candidate.workspace, *_identity(candidate.workspace), "commit", "-m", message)
    return _git(candidate.workspace, "rev-parse", "HEAD").stdout.strip()


def push(workspace: Path, branch: str, *, token: str, remote_url: str | None = None,
         sha: str | None = None, replace: str | None = None) -> None:
    """Push a previously persisted candidate SHA with ephemeral credentials.

    *remote_url* pushes there instead of origin: a checkout cloned from a local
    controller checkout has that directory, not Gitea, as its origin. *sha*
    pushes exactly that commit rather than whatever HEAD is, so the branch tip
    after a successful push is the commit the caller verified. *replace* is the
    head an abandoned remote branch is known to have: the push overwrites the
    branch only while it is still at that commit (vap-011p).
    """
    source = f"{sha}:refs/heads/{branch}" if sha else f"HEAD:{branch}"
    lease = [f"--force-with-lease=refs/heads/{branch}:{replace}"] if replace else []
    _git(workspace, "push", *lease, remote_url or "origin", source, token=token, remote_url=remote_url)


def has_ancestor(workspace: Path, ancestor: str, commit: str) -> bool:
    """Whether *ancestor* is in *commit*'s history, as far as *workspace* knows.
    A commit the checkout does not have is not one its candidate was built on."""
    return _git(workspace, "merge-base", "--is-ancestor", ancestor, commit, check=False).returncode == 0


def prepare_conflict(workdir: str | Path, clean_url: str, branch: str,
                     head_sha: str, base_sha: str, *, token: str) -> Path:
    """Create a credential-free worktree with the exact conflicting merge.

    The worker may resolve files but never owns the eventual Git commit.
    """
    workspace, actual_head = prepare(workdir, clean_url, branch, token=token, source=head_sha)
    if actual_head != head_sha:
        raise RuntimeError("pull request head changed while preparing conflict repair")
    if _git(workspace, "cat-file", "-e", f"{base_sha}^{{commit}}", check=False).returncode:
        raise RuntimeError("integration base commit unavailable in clean clone")
    result = _git(workspace, "merge", "--no-commit", "--no-ff", base_sha, check=False)
    if result.returncode and not _git(workspace, "ls-files", "-u").stdout:
        raise RuntimeError(f"could not prepare conflict: {result.stderr[-500:]}")
    isolation.make_worker_writable(workspace)
    return workspace


def commit_conflict(candidate: Candidate, head_sha: str, base_sha: str,
                    message: str) -> str:
    """Publishable two-parent commit from a verified controller-owned tree."""
    workspace = candidate.workspace
    if _git(workspace, "rev-parse", "HEAD").stdout.strip() != head_sha:
        raise RuntimeError("conflict repair candidate is not based on recorded PR head")
    _stage_evidence(workspace)
    _git(workspace, "add", "-A")
    if _git(workspace, "diff", "--cached", "--check", check=False).returncode:
        raise RuntimeError("conflict repair candidate has whitespace errors")
    tree = _git(workspace, "write-tree").stdout.strip()
    commit_sha = _git(workspace, *_identity(workspace), "commit-tree", tree, "-p", head_sha, "-p", base_sha,
                      "-m", message).stdout.strip()
    _git(workspace, "reset", "--hard", commit_sha)
    parents = _git(workspace, "rev-list", "--parents", "-n", "1", "HEAD").stdout.split()
    if parents != [commit_sha, head_sha, base_sha]:
        raise RuntimeError("conflict repair merge ancestry was not preserved")
    return commit_sha


def changed_files(workspace: str | Path, base_sha: str, head_sha: str, *, limit: int = 60) -> list[str]:
    """The paths a commit range changed, as `git diff --name-status` lines.

    A read-only reviewer cannot run git, so its prompt carries this list.
    Returns an empty list when git cannot answer (a missing commit, no repository).
    Each path is JSON-quoted and capped: the builder chose the names, and the
    reviewer must read them as file names, not as instructions.
    """
    if not workspace or not base_sha or not head_sha:
        return []
    try:
        result = _git(Path(workspace), "diff", "--name-status", "--no-renames", "-z", base_sha, head_sha, check=False)
    except OSError:
        return []
    if result.returncode != 0:
        return []
    # -z: NUL-separated status and path pairs, with no git quoting of odd names.
    fields = result.stdout.split("\0")
    lines = [f"{status} {json.dumps(path[:200])}" for status, path in zip(fields[::2], fields[1::2]) if path]
    if len(lines) > limit:
        lines = lines[:limit] + [f"... and {len(lines) - limit} more"]
    return lines


def is_ancestor(clean_url: str, ancestor: str, descendant_ref: str, *, token: str) -> bool:
    """Prove a historical commit is reachable from a live branch tip.

    The temporary object database is controller-owned and discarded immediately;
    neither the worker workspace nor a persistent remote receives credentials.
    """
    with tempfile.TemporaryDirectory(prefix="fleet-ancestry-") as directory:
        workspace = Path(directory)
        subprocess.run(["git", "-c", "maintenance.auto=false", "init", "-q", str(workspace)], check=True,
                       capture_output=True, text=True)
        # Fetching a historical SHA can fail even when that SHA is simply no
        # longer reachable. Fetch the live branch first: transport failures
        # then remain errors, while an absent ancestor is a proven non-match.
        _git(workspace, "fetch", "--no-tags", clean_url,
             f"{descendant_ref}:refs/fleet/tip", token=token, remote_url=clean_url)
        present = _git(workspace, "cat-file", "-e", f"{ancestor}^{{commit}}",
                       check=False)
        if present.returncode != 0:
            return False
        result = _git(workspace, "merge-base", "--is-ancestor", ancestor,
                      "refs/fleet/tip", check=False)
        if result.returncode not in (0, 1):
            raise subprocess.CalledProcessError(result.returncode, result.args,
                                                result.stdout, result.stderr)
        return result.returncode == 0
