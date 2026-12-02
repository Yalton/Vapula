"""Antigravity-tier workers: Google's own `agy` CLI, headless, in the fleet worker container.

The container's main process is `agy -p` writing stream-json to stdout (stderr
joined to it, so the AGY_ERROR line lands in the same log). Docker keeps that
log after the process exits, so status and activity are read from it exactly as
for a Claude Code worker (fleet/claude_worker.py).

Unlike Claude and Codex, no broker grant carries the traffic: Antigravity's
terms forbid third-party software from using or refreshing its OAuth token, so
the worker holds that token itself. It gets a throwaway copy of the master
home's .gemini (fleet/antigravity.copy_home), mounted read-only and copied into
its private tmpfs home before agy starts; a token agy refreshes there dies with
the container. The copy on the host is removed when the worker stops.

Each stream-json line is {"event": KIND, KIND: {...}}, with KIND one of init,
step_update and result. That was checked against real agy 1.4.12 runs on
2026-11-07 (vap-oq1a), which are kept in tests/fixtures/antigravity. The same
runs showed a read-only worker's settings.json rules hold headless: agy denied
both the write_file and the run_command it was not allowed
(antigravity.worker_settings).
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
import uuid
from pathlib import Path

from fleet import antigravity, isolation, remote_mcp, subscription, usage
from fleet.harness_contract import stable_event_id
from fleet.opencode_config import TEAM_MCP_NAME, team_mcp_url
from fleet.opencode_event_size import truncate_tool_call

MODEL = os.environ.get("FLEET_AGY_MODEL", "gemini-4-argon")
MAX_SECONDS = int(os.environ.get("FLEET_AGY_MAX_SECONDS", "3600"))
ENDPOINT = "docker:logs"
KEY = "none"
# Where the worker's copy of the master home is mounted, read-only.
HOME_MOUNT = "/fleet-agy"
LABEL = f"fleet.provider={antigravity.PROVIDER}"

# The copy goes into the private tmpfs home with umask 077 (the token stays the worker user's);
# umask 0007 then keeps the checkout group-writable as for every worker. The prompt and settings
# travel in the environment to avoid shell quoting.
COMMAND = (
    f'umask 0077; mkdir -p "$HOME/.gemini" && cp -R {HOME_MOUNT}/.gemini/. "$HOME/.gemini/"; '
    "umask 0007; git config --global --add safe.directory /workspace; "
    'exec agy -p "$FLEET_PROMPT" --output-format stream-json --model "$FLEET_AGY_MODEL" '
    '--print-timeout "$FLEET_AGY_TIMEOUT" --settings "$FLEET_AGY_SETTINGS" '
    "--dangerously-skip-permissions 2>&1"
)
# A read-only worker (a planner, a reviewer) runs without auto-approval: headless agy then
# refuses every tool action its settings.json does not allow (antigravity.worker_settings).
READ_ONLY_COMMAND = COMMAND.replace(" --dangerously-skip-permissions", "")

# A resumable worker keeps its conversation beside the checkout (state_dir), mounted here
# read-write: agy's conversations/ and brain/ in the private home are links into it, so the
# next turn's container finds the conversation that `--conversation` names. The sign-in
# stays in the tmpfs home; only the conversation outlives the container.
STATE_MOUNT = "/fleet-agy-state"
CLI_DIR = '"$HOME/.gemini/antigravity-cli"'
STATE_LINKS = (f"mkdir -p {STATE_MOUNT}/conversations {STATE_MOUNT}/brain {CLI_DIR} && "
               f"rm -rf {CLI_DIR}/conversations {CLI_DIR}/brain && "
               f"ln -s {STATE_MOUNT}/conversations {CLI_DIR}/conversations && "
               f"ln -s {STATE_MOUNT}/brain {CLI_DIR}/brain; ")
RESUME_FLAG = ' --conversation "$FLEET_AGY_CONVERSATION"'


def state_dir(workspace: str | Path) -> Path:
    """The controller-owned directory one checkout's agy conversation is kept in, beside it."""
    workspace = Path(workspace)
    return workspace.parent / f"{workspace.name}.agy-state"


