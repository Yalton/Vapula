"""Each repository's test environment for the offline verifier (vap-4vqk.8).

The verifier runs a candidate's verify_command with no network, so a suite
that needs third-party packages or tools failed every bead, and the model then
spent its repairs on a failure no code change could fix. Nothing is asked of
the repository: the fleet works the environment out itself and keeps it.

Before the offline run, prepare() installs what the candidate's own dependency
files declare, with network, in the same hardened container and no
credentials:

- Python: every requirement in pyproject.toml (dependencies, all
  optional-dependencies, dependency-groups) and requirements*.txt, installed
  with pip --target into the environment's py/ directory. The verifier puts it
  first on PYTHONPATH and PATH, so the image's own packages stay visible.
- Node: npm ci (or npm install without a lockfile) for a root package.json.
- Go: go mod vendor (go_vendor), as before, when the command runs go test.
- .NET: dotnet restore when the command runs dotnet, if the image has it.

Each repository keeps one environment under ENV_ROOT/<owner>--<repo>:
user/ (HOME: pip, npm and NuGet caches), tmp/ (mounted as /tmp), py/, and
record.json, the fleet-side record of what it needed. The Python install is
redone only when the declared requirements change.

When the offline run still fails for an environment reason (a missing module
or command, or a network error), heal() fixes the environment and the caller
verifies once more. A missing Python module the declarations omitted is
installed and remembered in the record. Anything else gets one warm-up: the
command runs once with network against the same user/ and tmp/, so a test
script that bootstraps its own tools (downloading Node packages into /tmp,
say) leaves them where the offline run finds them. The verifier itself never
gets network.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

ENV_ROOT = Path(os.environ.get("FLEET_VERIFY_ENV_ROOT") or Path.home() / "agent-fleet" / "verify-env")
# What preparing an environment may take, on top of the verify's own timeout
# (the scanner's deadline arithmetic adds it for a first or deferred preparation).
PREPARE_SECONDS = 900
MOUNT = "/fleet-env"
LOCK_WAIT_SECONDS = PREPARE_SECONDS
OUTPUT_TAIL = 2000
# Import names whose distribution is named differently on PyPI.
DISTRIBUTIONS = {"yaml": "pyyaml", "PIL": "pillow", "cv2": "opencv-python", "sklearn": "scikit-learn",
                 "bs4": "beautifulsoup4", "dateutil": "python-dateutil", "dotenv": "python-dotenv",
                 "jwt": "pyjwt", "magic": "python-magic", "serial": "pyserial", "usb": "pyusb",
                 "Crypto": "pycryptodome", "OpenSSL": "pyopenssl", "google.protobuf": "protobuf",
                 "multipart": "python-multipart", "docx": "python-docx", "pptx": "python-pptx"}
_MISSING_MODULE = re.compile(r"No module named ['\"]?([A-Za-z0-9_.]+)")
NETWORK_FAULT = re.compile(r"EAI_AGAIN|ENOTFOUND|ECONNREFUSED|getaddrinfo|Temporary failure in name resolution"
                           r"|Could not resolve host|Network is unreachable|Name or service not known"
                           r"|Failed to establish a new connection|Unable to load the service index")
_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


# Starts a verify failure that preparing the environment caused (recovery.detect_environment_fault).
PREPARE_FAILED = "verify environment could not be prepared:"


class PrepareError(RuntimeError):
    """The environment could not be prepared: an infrastructure failure, not the candidate's."""


