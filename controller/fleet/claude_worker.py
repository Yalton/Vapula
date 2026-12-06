"""Claude-tier workers that run the Claude Code CLI itself, headless.

The Claude subscription serves only Claude Code, so this tier cannot share
OpenCode. The worker container's main process is `claude -p`, writing
stream-json to its stdout; Docker keeps that log after the process exits, so a
later scan reads the outcome from the container's exit and its final result
line, and Vapula reads activity from the same log. The broker grant reaches
Claude Code as ANTHROPIC_AUTH_TOKEN.
"""

from __future__ import annotations

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
import uuid

from fleet import broker_client, isolation, worker_limits
from fleet import remote_mcp
from fleet.harness_contract import stable_event_id
from fleet.opencode_config import TEAM_MCP_NAME, TEAM_TOOLS, team_mcp_url
from fleet.opencode_event_size import truncate_tool_call

# This alias resolves to the current Opus model.
MODEL = os.environ.get("FLEET_CLAUDE_MODEL", "opus")
# The worker has no endpoint or key of its own: everything is read through
# Docker. These placeholders keep the shared worker metadata complete.
ENDPOINT = "docker:logs"
KEY = "none"

# umask 0007 keeps the checkout group-writable and safe.directory accepts the
# controller-owned mount, so the controller can reclaim and commit the checkout afterwards. The prompt travels in the
# environment to avoid shell quoting.
COMMAND = (
    "umask 0007; git config --global --add safe.directory /workspace; "
    'exec claude -p "$FLEET_PROMPT" --output-format stream-json --verbose '
    '--dangerously-skip-permissions --model "$FLEET_CLAUDE_MODEL" --session-id "$FLEET_SESSION"'
)
# A follow-up turn continues the same session (Claude Code keeps its ID unless
# --fork-session is given), so its transcript must outlive the first container.
RESUME_COMMAND = COMMAND.replace('--session-id "$FLEET_SESSION"', '--resume "$FLEET_SESSION"')
# A read-only worker (a planner): --tools leaves only the reading tools and
# Write, so Bash, Edit, NotebookEdit, web and Task tools do not exist for it;
# dontAsk denies every use not pre-approved, and --allowedTools approves Write
# only for the named files, by absolute path inside the container. File-write
# rules are spelled Edit(//abs/path) (they cover Write too); Write(...) path
# rules never match. Checked against Claude Code 2.1.289 with a scripted fake
# API: Write elsewhere, Edit and Bash were refused, the plan file was written.
READ_TOOLS = ("Read", "Glob", "Grep")
WORKSPACE = "/workspace"

# MCP servers a writing worker's Claude Code starts, by name. worker-image/
# installs their commands (and a headless Chromium and Xvfb); fleet/image_smoke.py starts
# each exactly as written here. A read-only worker gets none: dontAsk would
# deny their tools anyway. A team worker, read-only or not, also gets the team
# endpoint (team_server).
MCP_SERVERS = {
    # One fixed project, the checkout, in the context written for Claude Code
    # (it drops Serena's tools that duplicate Claude Code's own). The image's
    # SERENA_HOME config keeps Serena's per-project data out of the checkout.
    "serena": {"type": "stdio", "command": "serena", "args": [
        "start-mcp-server", "--context", "claude-code", "--project", WORKSPACE,
        "--enable-web-dashboard", "False", "--open-web-dashboard", "False"]},
    # No display; and with every capability dropped Chromium cannot build its
    # sandbox. The profile stays in memory and unnamed output files in /tmp, so
    # neither lands in the checkout.
    "playwright": {"type": "stdio", "command": "playwright-mcp", "args": [
        "--headless", "--browser", "chromium", "--no-sandbox", "--isolated",
        "--output-dir", "/tmp/playwright-mcp"]},
    # GUI programs and games in a private headless display. Only its xvfb
    # backend runs here (no GPU), so display_start needs backend="xvfb", and a
    # Godot game --rendering-driver opengl3.
    "eyesol8": {"type": "stdio", "command": "eyesol8", "args": []},
}
# A worker with MCP servers gets their JSON in the environment, and the shell
# writes it to a file for --mcp-config: expanded onto claude's command line,
# the team entry's token would show in /proc/<pid>/cmdline and `docker top`.
# printf is a shell builtin, so no process gets the JSON as an argument
# either. The file sits in the container's private tmpfs home (mode 700),
# outside the checkout, readable only by the worker user (umask 077); the
# variable is unset so Claude Code and its tools do not inherit it.
MCP_FILE = isolation.WORKER_HOME + "/.fleet-mcp.json"
MCP_WRITE = (f"(umask 077; printf '%s' \"$FLEET_MCP_CONFIG\" > {MCP_FILE}); "
             "unset FLEET_MCP_CONFIG; ")