def conversation_id(container: str, timeout: float = 10) -> str:
    """The conversation a finished worker's agy ran, from its log; "" when none is shown.

    The init event has it beside "init" (agy 1.4.12), each step_update and the result
    inside their body."""
    from fleet import claude_worker
    for _stamp, _line, message in _messages(claude_worker._log_lines(container, None, timeout)):
        if message is None:
            continue
        _kind, body = _event(message)
        for value in (message.get("conversation_id"), body.get("conversation_id") if isinstance(body, dict) else None):
            if isinstance(value, str) and value:
                return value
    return ""


# A worker with MCP servers gets agy's mcp_config.json in the environment, and the shell
# writes it into the private home after the copy, replacing any the master had. The file
# holds bearer tokens (agy does not expand ${VAR} in headers), so it is written by printf,
# a builtin, under umask 077: never on the docker or agy argv, never in the host copy. The
# variable is unset before agy starts, so its tools do not inherit it.
MCP_FILE = '"$HOME/.gemini/config/mcp_config.json"'
MCP_WRITE = (f'mkdir -p "$HOME/.gemini/config" && (umask 077; printf \'%s\' "$FLEET_MCP_CONFIG" > {MCP_FILE}); '
             "unset FLEET_MCP_CONFIG; ")


def local_servers(names: tuple[str, ...] | None = None) -> dict:
    """agy entries for the image's stdio MCP servers, the ones a Claude Code worker gets
    (claude_worker.MCP_SERVERS, chosen by FLEET_CLAUDE_MCP), in the shape `agy mcp add`
    writes for a command: command, args, disabled. Serena runs in its own antigravity
    context, which leaves out the file and shell tools agy has itself."""
    from fleet import claude_worker
    names = claude_worker.MCP if names is None else names
    unknown = [name for name in names if name not in claude_worker.MCP_SERVERS]
    if unknown:
        raise ValueError(f"unknown MCP servers in FLEET_CLAUDE_MCP: {', '.join(unknown)}")
    entries = {}
    for name in names:
        server = claude_worker.MCP_SERVERS[name]
        args = list(server["args"])
        if name == "serena":
            args[args.index("--context") + 1] = "antigravity"
        entries[name] = {"command": server["command"], "args": args, "disabled": False}
    return entries


def mcp_servers(team_token: str | None, agent_id: str | None, *, remote: bool = True) -> dict:
    """agy mcpServers entries: the team endpoint for a team worker and, unless not *remote*
    (a read-only worker), the image's stdio servers and the agent's remote servers."""
    url = team_mcp_url(team_token)
    team = {TEAM_MCP_NAME: remote_mcp.antigravity_entry(url, team_token)} if url else {}
    if not remote:
        return team
    return {**local_servers(), **team, **remote_mcp.servers(agent_id, harness="antigravity")}