@dataclass
class Environment:
    """A repository's prepared environment, as the verifier mounts it."""
    root: Path
    python: bool = False
    steps: list[str] = field(default_factory=list)
    # The command has run with network once: what it fetched into user/ and tmp/ is kept.
    warm: bool = False
    # What could not be prepared; the verify runs anyway and reports it only if it fails.
    failure: str = ""

    def docker_args(self, mount_path, *, setup: bool = False) -> list[str]:
        """Mounts for a setup container (*setup*: all writable, HOME and /tmp kept) or the verifier.

        The verifier gets the environment read-only, so a candidate cannot
        change what later candidates are verified with. Only a warm
        environment also gets its user/ and tmp/ writable, as HOME and /tmp.
        """
        args = ["--mount", f"type=bind,src={mount_path(self.root)},dst={MOUNT}{'' if setup else ',readonly'}",
                "--env", f"NUGET_PACKAGES={MOUNT}/user/.nuget/packages", "--env", "DOTNET_CLI_TELEMETRY_OPTOUT=1",
                "--env", "PIP_DISABLE_PIP_VERSION_CHECK=1"]
        if setup or self.warm:
            args += ["--mount", f"type=bind,src={mount_path(self.root / 'tmp')},dst=/tmp",
                     "--env", f"HOME={MOUNT}/user", "--env", f"DOTNET_CLI_HOME={MOUNT}/user",
                     "--env", f"npm_config_cache={MOUNT}/user/.npm"]
        if self.warm and not setup:
            args[:0] = ["--mount", f"type=bind,src={mount_path(self.root / 'user')},dst={MOUNT}/user"]
        return args

    def prefix(self) -> str:
        """Shell put before the command: the installed Python packages come first."""
        if not self.python:
            return ""
        return (f"export PATH={MOUNT}/py/bin:$PATH PYTHONPATH={MOUNT}/py${{PYTHONPATH:+:$PYTHONPATH}}; ")


def prepare_allowance(repo: str | None) -> int:
    """Seconds a verify of *repo* ('owner/name') may spend preparing: PREPARE_SECONDS until
    its environment has been prepared once or while a fix waits (defer_heal), else nothing:
    a prepared environment only checks its stamp and reuses its caches."""
    if not repo or "/" not in repo:
        return 0
    data = record(ENV_ROOT / repo.replace("/", "--", 1))
    return PREPARE_SECONDS if not data or data.get("pending_fault") else 0


# A repository's learned verify limit (vap-vel1): doubled after each timeout, never past this.
MAX_VERIFY_SECONDS = 3600


def learned_timeout(*, repo: str | None = None, source: Path | None = None) -> int:
    """The verify limit this repository has needed so far, or 0 when none was learned.

    Named by 'owner/name' (*repo*) or by a checkout of it (*source*).
    """
    key = repo.replace("/", "--", 1) if repo and "/" in repo else (repo_key(source) if source else None)
    if not key:
        return 0
    try:
        return min(int(record(ENV_ROOT / key).get("verify_timeout_seconds") or 0), MAX_VERIFY_SECONDS)
    except (TypeError, ValueError):
        return 0


def note_timeout(source: Path, seconds: float) -> int:
    """Record that a verify of the checkout's repository ran out of *seconds*.

    The repository's limit becomes twice that, at most MAX_VERIFY_SECONDS, and
    is returned; 0 when the checkout has no origin or the limit cannot grow.
    """
    key = repo_key(source)
    if key is None or seconds >= MAX_VERIFY_SECONDS:
        return 0
    root = _root(key)
    lock = _lock(root)
    try:
        data = record(root)
        limit = min(max(int(seconds) * 2, int(data.get("verify_timeout_seconds") or 0)), MAX_VERIFY_SECONDS)
        data["verify_timeout_seconds"] = limit
        data["timeouts"] = int(data.get("timeouts") or 0) + 1
        _save(root, data)
        return limit
    finally:
        lock.close()


def known(source: Path) -> bool:
    """Whether the checkout's repository has an environment (and so must not verify on the pool)."""
    key = repo_key(source)
    return bool(key and (ENV_ROOT / key / "record.json").is_file())