MCP_FLAG = f" --mcp-config {MCP_FILE}"


def with_mcp(command: str) -> str:
    """*command* writing FLEET_MCP_CONFIG to MCP_FILE first and passing it to claude."""
    return command.replace("exec claude", MCP_WRITE + "exec claude", 1) + MCP_FLAG


def mcp_names(value: str) -> tuple[str, ...]:
    """FLEET_CLAUDE_MCP's comma-separated server names; empty for none."""
    return tuple(name.strip() for name in value.split(",") if name.strip())


MCP = mcp_names(os.environ.get("FLEET_CLAUDE_MCP", "serena,playwright,eyesol8"))


def mcp_config(names: tuple[str, ...], extra: dict | None = None) -> str:
    """The --mcp-config JSON for the named MCP_SERVERS, plus *extra* entries."""
    unknown = [name for name in names if name not in MCP_SERVERS]
    if unknown:
        raise ValueError(f"unknown MCP servers in FLEET_CLAUDE_MCP: {', '.join(unknown)}")
    return json.dumps({"mcpServers": {**{name: MCP_SERVERS[name] for name in names}, **(extra or {})}})


def team_server(team_token: str | None) -> dict:
    """The team endpoint's --mcp-config entry for a team worker; none otherwise.

    Checked against Claude Code 2.1.289 with a fake API and a fake MCP server:
    an http entry's headers go with every MCP request, and the token never
    appears in the stream-json output (the container log).
    """
    url = team_mcp_url(team_token)
    if not url:
        return {}
    return {TEAM_MCP_NAME: {"type": "http", "url": url,
                            "headers": {"Authorization": f"Bearer {team_token}"}}}


def read_only_flags(writable: tuple[str, ...] = (), *, team: bool = False) -> str:
    """Claude Code flags replacing --dangerously-skip-permissions for a read-only worker.

    *team* approves the team endpoint's tools. --tools lists built-in tools
    only: in Claude Code 2.1.289 MCP tools stay visible beside it, and
    dontAsk refuses them unless --allowedTools names each as mcp__team__<tool>.
    """
    from fleet import launch
    names = launch.writable_names(writable)
    tools = READ_TOOLS + (("Write",) if names else ())
    allowed = READ_TOOLS + tuple(f"Edit(/{WORKSPACE}/{name})" for name in names)
    if team:
        allowed += tuple(f"mcp__{TEAM_MCP_NAME}__{tool}" for tool in TEAM_TOOLS)
    return ("--permission-mode dontAsk --tools " + ",".join(tools) +
            " --allowedTools " + " ".join(f"'{rule}'" for rule in allowed))
# Where a worker with a controller-owned state directory keeps CLAUDE_CONFIG_DIR.
# /home stays an empty tmpfs; only this one extra directory is mounted.
STATE_MOUNT = "/fleet-claude"


def state_dir(workspace: str | Path) -> Path:
    """The controller-owned Claude Code state directory for one checkout, beside it."""
    workspace = Path(workspace)
    return workspace.parent / f"{workspace.name}.claude-state"


def ensure_state_dir(path: Path) -> Path:
    """Create *path* writable by the worker's group, like a prepared checkout."""
    if path.is_symlink():
        raise RuntimeError(f"refusing a symlinked Claude state directory: {path}")
    path.mkdir(mode=0o770, exist_ok=True)
    path.chmod(0o770)
    return path