def launch_args(name: str, checkout: Path, prompt: str, session: str, home: Path, *,
                read_only: bool = False, model: str | None = None, team_token: str | None = None,
                agent_id: str | None = None, state: Path | None = None,
                resume: str | None = None,
                compute_env: dict[str, str] | None = None) -> tuple[list[str], dict[str, str]]:
    """The docker argv and the environment values it forwards (`isolation.env_args`).

    A writing worker gets the image's stdio MCP servers (local_servers), the team endpoint
    (with *team_token*) and *agent_id*'s remote MCP servers through FLEET_MCP_CONFIG
    (MCP_WRITE). A read-only worker gets the team
    endpoint only, as a read-only Claude Code worker does; its settings allow just the
    team tools (antigravity.worker_settings).
    *state* keeps the conversation for a later turn (STATE_LINKS); *resume* is the
    conversation that turn continues, which needs the same *state*.
    *compute_env* carries VAPULA_URL and VAPULA_TOKEN for `vapula run` (writing workers only).
    """
    if resume and state is None:
        raise ValueError("resuming an agy conversation needs its state directory")
    env = {
        **isolation.WORKER_PYTHON_ENV,
        "FLEET_PROMPT": prompt, "FLEET_AGY_MODEL": model or MODEL, "FLEET_SESSION": session,
        "FLEET_AGY_TIMEOUT": f"{MAX_SECONDS}s", "FLEET_AGY_SETTINGS": f"{HOME_MOUNT}/{antigravity.SESSION_SETTINGS}",
        # The image pins agy; its self-updater must never replace it mid-run.
        "AGY_CLI_DISABLE_AUTO_UPDATE": "1",
        **isolation.catalog_env(),
        **isolation.arc_env(),
    }
    if compute_env and not read_only:
        env.update(compute_env)
    command = READ_ONLY_COMMAND if read_only else COMMAND
    servers = mcp_servers(team_token, agent_id, remote=not read_only)
    if servers:
        env["FLEET_MCP_CONFIG"] = json.dumps({"mcpServers": servers})
        command = command.replace("umask 0007; ", "umask 0007; " + MCP_WRITE, 1)
    mount = []
    if state is not None:
        command = command.replace("git config --global", STATE_LINKS + "git config --global", 1)
        mount = ["--mount", f"type=bind,src={state},dst={STATE_MOUNT}"]
    if resume:
        env["FLEET_AGY_CONVERSATION"] = resume
        command = command.replace(" 2>&1", RESUME_FLAG + " 2>&1", 1)
    return isolation._hardening_args(name, checkout, network=isolation.WORKER_NETWORK, detached=True) + [
        "--label", LABEL,
        "--mount", f"type=bind,src={home},dst={HOME_MOUNT},readonly", *mount,
        *isolation.env_args(env), "--entrypoint", "/bin/sh", isolation.IMAGE, "-c", command,
    ], env


def start(workspace: str | Path, prompt: str, *, name: str, read_only: bool = False,
          writable: tuple[str, ...] = (), model: str | None = None, team_token: str | None = None,
          agent_id: str | None = None, state: Path | None = None, resume: str | None = None,
          compute_env: dict[str, str] | None = None, **_unused) -> isolation.Worker:
    """Start agy on *prompt*; return once its container is running.

    Refused (antigravity.NotConfigured) before anything starts when the owner
    has not signed in. A team worker's *team_token* and *agent_id*'s remote MCP
    servers reach agy only through the container's environment (launch_args).
    """
    checkout = Path(workspace).resolve()
    if not checkout.is_dir():
        raise RuntimeError(f"candidate workspace does not exist: {checkout}")
    home = antigravity.claim_home(None, None, name, read_only=read_only, writable=writable,
                                  team=bool(read_only and team_mcp_url(team_token)))
    session = str(uuid.uuid4())
    values = None
    try:
        args, values = launch_args(name, checkout, prompt, session, home, read_only=read_only, model=model,
                                   team_token=team_token, agent_id=agent_id, state=state, resume=resume,
                                   compute_env=compute_env)
        isolation._run(args, env=values, timeout=60)
    except subprocess.CalledProcessError as exc:
        isolation.stop_worker(name)
        raise RuntimeError(f"antigravity worker {name} failed to start: docker run exited {exc.returncode}: "
                           f"{isolation.launch_diagnostic(exc.stderr, values)}") from None
    except BaseException:
        isolation.stop_worker(name)
        raise
    return isolation.Worker(name, ENDPOINT, KEY, session, isolation.ANTIGRAVITY)


def _messages(lines):
    """(stamp, line, JSON object or None) for each log line."""
    for stamp, line in lines:
        try:
            message = json.loads(line)
        except ValueError:
            message = None
        yield stamp, line, message if isinstance(message, dict) else None


def _event(message: dict) -> tuple[str, dict]:
    """An agy stream-json line {"event": KIND, KIND: {...}} as (KIND, its body)."""
    kind = message.get("event")
    body = message.get(kind) if isinstance(kind, str) else None
    return (kind, body) if isinstance(body, dict) else ("", {})


def _failed(result: dict) -> bool:
    status = str(result.get("status") or "").lower()
    return bool(result.get("error") or result.get("finished_reason") or status in ("error", "failed", "failure"))


