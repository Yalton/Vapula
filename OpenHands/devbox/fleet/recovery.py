"""Deterministic recovery and publication of an agent candidate workspace.

Agents are allowed to make a candidate; this module is the controller-owned
boundary that decides whether it is proven well enough to publish.  All git
operations are deliberately non-force and are safe to replay after a scanner
crash: a successfully-created commit is discovered before another is made.
"""

from __future__ import annotations

from dataclasses import dataclass
import shlex
import shutil
import subprocess
import base64
import os
import tempfile
from urllib.parse import urlsplit
from pathlib import Path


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


def _credential_env(token: str, remote_url: str) -> dict[str, str]:
    parsed = urlsplit(remote_url)
    if parsed.scheme != "https" or not parsed.netloc:
        return dict(os.environ)
    credential = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {**os.environ, "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"http.{parsed.scheme}://{parsed.netloc}/.extraheader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Basic {credential}"}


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
        ["git", "-C", str(workspace), *args], text=True, capture_output=True,
        check=check, env=env,
    )


def inspect(workdir: str | Path, starting_sha: str | None = None) -> Candidate | None:
    """Return a recoverable candidate, never treating a missing workspace as one."""
    workspace = Path(workdir)
    if not workspace.is_dir():
        return None
    head = _git(workspace, "rev-parse", "HEAD").stdout.strip()
    status = _git(workspace, "status", "--porcelain=v1").stdout
    ahead = _git(workspace, "rev-list", "--count", "@{upstream}..HEAD", check=False)
    changed = (bool(status.strip()) or (starting_sha is not None and head != starting_sha) or
               (ahead.returncode == 0 and int(ahead.stdout or "0") > 0))
    if not changed:
        return None
    checked = _git(workspace, "diff", "--check", check=False)
    if checked.returncode:
        return Candidate(workspace, head, True, f"git diff --check failed: {checked.stdout}{checked.stderr}".strip())
    return Candidate(workspace, head, True, "candidate changes found")


def verify(candidate: Candidate, command: str) -> Verification:
    """Run the controller's trusted verifier against the candidate workspace."""
    # Candidate tests must not inherit controller credentials.  Besides being a
    # boundary leak, a failing test can print its environment into the durable
    # recovery result.
    env = {key: value for key, value in os.environ.items()
           if key not in {"GITEA_TOKEN", "CANVAS_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"}}
    result = subprocess.run(
        shlex.split(command), cwd=candidate.workspace, text=True, capture_output=True, env=env,
    )
    detail = (result.stdout + result.stderr)[-12000:]
    return Verification(result.returncode == 0, detail)


def prepare(workdir: str | Path, clean_url: str, branch: str, *, token: str,
            source: str | None = None) -> tuple[Path, str]:
    """Controller-only clone; the worker sees a usable repo with no credential."""
    workspace = Path(workdir)
    if workspace.exists():
        make_writable(workspace)
        shutil.rmtree(workspace)
    # Clone the clean URL while the controller supplies a one-process header.
    # Git stores only `clean_url` in .git/config.
    parent = workspace.parent
    parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "clone", clean_url, str(workspace)], check=True,
                   capture_output=True, text=True,
                   env=_credential_env(token, clean_url))
    source_ref = source or f"origin/{branch}"
    # Named branches live on the freshly cloned origin; CI passes an immutable
    # SHA and must retain that exact source instead.
    if source and not source.startswith("origin/") and not all(char in "0123456789abcdef" for char in source.lower()):
        source_ref = f"origin/{source}"
    _git(workspace, "checkout", "-B", branch, source_ref)
    return workspace, _git(workspace, "rev-parse", "HEAD").stdout.strip()


def make_read_only(workspace: str | Path) -> None:
    """Remove write permission from a controller-prepared reference checkout."""
    root = Path(workspace)
    for directory, directories, files in os.walk(root):
        for name in [*directories, *files]:
            path = Path(directory) / name
            path.chmod(path.stat().st_mode & ~0o222)
    root.chmod(root.stat().st_mode & ~0o222)


def make_writable(workspace: str | Path) -> None:
    """Restore owner write bits before replacing a prior reference checkout."""
    root = Path(workspace)
    for directory, directories, files in os.walk(root):
        for name in [*directories, *files]:
            path = Path(directory) / name
            path.chmod(path.stat().st_mode | 0o200)
    root.chmod(root.stat().st_mode | 0o200)


def publish(candidate: Candidate, branch: str, message: str, *, token: str) -> str:
    """Commit uncommitted work and non-force push *branch*; return pushed SHA."""
    status = _git(candidate.workspace, "status", "--porcelain=v1").stdout.strip()
    if status:
        _git(candidate.workspace, "add", "-A")
        _git(candidate.workspace, "commit", "-m", message)
    _git(candidate.workspace, "push", "origin", f"HEAD:{branch}", token=token)
    return _git(candidate.workspace, "rev-parse", "HEAD").stdout.strip()


def commit(candidate: Candidate, message: str) -> str:
    """Create a commit if required and return its SHA, without publishing it."""
    status = _git(candidate.workspace, "status", "--porcelain=v1").stdout.strip()
    if status:
        _git(candidate.workspace, "add", "-A")
        _git(candidate.workspace, "commit", "-m", message)
    return _git(candidate.workspace, "rev-parse", "HEAD").stdout.strip()


def push(workspace: Path, branch: str, *, token: str) -> None:
    """Push a previously persisted candidate SHA with ephemeral credentials."""
    _git(workspace, "push", "origin", f"HEAD:{branch}", token=token)


def is_ancestor(clean_url: str, ancestor: str, descendant_ref: str, *, token: str) -> bool:
    """Prove a historical commit is reachable from a live branch tip.

    The temporary object database is controller-owned and discarded immediately;
    neither the worker workspace nor a persistent remote receives credentials.
    """
    with tempfile.TemporaryDirectory(prefix="fleet-ancestry-") as directory:
        workspace = Path(directory)
        subprocess.run(["git", "init", "-q", str(workspace)], check=True,
                       capture_output=True, text=True)
        try:
            _git(workspace, "fetch", "--no-tags", clean_url,
                 f"{descendant_ref}:refs/fleet/tip",
                 f"{ancestor}:refs/fleet/ancestor", token=token, remote_url=clean_url)
        except subprocess.CalledProcessError:
            return False
        return _git(workspace, "merge-base", "--is-ancestor", "refs/fleet/ancestor",
                    "refs/fleet/tip", check=False).returncode == 0