def launch_args(name: str, checkout: Path, prompt: str, token: str, session: str, *,
                state: Path | None = None, resume: bool = False, read_only: bool = False,
                writable: tuple[str, ...] = (), model: str | None = None,
                team_token: str | None = None, agent_id: str | None = None,
                compute_env: dict[str, str] | None = None) -> tuple[list[str], dict[str, str]]:
    """The docker argv and the environment values it forwards (`isolation.env_args`).

    *model* is the agent's model from the settings; MODEL (the env default) otherwise.
    *team_token* is a team worker's /team-mcp token: it adds the team entry,
    which travels in FLEET_MCP_CONFIG like every MCP entry and reaches claude
    as a file (MCP_WRITE), never on the docker or claude argv.
    *compute_env* carries VAPULA_URL and VAPULA_TOKEN for `vapula run` (writing workers only).
    """
    team = team_server(team_token)
    command = RESUME_COMMAND if resume else COMMAND
    if read_only:
        command = command.replace("--dangerously-skip-permissions", read_only_flags(writable, team=bool(team)))
    env = {
        **isolation.WORKER_PYTHON_ENV,
        **broker_client.worker_env("claude", token),
        "FLEET_PROMPT": prompt, "FLEET_CLAUDE_MODEL": model or MODEL, "FLEET_SESSION": session,
        # Nothing but model traffic, which the broker carries, leaves the worker.
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1",
        **isolation.catalog_env(),
        **isolation.arc_env(),
    }
    if compute_env and not read_only:
        env.update(compute_env)
    servers = () if read_only else MCP
    remote = remote_mcp.servers(agent_id, harness="claude") if not read_only else {}
    if servers or team or remote:
        env["FLEET_MCP_CONFIG"] = mcp_config(servers, {**team, **remote})
        command = with_mcp(command)
    mount = []
    if state is not None:
        env["CLAUDE_CONFIG_DIR"] = STATE_MOUNT
        mount = ["--mount", f"type=bind,src={state},dst={STATE_MOUNT}"]
    skills = isolation.skills_mount(isolation.CLAUDE_SKILLS_MOUNT)
    if skills:
        command += f" --add-dir {isolation.SKILLS_ADD_DIR}"
    return isolation._hardening_args(name, checkout, network=isolation.WORKER_NETWORK, detached=True) + [
        *mount, *skills, *isolation.env_args(env), "--entrypoint", "/bin/sh", isolation.IMAGE, "-c", command,
    ], env


def start(workspace: str | Path, prompt: str, *, name: str, token: str,
          state: Path | None = None, resume: str | None = None, read_only: bool = False,
          writable: tuple[str, ...] = (), model: str | None = None,
          team_token: str | None = None, agent_id: str | None = None,
          compute_env: dict[str, str] | None = None) -> isolation.Worker:
    """Start Claude Code on *prompt*; return once its container is running.

    *state* keeps Claude Code's session files in a controller-owned directory,
    so a later container can *resume* that session ID with a new prompt.
    """
    checkout = Path(workspace).resolve()
    if not checkout.is_dir():
        raise RuntimeError(f"candidate workspace does not exist: {checkout}")
    if resume and state is None:
        raise ValueError("resuming a Claude Code session needs its state directory")
    session = resume or str(uuid.uuid4())
    values = None
    try:
        args, values = launch_args(name, checkout, prompt, token, session, state=state, resume=bool(resume),
                                   read_only=read_only, writable=writable, model=model,
                                   team_token=team_token, agent_id=agent_id, compute_env=compute_env)
        isolation._run(args, env=values, timeout=60)
    except subprocess.CalledProcessError as exc:
        # Keep docker's reason (exit 125 is otherwise undiagnosable) without the
        # environment values it may echo: the grant travels there, not on the argv.
        isolation.stop_worker(name)
        raise RuntimeError(f"claude worker {name} failed to start: docker run exited {exc.returncode}: "
                           f"{isolation.launch_diagnostic(exc.stderr, values)}") from None
    except BaseException:
        isolation.stop_worker(name)
        raise
    return isolation.Worker(name, ENDPOINT, KEY, session, isolation.CLAUDE_CODE)


def _inspect(name: str) -> tuple[str, int | None, float | None]:
    """Docker state, exit code and start time; ("", None, None) once gone."""
    result = subprocess.run(
        [isolation.DOCKER, "inspect", "--format",
         "{{.State.Status}} {{.State.ExitCode}} {{.State.StartedAt}}", name],
        text=True, capture_output=True, check=False, timeout=20)
    if result.returncode:
        detail = result.stderr.lower()
        if "no such object" in detail or "no such container" in detail:
            return "", None, None
        raise RuntimeError(f"could not inspect {name}: {result.stderr.strip()[:200]}")
    state, code, started = (result.stdout.strip().split(" ", 2) + ["", ""])[:3]
    try:
        stamp = re.sub(r"(\.\d{6})\d+", r"\1", started).replace("Z", "+00:00")
        started_at = datetime.fromisoformat(stamp).timestamp()
    except ValueError:
        started_at = None
    return state.lower(), int(code) if code.lstrip("-").isdigit() else None, started_at