def repo_key(workspace: Path) -> str | None:
    """'<owner>--<repo>' from the checkout's origin, or None when it has none.

    Read from the checkout's own git config file: the controller prepared it,
    and a linked worktree's .git file points at the shared one.
    """
    git = Path(workspace) / ".git"
    try:
        if git.is_file():
            pointer = git.read_text().partition("gitdir:")[2].strip()
            git = Path(pointer) if Path(pointer).is_absolute() else Path(workspace) / pointer
            common = git / "commondir"
            if common.is_file():
                git = git / common.read_text().strip()
        config = (git / "config").read_text(errors="replace")
    except OSError:
        return None
    match = re.search(r'\[remote "origin"\][^\[]*?\burl\s*=\s*(\S+)', config)
    url = match.group(1) if match else ""
    parts = [part for part in re.split(r"[/:]", url.removesuffix(".git")) if part]
    if len(parts) < 2:
        return None
    key = f"{parts[-2]}--{parts[-1]}"
    return key if re.fullmatch(r"[A-Za-z0-9._-]+--[A-Za-z0-9._-]+", key) else None


def python_requirements(snapshot: Path) -> tuple[list[str], list[str]]:
    """(requirement strings from pyproject.toml, requirements files relative to the snapshot)."""
    requirements: list[str] = []
    pyproject = snapshot / "pyproject.toml"
    if pyproject.is_file() and not pyproject.is_symlink():
        try:
            data = tomllib.loads(pyproject.read_text(errors="replace"))
        except (tomllib.TOMLDecodeError, OSError):
            data = {}
        project = data.get("project") if isinstance(data.get("project"), dict) else {}
        own = _canonical(str(project.get("name", "")))
        groups = [project.get("dependencies") or []]
        groups += list((project.get("optional-dependencies") or {}).values())
        groups += list((data.get("dependency-groups") or {}).values())
        for group in groups:
            for item in group if isinstance(group, list) else ():
                match = _NAME.match(item) if isinstance(item, str) else None
                # The project itself (an extra naming it, "pkg[dev]") is the checkout, not a download.
                if match and _canonical(match.group(1)) != own and item not in requirements:
                    requirements.append(item.strip())
    files = sorted({str(path.relative_to(snapshot)) for pattern in ("requirements*.txt", "requirements/*.txt")
                    for path in snapshot.glob(pattern) if path.is_file() and not path.is_symlink()})
    return requirements, files


def _canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _lock(root: Path):
    handle = (root / ".lock").open("a")
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return handle
        except BlockingIOError:
            if time.monotonic() > deadline:
                handle.close()
                raise PrepareError("another verify held this repository's environment too long")
            time.sleep(2)


def _root(key: str) -> Path:
    root = ENV_ROOT / key
    for path in (root, root / "user", root / "tmp"):
        path.mkdir(parents=True, exist_ok=True)
        # Group-writable and setgid: the verifier runs as 10001 in the controller's group.
        os.chmod(path, 0o2770)
    _prune(root / "tmp")
    return root


def _prune(tmp: Path, days: float = 7) -> None:
    """Drop what verifies left in tmp/ that nothing has touched for *days*."""
    cutoff = time.time() - days * 86400
    for entry in tmp.iterdir():
        try:
            if entry.lstat().st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True) if entry.is_dir() and not entry.is_symlink() \
                    else entry.unlink(missing_ok=True)
        except OSError:
            pass