def terminal_status(worker: isolation.Worker) -> str | None:
    """FINISHED once agy exits 0 without an error result; ERROR otherwise.

    agy exits 3 (with an AGY_ERROR line) when a turn ends on a model or agent
    failure, and its result carries finished_reason when a turn was cut short.
    A running worker past its deadline is ERROR. An unanswered Docker reads as running.
    """
    from fleet import claude_worker
    try:
        state, code, started = claude_worker._inspect(worker.container)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None
    if state == "running":
        # agy's own --print-timeout ends the turn first; this is the backstop.
        return "ERROR" if started is None or time.time() - started > MAX_SECONDS + 300 else None
    if state != "exited" or code != 0:
        return "ERROR"
    try:
        results = [body for _, _, message in _messages(claude_worker._log_lines(worker.container))
                   if message is not None for kind, body in (_event(message),) if kind == "result"]
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return "ERROR"
    return "ERROR" if results and _failed(results[-1]) else "FINISHED"


def _tool_status(state) -> str:
    """A step's state (ACTIVE, DONE, ERROR, ...) as a Vapula tool-call status."""
    state = str(state or "").lower()
    if any(word in state for word in ("error", "fail", "denied", "cancel")):
        return "error"
    if any(word in state for word in ("done", "complete", "success", "finished")):
        return "completed"
    return "running"


def _tool_output(info: dict) -> str:
    output = info.get("output")
    if isinstance(output, str) and output:
        return output
    error = info.get("error")
    if isinstance(error, dict):
        error = error.get("message")
    return error if isinstance(error, str) else ""


def _error_line(line: str) -> bool:
    flat = line.strip().lower()
    return (flat.startswith(("agy_error", "error:", "fatal")) or "auto-denied" in flat
            or usage.limit_error(line) or usage.capacity_error(line)
            or any(sign in flat for sign in usage.AUTH_SIGNS))


def _activities(message: dict | None, line: str, session: str):
    """agy's stream-json (or its plain stderr lines) as the activity events Vapula shows."""
    if message is None:
        if _error_line(line):
            yield 0, {"type": "error", "error": line.strip()[:2000], "messageId": session}
        return
    kind, body = _event(message)
    if kind == "step_update":
        step = str(body.get("step_index", ""))
        tool = body.get("tool_name")
        if tool:
            info = body.get("tool_info") if isinstance(body.get("tool_info"), dict) else {}
            args = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
            yield 0, truncate_tool_call({
                "type": "tool_call", "tool": str(tool), "args": args, "callId": step,
                "status": _tool_status(body.get("state")), "output": _tool_output(info), "messageId": session})
        else:
            text = body.get("text_delta")
            if isinstance(text, str) and text.strip():
                yield 0, {"type": "token", "content": text, "messageId": session, "partId": step}
    elif kind == "result":
        if _failed(body):
            error = body.get("error")
            why = (error if isinstance(error, str) else "") or str(body.get("finished_reason") or "") \
                or "agy ended with an error"
            yield 0, {"type": "error", "error": why[:2000], "messageId": session}
        yield 1, {"type": "step_finish", "messageId": session, "stepId": "result",
                  "tokens": body.get("usage") if isinstance(body.get("usage"), dict) else {}, "cost": 0}


def fetch_events(worker: isolation.Worker, since: str | None = None, timeout: float = 4) -> list[dict]:
    """Activity at or after *since*; event IDs depend only on the log line."""
    from fleet import claude_worker
    events = []
    for stamp, line, message in _messages(claude_worker._log_lines(worker.container, since, timeout)):
        digest = hashlib.sha256(f"{stamp} {line}".encode()).hexdigest()
        for index, activity in _activities(message, line, worker.conversation):
            events.append({**_redacted(activity), "id": stable_event_id(worker.conversation, f"{digest}:{index}"),
                           "timestamp": stamp})
    return events


def _redacted(value):
    """*value* with every string passed through subscription.redact: the agent holds a
    Google token, and anything it prints is stored and shown."""
    if isinstance(value, str):
        return subscription.redact(value)
    if isinstance(value, dict):
        return {key: _redacted(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redacted(item) for item in value]
    return value