def _log_lines(name: str, since: str | None = None, timeout: float = 20) -> list[tuple[str, str]]:
    """(docker timestamp, line) pairs from the worker's stdout."""
    args = [isolation.DOCKER, "logs", "--timestamps"]
    if since:
        args += ["--since", since]
    result = subprocess.run([*args, name], text=True, capture_output=True, check=False, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"could not read logs of {name}: {result.stderr.strip()[:200]}")
    lines = []
    for raw in result.stdout.splitlines():
        stamp, _, line = raw.partition(" ")
        if line:
            lines.append((stamp, line))
    return lines


def _messages(lines):
    for stamp, line in lines:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if isinstance(message, dict):
            yield stamp, line, message


def quiet(container: str, started: float | None) -> bool:
    """Whether a running Claude or agy worker must stop (fleet/worker_limits.stopped),
    its last stdout line being its last activity. Docker's log is read only once
    the container could be stopped; an unreadable start time fails closed."""
    if started is not None and time.time() - started <= worker_limits.soonest(container):
        return False
    try:
        last = worker_limits.last_log_activity(container, isolation.DOCKER)
    except OSError:
        last = time.time()  # unreadable is not quiet: only the time limit can stop it this scan
    return worker_limits.stopped(container, last, started)


def terminal_status(worker: isolation.Worker) -> str | None:
    """FINISHED once Claude Code exits with a successful result; ERROR otherwise.

    A running worker quiet past its agent's idle limit, or past its agent's
    time limit, is ERROR (fleet/worker_limits), and the controller's stop removes it. An unanswered
    Docker is ambiguous, so it reads as running.
    """
    try:
        state, code, started = _inspect(worker.container)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None
    if state == "running":
        return "ERROR" if quiet(worker.container, started) else None
    if state != "exited" or code != 0:
        return "ERROR"
    try:
        results = [message for _, _, message in _messages(_log_lines(worker.container))
                   if message.get("type") == "result"]
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return "ERROR"
    if results and results[-1].get("subtype") == "success" and not results[-1].get("is_error"):
        return "FINISHED"
    return "ERROR"


def _activities(message: dict, session: str):
    """Claude Code stream-json as the activity events Vapula shows for OpenCode."""
    kind = message.get("type")
    content = (message.get("message") or {}).get("content")
    if kind == "assistant" and isinstance(content, list):
        for index, block in enumerate(content):
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and block.get("text"):
                yield index, {"type": "token", "content": block["text"], "messageId": session,
                              "partId": f"{message['message'].get('id', '')}:{index}"}
            elif block.get("type") == "tool_use":
                yield index, truncate_tool_call({
                    "type": "tool_call", "tool": block.get("name", ""), "args": block.get("input") or {},
                    "callId": block.get("id", ""), "status": "running", "output": "", "messageId": session})
    elif kind == "user" and isinstance(content, list):
        for index, block in enumerate(content):
            if isinstance(block, dict) and block.get("type") == "tool_result":
                output = block.get("content")
                if isinstance(output, list):
                    output = "\n".join(str(part.get("text", "")) for part in output if isinstance(part, dict))
                yield index, truncate_tool_call({
                    "type": "tool_call", "tool": "", "args": {}, "callId": block.get("tool_use_id", ""),
                    "status": "error" if block.get("is_error") else "completed",
                    "output": str(output or ""), "messageId": session})
    elif kind == "result":
        if message.get("is_error") or message.get("subtype") != "success":
            yield 0, {"type": "error", "error": str(message.get("result") or message.get("subtype"))[:2000],
                      "messageId": session}
        yield 1, {"type": "step_finish", "messageId": session, "stepId": "result",
                  "tokens": message.get("usage") or {}, "cost": message.get("total_cost_usd", 0)}


def fetch_events(worker: isolation.Worker, since: str | None = None, timeout: float = 4) -> list[dict]:
    """Activity at or after *since*; event IDs depend only on the log line."""
    events = []
    for stamp, line, message in _messages(_log_lines(worker.container, since, timeout)):
        digest = hashlib.sha256(f"{stamp} {line}".encode()).hexdigest()
        for index, activity in _activities(message, worker.conversation):
            events.append({**activity, "id": stable_event_id(worker.conversation, f"{digest}:{index}"),
                           "timestamp": stamp})
    return events