def record(root: Path) -> dict:
    try:
        data = json.loads((root / "record.json").read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(root: Path, data: dict) -> None:
    data["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    temporary = root / "record.json.tmp"
    temporary.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    temporary.replace(root / "record.json")


def _scrub_credentials(snapshot: Path) -> None:
    """Drop user:token@ from the snapshot's remote URLs: setup containers have network."""
    config = snapshot / ".git" / "config"
    if config.is_file() and not config.is_symlink():
        text = config.read_text(errors="replace")
        clean = re.sub(r"(url\s*=\s*[A-Za-z][A-Za-z0-9+.-]*://)[^/@\s]+@", r"\1", text)
        if clean != text:
            config.write_text(clean)


def _run(isolation, root: Path, snapshot: Path, script: str, timeout: float, *, network: str = "bridge",
         env: Environment | None = None) -> tuple[int | None, str]:
    """Run *script* in a hardened container over *snapshot* with the environment mounted."""
    _scrub_credentials(snapshot)
    env = env or Environment(root)
    name = isolation._name("verify-env")
    args = isolation._hardening_args(name, snapshot, network=network, detached=False, create=True) + [
        *env.docker_args(isolation.host_mount_path, setup=True), "--entrypoint", "/bin/sh", isolation.IMAGE,
        "-c", "umask 0007; " + script]
    try:
        subprocess.run([isolation.DOCKER, *args], text=True, capture_output=True, check=True,
                       timeout=isolation.CREATE_TIMEOUT_SECONDS)
        done = subprocess.run([isolation.DOCKER, "start", "--attach", name], text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
        return done.returncode, (done.stdout or "")[-OUTPUT_TAIL:]
    except subprocess.CalledProcessError as exc:
        return None, f"could not create the environment container: {(exc.stderr or '')[-OUTPUT_TAIL:]}"
    except subprocess.TimeoutExpired:
        return None, f"timed out after {timeout}s"
    finally:
        isolation._await_container(name, isolation.CREATE_GRACE_SECONDS)
        isolation.stop_worker(name)


def _image_id(isolation) -> str:
    try:
        return subprocess.run([isolation.DOCKER, "image", "inspect", "--format", "{{.Id}}", isolation.IMAGE],
                              text=True, capture_output=True, check=False, timeout=30).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _python_stamp(isolation, snapshot: Path, requirements: list[str], files: list[str], extra: list[str]) -> str:
    digest = hashlib.sha256(json.dumps([_image_id(isolation), requirements, extra]).encode())
    for name in files:
        digest.update(name.encode() + b"\0" + (snapshot / name).read_bytes())
    return digest.hexdigest()


def _install_python(isolation, root, snapshot, requirements, files, extra, timeout) -> str:
    """pip install into py/ (built aside, then swapped in); '' or the failure."""
    arguments = [*requirements, *extra] + [item for name in files for item in ("-r", f"/workspace/{name}")]
    script = (f"rm -rf {MOUNT}/py.new && python -m pip install --quiet --no-input --target {MOUNT}/py.new "
              + " ".join(shlex.quote(item) for item in arguments)
              + f" && rm -rf {MOUNT}/py && mv {MOUNT}/py.new {MOUNT}/py")
    code, output = _run(isolation, root, snapshot, script, timeout)
    return "" if code == 0 else f"Python dependency install failed: {output}"


def _pip_missing(output: str) -> bool:
    """Whether pip said the package does not exist (rather than failing to reach PyPI)."""
    return bool(re.search(r"No matching distribution found|Could not find a version that satisfies", output)) \
        and not NETWORK_FAULT.search(output)


def prepare(isolation, source: Path, snapshot: Path, command: str, timeout: float) -> Environment | None:
    """Install the candidate's declared dependencies; None when the checkout has no origin.

    A fix an earlier verify had no time for (defer_heal) is made first. A
    step that fails is recorded in the returned environment's failure and the
    rest still run: the verify goes ahead with what there is. Raises
    PrepareError only when another verify holds the environment too long.
    """
    key = repo_key(source)
    if key is None:
        return None
    root = _root(key)
    lock = _lock(root)
    try:
        data = record(root)
        limit = min(timeout, PREPARE_SECONDS)
        failures = []
        if data.get("pending_fault"):
            _heal_locked(isolation, root, data, snapshot, command, str(data.pop("pending_fault")), limit)
        env = Environment(root, warm=bool(data.get("warmups")))
        requirements, files = python_requirements(snapshot)
        extra = [item for item in data.get("python_extra", []) if isinstance(item, str)]
        if requirements or files or extra:
            stamp = _python_stamp(isolation, snapshot, requirements, files, extra)
            if data.get("python_stamp") != stamp or not (root / "py").is_dir():
                failure = _install_python(isolation, root, snapshot, requirements, files, extra, limit)
                if failure:
                    failures.append(failure)
                else:
                    data.update(python_stamp=stamp, python=requirements + extra, python_files=files)
            env.python = not failures or (root / "py").is_dir()
            env.steps.append("python")
        for step, script in _tool_steps(snapshot, command, bool(requirements or files)):
            code, output = _run(isolation, root, snapshot, script, limit, env=env)
            if code != 0:
                failures.append(f"{step} failed: {output}")
            env.steps.append(step)
        data["steps"] = env.steps
        _save(root, data)
        env.failure = "; ".join(failures)[-OUTPUT_TAIL:]
        return env
    finally:
        lock.close()


def needed(snapshot: Path, command: str) -> bool:
    """Whether the candidate declares anything prepare() would install."""
    python = any(python_requirements(snapshot))
    return bool(python or _tool_steps(snapshot, command, python))


_NODE_COMMAND = re.compile(r"\b(npm|npx|node|yarn|pnpm|jest|vitest|mocha|playwright)\b")


def _tool_steps(snapshot: Path, command: str, python: bool) -> list[tuple[str, str]]:
    """Node and .NET steps. A Python project's package.json is installed only for a command
    that names Node tooling: its suite is otherwise pytest and needs none of it."""
    steps = []
    package = snapshot / "package.json"
    if package.is_file() and not package.is_symlink() and not (snapshot / "node_modules").exists() \
            and (not python or _NODE_COMMAND.search(command)):
        lockfile = (snapshot / "package-lock.json").is_file() or (snapshot / "npm-shrinkwrap.json").is_file()
        steps.append(("npm install", "npm ci --no-audit --no-fund" if lockfile
                      else "npm install --no-audit --no-fund --no-save"))
    if "dotnet" in command and (any(snapshot.glob("*.sln")) or any(snapshot.glob("*.csproj"))):
        # Without the SDK in the image this is a no-op; the verify then reports the missing command.
        steps.append(("dotnet restore", "command -v dotnet >/dev/null || exit 0; dotnet restore"))
    return steps


def go_vendor(isolation, snapshot: Path, timeout: float) -> str:
    """go mod vendor with network for a module with no vendor/; '' or the failure.

    The offline verifier then builds from vendor/. The submitted go.mod and
    go.sum must come out unchanged.
    """
    manifests = {item: (snapshot / item).read_bytes() if (snapshot / item).exists() else None
                 for item in ("go.mod", "go.sum")}
    name = isolation._name("go-vendor")
    args = isolation._hardening_args(name, snapshot, network="bridge", detached=False, create=True) + [
        "--env", "HOME=/tmp", "--env", "GOTOOLCHAIN=local",
        "--env", "GOPROXY=https://proxy.golang.org", "--env", "GOSUMDB=sum.golang.org",
        "--env", "GOPRIVATE=", "--env", "GONOSUMDB=",
        "--env", "GOCACHE=/tmp/go-cache", "--env", "GOMODCACHE=/tmp/go-modules",
        "--entrypoint", "/bin/sh", isolation.IMAGE, "-c", "umask 0007; go mod vendor",
    ]
    created = False
    try:
        try:
            subprocess.run([isolation.DOCKER, *args], text=True, capture_output=True,
                           check=True, timeout=isolation.CREATE_TIMEOUT_SECONDS)
            created = True
        except subprocess.TimeoutExpired:
            isolation._await_container(name, isolation.CREATE_GRACE_SECONDS)
            return "Go module vendoring container could not be created in time"
        except subprocess.CalledProcessError as exc:
            return "Go module vendoring container failed: " + (exc.stderr or "")[-2000:]
        vendor = subprocess.run([isolation.DOCKER, "start", "--attach", name], text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        return "Go module vendoring timed out"
    finally:
        if not created:
            isolation._await_container(name, isolation.CREATE_GRACE_SECONDS)
        isolation.stop_worker(name)
    if vendor.returncode:
        return "Go module vendoring failed: " + (vendor.stdout + vendor.stderr)[-2000:]
    if any(((snapshot / item).read_bytes() if (snapshot / item).exists() else None)
           != before for item, before in manifests.items()):
        return "Go vendoring changed the submitted module manifests"
    return ""


def missing_module(detail: str) -> str | None:
    match = _MISSING_MODULE.search(detail or "")
    return match.group(1) if match else None


def _own_module(snapshot: Path, top: str) -> bool:
    """Whether the checkout itself has a module or package named *top*, at any depth."""
    for folder, folders, names in os.walk(snapshot):
        folders[:] = [name for name in folders if name not in _SKIP_DIRS and not name.startswith(".")]
        if f"{top}.py" in names or (top in folders and (Path(folder) / top / "__init__.py").exists()) \
                or (top in folders and folder in (str(snapshot), str(snapshot / "src"))):
            return True
    return False


_SKIP_DIRS = {"node_modules", "venv", "__pycache__", "site-packages", "build", "dist"}


def _heal_locked(isolation, root: Path, data: dict, snapshot: Path, command: str, detail: str,
                 timeout: float) -> str | None:
    """heal() with the environment locked and its record read into *data* (saved here)."""
    module = missing_module(detail)
    if module:
        top = module.split(".")[0]
        if _own_module(snapshot, top):
            return ""
        distribution = DISTRIBUTIONS.get(module) or DISTRIBUTIONS.get(top) or top.replace("_", "-")
        extra = [item for item in data.get("python_extra", []) if isinstance(item, str)]
        if distribution in extra:
            return None
        code, output = _run(isolation, root, snapshot, f"python -m pip install --quiet --no-input "
                            f"--target {MOUNT}/py " + shlex.quote(distribution), timeout)
        if code != 0:
            return "" if _pip_missing(output) else None  # not on PyPI: an import the candidate got wrong
        data["python_extra"] = extra + [distribution]
        data.pop("python_stamp", None)  # the next prepare installs the full set again
        _save(root, data)
        return f"installed the missing Python package {distribution}"
    env = Environment(root, python=(root / "py").is_dir())
    code, output = _run(isolation, root, snapshot, env.prefix() + command, timeout, env=env)
    if code is None or (code and NETWORK_FAULT.search(output)):
        return None  # the warm-up itself could not reach what it needs: not the candidate's doing
    data["warmups"] = int(data.get("warmups") or 0) + 1
    _save(root, data)
    return "ran the tests once with network to fetch what they download for themselves"


def defer_heal(source: Path, detail: str) -> str | None:
    """Leave heal() to the next verify's prepare, when this scan has no time for it.

    Returns '' when the failure is plainly the candidate's own (a module the
    checkout itself provides), else None after recording the fault.
    """
    key = repo_key(source)
    if key is None:
        return None
    module = missing_module(detail)
    if module and _own_module(Path(source), module.split(".")[0]):
        return ""
    root = _root(key)
    lock = _lock(root)
    try:
        data = record(root)
        data["pending_fault"] = detail[-OUTPUT_TAIL:]
        _save(root, data)
    finally:
        lock.close()
    return None


def heal(isolation, source: Path, command: str, detail: str, timeout: float) -> str | None:
    """Fix the environment after an offline run failed for an environment reason.

    Returns what was done: a missing third-party module is installed and
    remembered; otherwise the command runs once with network to fill user/ and
    tmp/. '' means the failure is the candidate's own: the missing module is
    in the checkout itself, or PyPI has no such package. None means nothing
    could be done: no origin, the module was installed once already, or the
    install or warm-up could not reach what it needed.
    """
    key = repo_key(source)
    if key is None:
        return None
    root = _root(key)
    with tempfile.TemporaryDirectory(prefix="fleet-verify-env-") as directory:
        snapshot = Path(directory) / "candidate"
        shutil.copytree(source, snapshot, symlinks=True)
        isolation.make_worker_writable(snapshot)
        lock = _lock(root)
        try:
            return _heal_locked(isolation, root, record(root), snapshot, command, detail,
                                min(timeout, PREPARE_SECONDS) if missing_module(detail) else timeout)
        finally:
            lock.close()
            if os.geteuid() != 10001:
                subprocess.run(isolation.chown_cmd(snapshot), text=True, capture_output=True, check=False)
