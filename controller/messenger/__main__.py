"""python3 -m messenger — the Fleet Messenger service."""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

from fleet import settings as fleet_settings
from messenger import agents, callbacks, capacity, config, engine, gitea, mcp, models, server, tickets, worker_events
from messenger.bd_mirror import BeadsMirror
from messenger.opencode_runtime import OpenCodeRuntime
from messenger.store import Store


def _loop(name, interval, wake, body, clean=str):
    while True:
        try:
            body()
        except Exception as exc:  # noqa: BLE001 - a loop must outlive one bad pass
            print(f"messenger: {name} pass failed ({clean(exc)})", file=sys.stderr)
        if wake is not None:
            wake.wait(interval)
            wake.clear()
        else:
            time.sleep(interval)


def can_write_override(client):
    """FLEET_MESSENGER_SKIP_WRITE_CHECK=1 is TEST-ONLY (Playwright run with a dummy
    Gitea token): it skips the Gitea write-permission check. Off by default."""
    if os.environ.get("FLEET_MESSENGER_SKIP_WRITE_CHECK") == "1":
        print("messenger: WARNING write check disabled (test only)", file=sys.stderr)
        return lambda repo: True
    return client.can_write


def team_workers(store, eng):
    """The team workers whose events the poller reads, as poll_once takes them."""
    # A job that needs you still finishes its live workers (TeamRunner.tick), so their events still count.
    return [(job["id"], eng.worker(attempt), 0, attempt["piece_id"], attempt["role"])
            for job in store.open_team() + store.team_threads_in({"needs-you"})
            for attempt in store.live_attempts(job["id"])
            if attempt["key"] and attempt["runtime"] != "opencode"]


def load_config(settings_path=None, messenger_config=None):
    """messenger.json wrapped in the live fleet settings (created from today's config on first run)."""
    try:
        settings = fleet_settings.current(settings_path, messenger_config=messenger_config)
    except fleet_settings.SettingsError as exc:
        raise SystemExit(f"messenger: no usable fleet settings ({exc})") from None
    cfg = config.load(messenger_config, agent_ids={agent.id for agent in settings.agents})
    return agents.LiveConfig(cfg, settings_path)


def start_worker_listener(routes):
    """Serve the worker-facing paths on FLEET_TEAM_MCP_HOST:FLEET_TEAM_MCP_PORT in a daemon thread.

    Workers are firewalled off the main port (messenger-firewall.sh) and reach
    only this listener. `routes` is read per request, so paths may be added
    once the app exists. A bind failure is logged and Messenger runs on
    without it (None): the owner keeps port 8800, and a restart loop would
    rerun recovery every few seconds. deploy.sh's port check reports it."""
    host = os.environ.get("FLEET_TEAM_MCP_HOST", "172.17.0.1")
    port = int(os.environ.get("FLEET_TEAM_MCP_PORT", "8801"))
    try:
        httpd = server.worker_server(host, port, routes)
    except OSError as exc:
        print(f"messenger: ERROR cannot listen for workers on {host}:{port} ({exc}); "
              "running without the worker listener", file=sys.stderr)
        return None
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def stop_worker_listener(httpd):
    if httpd is not None:
        httpd.shutdown()
        httpd.server_close()


def main():
    cfg = load_config()
    token_file = Path(os.environ.get("FLEET_GITEA_TOKEN_FILE")
                      or Path.home() / ".config/agent-fleet/gitea-token")
    token = token_file.read_text().strip()
    store = Store(Path(os.environ.get("FLEET_MESSENGER_DB")
                       or Path.home() / ".local/state/fleet-messenger/messenger.db"))
    gitea_url = os.environ.get("GITEA_URL", "https://gitea.example")
    client = gitea.Client(gitea_url, token)
    wake = threading.Event()
    opencode_runtime = OpenCodeRuntime(store, wake=wake)
    workers = None
    try:
        # Bound before recovery, so a busy port costs only this listener. A token is accepted only
        # while its attempt is unfinished, its worker's session has not ended and its job is open,
        # so serving /team-mcp before recovery settles attempts is safe.
        workers = start_worker_listener({mcp.TEAM_PATH: mcp.TeamServer(store, cfg).route})
        run(cfg, token, store, gitea_url, client, wake, opencode_runtime)
    finally:
        stop_worker_listener(workers)
        opencode_runtime.close()


def run(cfg, token, store, gitea_url, client, wake, opencode_runtime):
    """Recover, start the loops, and serve the owner's port until it stops."""
    mirror = BeadsMirror(Path(os.environ.get("FLEET_MESSENGER_BEADS_DIR")
                              or Path.home() / "agent-fleet/beads/messenger"),
                         bd_bin=os.environ.get("BD_BIN", "bd"))
    eng = engine.Engine(store, cfg, client, capacity.Capacity(threshold=cfg.usage_threshold),
                        workspace_root=Path(os.environ["FLEET_WORKSPACE_ROOT"]), token=token, wake=wake,
                        mirror=mirror, beads=True, opencode_runtime=opencode_runtime, background_verify=True)
    eng.recover()
    eng.reap_orphans()

    def poll():
        live = tickets.sync(store, token)
        series_by_thread = {}
        for thread in store.open_direct():
            attempt = store.current_attempt(thread["id"])
            if (thread["state"] in {"planning", "running"} and attempt and attempt["key"]
                    and attempt["runtime"] != "opencode"):
                live.append((thread["id"], eng.worker(attempt), attempt["bead_seq"]))
                series_by_thread[thread["id"]] = attempt["series"]
        live += team_workers(store, eng)
        worker_events.poll_once(store, live, series_by_thread=series_by_thread,
                                on_error=lambda tid, worker, error:
                                tickets.settle_if_dead(store, tid, worker, error),
                                on_success=tickets.poll_succeeded)

    last_reap = [time.monotonic()]

    def run_engine():
        eng.tick()
        if time.monotonic() - last_reap[0] > 60:
            eng.reap_orphans()
            tickets.prune()
            last_reap[0] = time.monotonic()

    threading.Thread(target=_loop, args=("engine", 5, wake, run_engine, eng._clean), daemon=True).start()
    threading.Thread(target=_loop, args=("poller", 2, None, poll, eng._clean), daemon=True).start()
    # Job callbacks on their own loop: a slow receiver never delays the engine.
    deliverer = callbacks.Deliverer(store, cfg, gitea_url=gitea_url)
    threading.Thread(target=_loop, args=("callbacks", 5, None, deliverer.run_once, eng._clean), daemon=True).start()
    app = server.App(cfg, store, eng, wake=wake, ui_dir=os.environ.get("FLEET_MESSENGER_UI"),
                     can_write=can_write_override(client), gitea_url=gitea_url,
                     model_list=models.ModelList())
    server.serve(app, os.environ.get("FLEET_MESSENGER_HOST", "0.0.0.0"),
                 int(os.environ.get("FLEET_MESSENGER_PORT", "8800")))


if __name__ == "__main__":
    main()
