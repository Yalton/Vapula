"""Run one trusted local OpenCode sender under Vapula's strict handoff gate.

The process keeps the coordination lease alive. Its receipt is a local secret;
the OpenCode project mount is read-only and writes go through HandoffRunner.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx

from fleet import beads, project, recovery, server_beads
from vapula import gitea, handoff_opencode, server
# config.json as the service reads it: within the live fleet settings, whose agents API clients
# name as contacts (vap-y9ja). Plain config.load() refuses such a config.
from vapula.__main__ import load_config
from vapula.handoff_runner import HandoffRunner
from vapula.handoff_service import LocalHandoff
from vapula.store import Store


# sun_path holds 108 bytes on Linux, one of them the terminating NUL.
MAX_SOCKET_PATH = 107
# Seconds to wait before each repeat of a coordination call whose connection
# dropped without an answer (vap-2d0d); the last failure is raised.
RETRY_DELAYS = (.5, 1, 2)


def _post(api_url, path, *, headers, json):
    """POST to Vapula, repeating a bounded number of times if the connection drops.

    Only register and heartbeat come here. Both may repeat: a heartbeat only
    refreshes the lease, and a register replaces this instance's earlier
    session, so one whose answer was lost is fenced off by the next.
    """
    for delay in (*RETRY_DELAYS, None):
        try:
            with httpx.Client(base_url=api_url, timeout=10) as http:
                return http.post(path, headers=headers, json=json)
        except (httpx.NetworkError, httpx.RemoteProtocolError):
            if delay is None:
                raise
            time.sleep(delay)


def _broker(runner, gate_id, directory):
    socket_path = directory / "handoff.sock"
    if len(os.fsencode(socket_path)) > MAX_SOCKET_PATH:
        raise RuntimeError(f"sender broker socket path is {len(os.fsencode(socket_path))} bytes; "
                           f"AF_UNIX allows at most {MAX_SOCKET_PATH}: {socket_path}")
    directory.mkdir(mode=0o755)
    LocalHandoff._sync_dir(directory.parent)
    directory.chmod(0o755)
    token = secrets.token_urlsafe(48)
    token_file = directory / "token"
    fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(token)
        stream.flush()
        os.fsync(stream.fileno())
    LocalHandoff._sync_dir(directory)
    # Beside the broker directory, not in it: that directory is mounted into
    # the sandboxed OpenCode container.
    log_path = directory.with_name(directory.name + ".log")
    with os.fdopen(os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as log:
        process = subprocess.Popen(
            [sys.executable, "-m", "vapula.handoff_broker", "--db", str(runner.path),
             "--id", gate_id, "--socket", str(socket_path), "--token-file", str(token_file)],
            stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            env={**os.environ, "BEADS_SERVER_HOST": server_beads.HOST,
                 "BEADS_SERVER_PORT": str(server_beads.PORT), "BEADS_SERVER_USER": server_beads.USER,
                 "BEADS_ROOT": str(server_beads.STUB_ROOT), "BD_BIN": beads.BD_BIN})
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        probe = socket.socket(socket.AF_UNIX)
        try:
            probe.connect(str(socket_path))
            return process, token
        except OSError:
            if process.poll() is not None:
                break
            time.sleep(.05)
        finally:
            probe.close()
    status = process.poll()
    if status is None:
        process.terminate()
        process.wait(timeout=10)
    what = "did not become ready" if status is None else f"exited with status {status}"
    output = log_path.read_text(errors="replace").strip()[-2000:]
    raise RuntimeError(f"sender broker {what}" + (f":\n{output}" if output else ""))


def _source_branch(client, repo, repo_settings, requested=None):
    """The branch the sender starts from; the publication's pull request targets it too.

    By default this is where fleet work starts, the integration branch, made from the
    default branch when missing (vap-ffw2)."""
    branch = requested or repo_settings["integration_branch"]
    client.ensure_branch(repo, branch)
    return branch


def run(args, *, stop_event=None):
    settings = json.loads(Path(args.handoff_config).read_text())
    cfg = load_config()
    principal_token = Path(args.principal_token_file).read_text().strip()
    principal = cfg.coordination.bearer(principal_token)
    recipient = cfg.coordination.principal(args.receiver_principal)
    if (principal is None or not principal.allows("delegate:offer") or not principal.beads_actor
            or recipient is None or not recipient.allows("delegate:accept") or not recipient.beads_actor):
        raise RuntimeError("sender or recipient principal lacks delegation authority")
    gitea_token = Path(os.environ.get("FLEET_GITEA_TOKEN_FILE")
                        or Path.home() / ".config/agent-fleet/gitea-token").read_text().strip()
    if not os.environ.get("GITEA_URL"):
        raise RuntimeError("GITEA_URL is not set; the install configuration sets it")
    client = gitea.Client(os.environ["GITEA_URL"], gitea_token)
    repo = client.canonical_repo(args.repo)
    if not principal.may_use_repo(repo) or not recipient.may_use_repo(repo) or not client.can_write(repo):
        raise RuntimeError("origin repository is not writable by the configured participants")
    repo_settings = client.settings(repo)
    database = project.beads_database(repo_settings)
    if not database:
        raise RuntimeError("origin repository has no enrolled Beads database")
    branch = _source_branch(client, repo, repo_settings, args.branch)
    store = Store(Path(os.environ.get("VAPULA_DB") or Path.home() / ".local/state/vapula/vapula.db"))
    runner = HandoffRunner(settings["ledger"])
    handoff = LocalHandoff(store, runner, settings["stateRoot"], image=settings["image"],
                           writer_image=settings["writerImage"], plugin_dir=settings["pluginDir"],
                           model_config=settings["modelConfig"], network=settings.get("network", "bridge"))
    server.App(cfg, store, SimpleNamespace(git=client, token=gitea_token), wake=threading.Event(), ui_dir=None,
               can_write=client.can_write, resolve_coord_repo=client.canonical_repo, handoff=handoff)
    broker = worker = None
    session = None
    try:
        issued = _post(args.api_url, "/api/v1/coordination/sessions", headers={
            "Authorization": "Bearer " + principal_token}, json={
            "schemaVersion": 1, "instanceId": args.instance, "runtime": "opencode",
            "repository": repo, "model": {"provider": "managed", "id": "strict-local"}})
        issued.raise_for_status()
        session = issued.json()
        gate_id = "sender-" + session["sessionId"]
        source_root = Path(settings["stateRoot"]).resolve().parent / "vapula-handoff-senders"
        workspace = source_root / session["sessionId"]
        _, starting_sha = recovery.prepare(workspace, client.clone_url(repo), branch, token=gitea_token)
        runner.register(gate_id, database, args.bead, principal.beads_actor,
                        recipient.beads_actor, workspace, settings["writerImage"])
        broker_dir = workspace.parent / (session["sessionId"] + ".broker")
        broker, broker_token = _broker(runner, gate_id, broker_dir)
        worker, opencode_session = asyncio.run(handoff_opencode.start_sender(
            runner, gate_id, workspace, settings["image"], broker_dir, broker_token,
            settings["pluginDir"], settings["modelConfig"],
            network=settings.get("network", "bridge")))
        handoff.bind_sender(session["sessionId"], gate_id, opencode_session,
                            source_branch=branch, starting_sha=starting_sha)
        receipt_path = Path(args.receipt).resolve()
        if receipt_path.is_relative_to(workspace):
            raise RuntimeError("sender receipt must be outside the writable checkout")
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(receipt_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(json.dumps({
            "repository": repo, "beadId": args.bead, "gateId": gate_id,
            "coordinationSessionId": session["sessionId"],
            "coordinationSessionToken": session["sessionToken"],
            "opencodeSessionId": opencode_session, "opencodeEndpoint": worker.endpoint,
            "opencodePassword": worker.password}, indent=2) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        LocalHandoff._sync_dir(receipt_path.parent)
        print(f"strict sender ready; receipt: {receipt_path}", flush=True)
        stop_event = stop_event or threading.Event()
        while not stop_event.wait(cfg.coordination.heartbeat_seconds):
            heartbeat = _post(
                args.api_url, f'/api/v1/coordination/sessions/{session["sessionId"]}/heartbeat',
                headers={"Authorization": "Bearer " + session["sessionToken"]},
                json={"status": "working", "beadId": args.bead})
            heartbeat.raise_for_status()
    finally:
        if session:
            try:
                with httpx.Client(base_url=args.api_url, timeout=3) as http:
                    http.delete(f'/api/v1/coordination/sessions/{session["sessionId"]}',
                                headers={"Authorization": "Bearer " + session["sessionToken"]})
            except httpx.HTTPError:
                pass
        if worker:
            # A normal host shutdown fences admission before terminating OpenCode.
            runner.checkpoint("sender-" + session["sessionId"])
            asyncio.run(worker.stop())
        if broker:
            broker.terminate()
            broker.wait(timeout=10)
        store.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--handoff-config", required=True)
    parser.add_argument("--api-url", required=True)
    parser.add_argument("--principal-token-file", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--bead", required=True)
    parser.add_argument("--receiver-principal", required=True)
    parser.add_argument("--instance", required=True)
    parser.add_argument("--branch")
    parser.add_argument("--receipt", required=True)
    args = parser.parse_args(argv)
    try:
        run(args)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
