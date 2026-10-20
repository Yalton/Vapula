"""The live check: run a repository's scenario against one Docker Engine version.

The sandbox is a Docker-in-Docker container (`docker:{cycle}-dind`) run under
the Sysbox runtime, so its inner engine works without --privileged and the host
Docker socket is never mounted into anything. Like fleet/isolation.py, the
runner drives the host's Docker CLI.

Two phases (upkeep design spec, "The live check"):

1. Networked setup: wait for the inner engine, build the program from its
   Dockerfile into that engine, start a registry inside it on loopback, push
   the built program there and pull any images the scenario pins. The build
   runs code a worker may have written, so the sandbox sits on the workers'
   own network (isolation.WORKER_NETWORK: inter-container traffic off, and
   vapula-firewall drops Vapula's ports for it), never the default bridge.
2. Networkless scenario: the sandbox is disconnected from its only network,
   which leaves it nothing but loopback, then the scenario script runs with
   ENGINE_VERSION, REGISTRY and the program at /work ("Scenario format").

A failure of ours (no Sysbox, a pull that failed, a timeout before the script
started) is reported as INFRASTRUCTURE and never as a scenario failure, which
callers treat as a candidate host breakage. A script that started and then
outlived its timeout is the scenario's own failure: a host that breaks a
program can just as well make it hang.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

from . import eol, isolation, project

DOCKER = isolation.DOCKER
RUNTIME = "sysbox-runc"
COMPONENT = "docker-engine"
LABEL = "fleet.live-check=1"
# The setup phase's network: the one workers use (see the module docstring).
NETWORK = isolation.WORKER_NETWORK
# The registry the scenario publishes to, inside the sandbox, on its loopback.
# An IP, not "localhost": busybox tools try ::1 first, where nothing listens.
# Docker trusts 127.0.0.0/8 registries over plain HTTP by default.
REGISTRY_IMAGE = "registry:2.8.3"
REGISTRY = "127.0.0.1:5000"
PROGRAM_IMAGE = f"{REGISTRY}/program:live-check"
WORKDIR = "/work"

PULL_TIMEOUT_SECONDS = 600
REGISTRY_TIMEOUT_SECONDS = 300
PIN_PULL_TIMEOUT_SECONDS = 300
CREATE_TIMEOUT_SECONDS = isolation.CREATE_TIMEOUT_SECONDS
STEP_TIMEOUT_SECONDS = 120
ENGINE_READY_SECONDS = 120
BUILD_TIMEOUT_SECONDS = 1200
SCENARIO_TIMEOUT_RANGE = (60, 1200)
DEFAULT_SCENARIO_TIMEOUT_SECONDS = 600
LOG_LIMIT = 12000
# Printed by the wrapper before the script starts: output without it means
# `docker exec` never ran the script.
STARTED = "fleet-live-check: scenario started"


def scenario_timeout(value):
    """FLEET_LIVE_CHECK_TIMEOUT as seconds, clamped to SCENARIO_TIMEOUT_RANGE.

    An unset or unreadable value is the default, never an import error.
    """
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return DEFAULT_SCENARIO_TIMEOUT_SECONDS
    return min(max(seconds, SCENARIO_TIMEOUT_RANGE[0]), SCENARIO_TIMEOUT_RANGE[1])


SCENARIO_TIMEOUT_SECONDS = scenario_timeout(os.environ.get("FLEET_LIVE_CHECK_TIMEOUT"))


def worst_case_seconds(pinned_images=project.MAX_SCENARIO_IMAGES,
                       scenario_seconds=SCENARIO_TIMEOUT_RANGE[1]):
    """The longest run_scenario can take, every docker call timing out.

    It must stay below isolation.STALE_VERIFIER_SECONDS, or the reaper could
    remove a live check that is still running.
    """
    step = STEP_TIMEOUT_SECONDS
    awaited = step + 1  # _await's last attempt can start just before its deadline.
    return (step * 2 + PULL_TIMEOUT_SECONDS              # info, image inspect, pull
            + CREATE_TIMEOUT_SECONDS + step * 2         # create, cp, start
            + ENGINE_READY_SECONDS + awaited            # inner engine
            + REGISTRY_TIMEOUT_SECONDS + step + awaited  # registry and its wait
            + BUILD_TIMEOUT_SECONDS + step              # build, push
            + PIN_PULL_TIMEOUT_SECONDS * pinned_images
            + step * 4                                  # disconnect, inspect, info, wget
            + scenario_seconds + step                   # scenario, inspect after failure
            + 40 + step)                                # stop_worker, image rm

# The scanner's live phase runs one live job per scan, under its own alarm: a
# proof (both ends of the range, two runs) at most. agent-fleet-watchdog.py
# adds the same bound to the longest scan it waits for.
LIVE_JOB_MARGIN_SECONDS = 300


def live_job_seconds(runs=2):
    """The alarm for a live job of `runs` scenario runs, and its bookkeeping after."""
    return runs * worst_case_seconds() + LIVE_JOB_MARGIN_SECONDS


# LiveResult.reason values.
PASSED = "passed"
# The scenario ran and exited non-zero: the only reason that may be host breakage.
SCENARIO = "scenario"
# The repository could not be set up: the script is missing or its Dockerfile
# does not build. Not host breakage, and not ours either.
SETUP = "setup"
# Ours: no Sysbox, a pull that failed, the engine never started, a timeout
# before the script started.
INFRASTRUCTURE = "infrastructure"


@dataclass(frozen=True)
class LiveResult:
    passed: bool
    log: str
    engine_version: str
    reason: str

    @property
    def host_breakage(self) -> bool:
        """Whether this result may be reported as the host breaking the program."""
        return self.reason == SCENARIO


def dind_image(cycle: str) -> str:
    """The Docker-in-Docker image for an engine cycle: 25.0 -> docker:25.0-dind."""
    return f"docker:{cycle}-dind"


def matrix(policy, today: date | None = None, client=None):
    """(oldest supported, newest stable) docker-engine cycles the policy covers, or None.

    The supported cycles on `today` are narrowed by the host entry's min and
    max; a missing bound is the edge of the supported range. None when the
    policy has no docker-engine host entry (no live check) or its range leaves
    no supported cycle.
    """
    entry = next((item for item in (policy or {}).get("host") or []
                  if item.get("component") == COMPONENT), None)
    if entry is None:
        return None
    client = client or eol.client()
    cycles = sorted((row["cycle"] for row in client.supported_cycles(COMPONENT, today or date.today())),
                    key=eol.cycle_order)
    bounds = entry["range"] if isinstance(entry.get("range"), dict) else {}
    low, high = bounds.get("min"), bounds.get("max")
    cycles = [cycle for cycle in cycles
              if (low is None or eol.cycle_order(cycle) >= eol.cycle_order(low))
              and (high is None or eol.cycle_order(cycle) <= eol.cycle_order(high))]
    return (cycles[0], cycles[-1]) if cycles else None


class _Failed(Exception):
    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def _docker(args, timeout, log, *, what, reason=INFRASTRUCTURE, check=True, started=None):
    """Run one docker command, appending it and its output to `log`.

    A timeout is INFRASTRUCTURE, unless the output so far begins with
    `started`: then the command's own work outlived it, and it is SCENARIO. A
    non-zero exit raises `reason` when `check`, else the completed process is
    returned.
    """
    log.append("$ docker " + " ".join(args))
    try:
        result = subprocess.run([DOCKER, *args], text=True, capture_output=True,
                                check=False, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        output = _text(exc.stdout) + _text(exc.stderr)
        if output.strip():
            log.append(output.strip()[-4000:])
        if started and _text(exc.stdout).startswith(started):
            raise _Failed(SCENARIO, f"{what} did not finish within {timeout}s") from None
        raise _Failed(INFRASTRUCTURE, f"{what} timed out after {timeout}s") from None
    except OSError as exc:
        raise _Failed(INFRASTRUCTURE, f"{what}: could not run docker ({exc})") from None
    output = (result.stdout + result.stderr).strip()
    if output:
        log.append(output[-4000:])
    if check and result.returncode:
        raise _Failed(reason, f"{what} failed (exit {result.returncode})")
    return result


def _text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value or ""


def _await(args, seconds, log, *, what):
    """Repeat a docker command until it succeeds, or fail as INFRASTRUCTURE.

    Only the last attempt is logged.
    """
    deadline = time.monotonic() + seconds
    while True:
        attempt: list[str] = []
        try:
            result = _docker(args, STEP_TIMEOUT_SECONDS, attempt, what=what, check=False)
        except _Failed:
            log.extend(attempt)
            raise
        if result.returncode == 0:
            log.extend(attempt)
            return result
        if time.monotonic() >= deadline:
            log.extend(attempt)
            raise _Failed(INFRASTRUCTURE, f"{what}: not ready within {seconds}s")
        time.sleep(1)


def _sandbox_survived(name, log):
    """Raise INFRASTRUCTURE unless the sandbox is still running and was not OOM-killed."""
    state = _docker(["inspect", "--format", "{{.State.Running}} {{.State.OOMKilled}}", name],
                    STEP_TIMEOUT_SECONDS, log, what="inspect the sandbox after the scenario",
                    check=False)
    if state.returncode or state.stdout.split() != ["true", "false"]:
        raise _Failed(INFRASTRUCTURE, "the sandbox stopped or ran out of memory during the "
                                      f"scenario ({state.stdout.strip() or 'gone'})")


def _scenario_ran(run, name, log):
    """Raise INFRASTRUCTURE unless a non-zero `docker exec` exit was the script's own.

    No start marker means the daemon never ran the script (docker's own exit
    125 among them); a sandbox that stopped or was OOM-killed took the script
    down with it. Once the script started, any exit, 125 included, is its own:
    an inner `docker run` failing with 125 is exactly what host breakage looks like.
    """
    if not run.stdout.startswith(STARTED):
        raise _Failed(INFRASTRUCTURE, f"the scenario never started in the sandbox "
                                      f"(docker exec exit {run.returncode})")
    _sandbox_survived(name, log)


def run_scenario(repo_snapshot: Path, policy, engine_version: str) -> LiveResult:
    """Run the policy's scenario against `engine_version` (a docker-engine cycle)."""
    scenario = (policy or {}).get("scenario")
    if not scenario:
        raise ValueError("the maintenance policy has no scenario")
    snapshot = Path(repo_snapshot)
    log: list[str] = []

    def result(reason, message=None):
        if message:
            log.append(message)
        return LiveResult(reason == PASSED, "\n".join(log)[-LOG_LIMIT:], engine_version, reason)

    if not project._relative_path(scenario.get("path")):
        return result(SETUP, f"scenario path {scenario.get('path')!r} is not repository-relative")
    dockerfile = scenario.get("dockerfile", "Dockerfile")
    if not project._relative_path(dockerfile):
        return result(SETUP, f"scenario dockerfile {dockerfile!r} is not repository-relative")
    images = scenario.get("images") or []
    if (not isinstance(images, list) or len(images) > project.MAX_SCENARIO_IMAGES
            or not all(project.scenario_image(image) for image in images)):
        return result(SETUP, f"scenario images must be at most {project.MAX_SCENARIO_IMAGES} "
                             "image references")
    script = snapshot / scenario["path"]
    if not script.is_file():
        return result(SETUP, f"scenario script {scenario['path']} is not in the repository")
    if "dockerfile" in scenario and not (snapshot / dockerfile).is_file():
        return result(SETUP, f"scenario dockerfile {dockerfile} is not in the repository")
    image = dind_image(engine_version)
    name = f"fleet-live-check-{uuid.uuid4().hex[:16]}"
    pulled = created = False
    try:
        runtimes = _docker(["info", "--format", "{{range $name, $_ := .Runtimes}}{{$name}} {{end}}"],
                           STEP_TIMEOUT_SECONDS, log, what="docker info")
        if RUNTIME not in runtimes.stdout.split():
            raise _Failed(INFRASTRUCTURE, f"the {RUNTIME} runtime is not installed")
        present = _docker(["image", "inspect", "--format", "{{.Id}}", image],
                          STEP_TIMEOUT_SECONDS, log, what="image inspect", check=False)
        if present.returncode:
            pulled = True
            _docker(["pull", "--quiet", image], PULL_TIMEOUT_SECONDS, log, what=f"pull {image}")
        try:
            _docker(["create", "--name", name, "--label", LABEL, "--runtime", RUNTIME,
                     "--network", NETWORK, "--pids-limit", "4096", "--memory", "4g",
                     "--cpus", "2", "--ulimit", "core=0", image],
                    CREATE_TIMEOUT_SECONDS, log, what="create sandbox")
        finally:
            # A timed-out or failed create may still land; removal below covers it.
            created = True
        _docker(["cp", f"{snapshot}/.", f"{name}:{WORKDIR}"], STEP_TIMEOUT_SECONDS, log,
                what="copy the repository into the sandbox")
        _docker(["start", name], STEP_TIMEOUT_SECONDS, log, what="start sandbox")

        # Phase 1: networked setup.
        version = _await(["exec", name, "docker", "version", "--format", "{{.Server.Version}}"],
                         ENGINE_READY_SECONDS, log, what="inner Docker Engine").stdout.strip()
        if version != engine_version and not version.startswith(engine_version + "."):
            raise _Failed(INFRASTRUCTURE, f"inner engine is {version}, not {engine_version}")
        _docker(["exec", name, "docker", "run", "--detach", "--name", "live-check-registry",
                 "--publish", f"{REGISTRY}:5000", REGISTRY_IMAGE],
                REGISTRY_TIMEOUT_SECONDS, log, what="start the local registry")
        registry_up = ["exec", name, "wget", "-q", "-O", "/dev/null", f"http://{REGISTRY}/v2/"]
        _await(registry_up, STEP_TIMEOUT_SECONDS, log, what="local registry")
        if (snapshot / dockerfile).is_file():
            _docker(["exec", "--workdir", WORKDIR, name, "docker", "build", "--file", dockerfile,
                     "--tag", PROGRAM_IMAGE, "."],
                    BUILD_TIMEOUT_SECONDS, log, what="build the program", reason=SETUP)
            _docker(["exec", name, "docker", "push", "--quiet", PROGRAM_IMAGE],
                    STEP_TIMEOUT_SECONDS, log, what="push the program to the local registry")
        for pinned in images:
            _docker(["exec", name, "docker", "pull", "--quiet", "--", pinned],
                    PIN_PULL_TIMEOUT_SECONDS, log, what=f"pull {pinned}")

        # Phase 2: no outside network. Disconnected from its only network the
        # sandbox keeps loopback, which the inner engine and registry use.
        _docker(["network", "disconnect", NETWORK, name], STEP_TIMEOUT_SECONDS, log,
                what="disconnect the sandbox")
        networks = _docker(["inspect", "--format", "{{json .NetworkSettings.Networks}}", name],
                           STEP_TIMEOUT_SECONDS, log, what="inspect sandbox networks")
        try:
            attached = json.loads(networks.stdout or "null")
        except ValueError:
            attached = networks.stdout.strip()
        if attached:
            raise _Failed(INFRASTRUCTURE, f"sandbox is still attached to {attached}")
        _docker(["exec", name, "docker", "info", "--format", "{{.ServerVersion}}"],
                STEP_TIMEOUT_SECONDS, log, what="inner engine after the network cut")
        _docker(registry_up, STEP_TIMEOUT_SECONDS, log, what="local registry after the network cut")
        try:
            run = _docker(["exec", "--workdir", WORKDIR,
                           "--env", f"ENGINE_VERSION={engine_version}",
                           "--env", f"REGISTRY={REGISTRY}", "--env", f"PROGRAM_IMAGE={PROGRAM_IMAGE}",
                           name, "sh", "-c", f'echo "{STARTED}" && exec sh "$0"',
                           f"{WORKDIR}/{scenario['path']}"],
                          SCENARIO_TIMEOUT_SECONDS, log, what="scenario", check=False,
                          started=STARTED)
        except _Failed as hung:
            if hung.reason == SCENARIO:
                _sandbox_survived(name, log)
                return result(SCENARIO, f"{hung} on {image}")
            raise
        if run.returncode:
            _scenario_ran(run, name, log)
            return result(SCENARIO, f"scenario failed (exit {run.returncode}) on {image}")
        return result(PASSED, f"scenario passed on {image} (engine {version})")
    except _Failed as exc:
        return result(exc.reason, str(exc))
    finally:
        if created:
            # --volumes takes the inner engine's /var/lib/docker volume, and
            # with it every inner image.
            try:
                isolation.stop_worker(name)
            except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
                # The result stands; isolation.reap_stale_verifiers is the backstop.
                print(f"  live check: could not remove {name} ({exc})", file=sys.stderr)
        if pulled:
            # Only the image this run pulled: the host's disk is tight.
            try:
                subprocess.run([DOCKER, "image", "rm", image], text=True,
                               capture_output=True, check=False, timeout=STEP_TIMEOUT_SECONDS)
            except (OSError, subprocess.SubprocessError):
                pass
