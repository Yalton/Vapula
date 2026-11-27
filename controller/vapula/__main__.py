"""python3 -m vapula — the Vapula service."""

from __future__ import annotations

import os
import json
import sys
import threading
import time
from pathlib import Path

from fleet import isolation as fleet_isolation
from fleet import settings as fleet_settings
from vapula import (agents, callbacks, capacity, config, container_exits, engine, gitea, mcp, models,
                    orchestrator_reports, scan_trigger, server, tickets, worker_events)
from vapula.bd_mirror import BeadsMirror
from vapula.opencode_runtime import OpenCodeRuntime
from vapula.handoff_runner import HandoffRunner
from vapula.handoff_service import LocalHandoff
from vapula.http_errors import is_storage_full
from vapula.store import Store

STORAGE_FULL_BACKOFF_SECONDS = 30.0
STORAGE_FULL_LOG_INTERVAL = 60.0


def _loop(name, interval, wake, body, clean=str):
    storage_full_since = None
    last_storage_log = 0.0
    suppressed = 0
    while True:
        wait_for = interval
        try:
            body()
            if storage_full_since is not None:
                extra = f" (suppressed {suppressed} errors)" if suppressed else ""
                print(f"vapula: {name} loop recovered after storage-full outage{extra}", file=sys.stderr)
                storage_full_since = None
                last_storage_log = 0.0
                suppressed = 0
        except Exception as exc:  # noqa: BLE001 - a loop must outlive one bad pass
            if is_storage_full(exc):
                now_mono = time.monotonic()
                if storage_full_since is None:
                    storage_full_since = now_mono
                if last_storage_log == 0.0 or now_mono - last_storage_log >= STORAGE_FULL_LOG_INTERVAL:
                    extra = f" (+{suppressed} suppressed)" if suppressed else ""
                    print(f"vapula: {name} pass paused (storage full: {clean(exc)}){extra}", file=sys.stderr)
                    last_storage_log = now_mono
                    suppressed = 0
                else:
                    suppressed += 1
                wait_for = max(interval, STORAGE_FULL_BACKOFF_SECONDS)
            else:
                print(f"vapula: {name} pass failed ({clean(exc)})", file=sys.stderr)
        if wake is not None:
            wake.wait(wait_for)
            wake.clear()
        else:
            time.sleep(wait_for)


def can_write_override(client):
    """VAPULA_SKIP_WRITE_CHECK=1 is TEST-ONLY (Playwright run with a dummy
    Gitea token): it skips the Gitea write-permission check. Off by default."""
    if os.environ.get("VAPULA_SKIP_WRITE_CHECK") == "1":
        print("vapula: WARNING write check disabled (test only)", file=sys.stderr)
        return lambda repo: True
    return client.can_write


def team_workers(store, eng):
    """The team workers whose events the poller reads, as poll_once takes them."""
    # A job that needs you still finishes its live workers (TeamRunner.tick), so their events still count.
    return [(job["id"], eng.worker(attempt), 0, attempt["piece_id"], attempt["role"])
            for job in store.open_team() + store.team_threads_in({"needs-you"})
            for attempt in store.live_attempts(job["id"])
            if attempt["key"] and attempt["runtime"] != "opencode"]


def load_config(settings_path=None, vapula_config=None):
    """config.json wrapped in the live fleet settings (created from today's config on first run)."""
    try:
        settings = fleet_settings.current(settings_path, vapula_config=vapula_config)
    except fleet_settings.SettingsError as exc:
        raise SystemExit(f"vapula: no usable fleet settings ({exc})") from None
    cfg = config.load(vapula_config, agent_ids={agent.id for agent in settings.agents})
    return agents.LiveConfig(cfg, settings_path)


def start_worker_listener(routes):
    """Serve the worker-facing paths on FLEET_TEAM_MCP_HOST:FLEET_TEAM_MCP_PORT in a daemon thread.

    Workers are firewalled off the main port (vapula-firewall.sh) and reach
    only this listener. `routes` is read per request, so paths may be added
    once the app exists. A bind failure is logged and Vapula runs on
    without it (None): the owner keeps port 8800, and a restart loop would
    rerun recovery every few seconds. deploy.sh's port check reports it."""
    host = os.environ.get("FLEET_TEAM_MCP_HOST", "172.17.0.1")
    port = int(os.environ.get("FLEET_TEAM_MCP_PORT", "8801"))
    try:
        httpd = server.worker_server(host, port, routes)
    except OSError as exc:
        print(f"vapula: ERROR cannot listen for workers on {host}:{port} ({exc}); "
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
    store = Store(Path(os.environ.get("VAPULA_DB")
                       or Path.home() / ".local/state/vapula/vapula.db"),
                  compute=cfg.compute.enabled)  # the compute tables exist only when it is on
    gitea_url = os.environ.get("GITEA_URL", "")
    if not gitea_url:
        raise SystemExit("GITEA_URL is not set; the install configuration "
                         "(~/.config/agent-fleet/install.env, written by deploy.sh) sets it")
    client = gitea.Client(gitea_url, token)
    wake = threading.Event()
    opencode_runtime = OpenCodeRuntime(store, wake=wake)
    workers = None
    try:
        # Bound before recovery, so a busy port costs only this listener. A token is accepted only
        # while its attempt is unfinished, its worker's session has not ended and its job is open,
        # so serving /team-mcp before recovery settles attempts is safe.
        worker_routes = {mcp.TEAM_PATH: mcp.TeamServer(store, cfg).route}
        workers = start_worker_listener(worker_routes)
        run(cfg, token, store, gitea_url, client, wake, opencode_runtime, worker_routes=worker_routes)
    finally:
        stop_worker_listener(workers)
        opencode_runtime.close()


def run(cfg, token, store, gitea_url, client, wake, opencode_runtime, *, worker_routes=None):
    """Recover, start the loops, and serve the owner's port until it stops."""
    mirror = BeadsMirror(Path(os.environ.get("VAPULA_BEADS_DIR")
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
    last_prune = [None]  # the first sweep runs at the first pass after a start
    last_disk_check = [None]

    def _check_and_prune_disk(force_pressure=False):
        if last_prune[0] is None or time.monotonic() - last_prune[0] > 3600:
            pruned = eng.prune_workspaces()
            for thread_id in pruned:
                print(f"vapula: removed old checkouts of {thread_id}", file=sys.stderr)
            for thread_id in eng.prune_workspaces_under_pressure():
                print(f"vapula: removed old checkouts of {thread_id} (disk pressure)", file=sys.stderr)
            eng.check_workspace_disk()
            last_disk_check[0] = time.monotonic()
            # A full pass may have left a backlog: sweep again in a minute rather than an hour.
            last_prune[0] = time.monotonic() - (3600 - 60 if len(pruned) >= engine.PRUNE_PER_PASS else 0)
        elif force_pressure or last_disk_check[0] is None or time.monotonic() - last_disk_check[0] > 600:
            for thread_id in eng.prune_workspaces_under_pressure():
                print(f"vapula: removed old checkouts of {thread_id} (disk pressure)", file=sys.stderr)
            eng.check_workspace_disk()
            last_disk_check[0] = time.monotonic()

    def run_engine():
        # Run disk checks/pruning BEFORE eng.tick() so a full disk cannot block emergency pruning.
        _check_and_prune_disk()
        try:
            eng.tick()
        except Exception as exc:
            if is_storage_full(exc):
                _check_and_prune_disk(force_pressure=True)
            raise
        if time.monotonic() - last_reap[0] > 60:
            eng.reap_orphans()
            tickets.prune()
            for thread_id in eng.prune_intermediate_workspaces():
                print(f"vapula: pruned intermediate checkouts of {thread_id}", file=sys.stderr)
            last_reap[0] = time.monotonic()

    threading.Thread(target=_loop, args=("engine", 5, wake, run_engine, eng._clean), daemon=True).start()
    threading.Thread(target=_loop, args=("poller", 2, None, poll, eng._clean), daemon=True).start()
    # Tell asking sessions that the owner answered their questions (vap-zm2c), expire questions left
    # unanswered a day and delete finished ones a day later (vap-lb7i). On its own loop so a failing
    # engine pass cannot hold a notice back; the due time is stored, so a restart loses none.
    threading.Thread(target=_loop, args=("approvals", 5, None,
                                         lambda: store.approval_sweep(time.time()), eng._clean),
                     daemon=True).start()
    # Job callbacks on their own loop: a slow receiver never delays the engine.
    deliverer = callbacks.Deliverer(store, cfg, gitea_url=gitea_url)
    threading.Thread(target=_loop, args=("callbacks", 5, None, deliverer.run_once, eng._clean), daemon=True).start()
    # Orchestrator Inbox reporting: surface blocked handoff work as questions, act on owner answers,
    # record finished work, and flush short digests on cadence (vap-hca3).
    reporter_loop = orchestrator_reports.OrchestratorReportLoop(store, eng, cfg, gitea_url=gitea_url)
    threading.Thread(target=_loop, args=("orchestrator-reports", 5, None, reporter_loop.run_once, eng._clean),
                     daemon=True).start()
    handoff = None
    handoff_file = os.environ.get("VAPULA_HANDOFF_CONFIG")
    if handoff_file:
        handoff_settings = json.loads(Path(handoff_file).read_text())
        handoff = LocalHandoff(
            store, HandoffRunner(handoff_settings["ledger"]), handoff_settings["stateRoot"],
            image=handoff_settings["image"], writer_image=handoff_settings["writerImage"],
            plugin_dir=handoff_settings["pluginDir"], model_config=handoff_settings["modelConfig"],
            network=handoff_settings.get("network", "bridge"))
    trigger = scan_trigger.ScanTrigger()
    # A finished worker's next step is a scan's: start one when it exits (vap-emhw.2).
    threading.Thread(target=container_exits.watch, args=(trigger,), name="vapula-worker-exits",
                     daemon=True).start()
    app = server.App(cfg, store, eng, wake=wake, ui_dir=os.environ.get("VAPULA_UI"),
                     scan_trigger=trigger,
                     can_write=can_write_override(client), gitea_url=gitea_url,
                     model_list=models.ModelList(), resolve_coord_repo=client.canonical_repo,
                     handoff=handoff, exposure=os.environ.get("VAPULA_EXPOSURE", "local"),
                     public_origin=os.environ.get("VAPULA_PUBLIC_ORIGIN", ""),
                     operator_config_path=config.default_path(),
                     operator_install_path=(os.environ.get("VAPULA_INSTALL_ENV") or
                                            Path.home() / ".config/agent-fleet/install.env"),
                     operator_token_paths={"fleet": Path.home() / ".config/agent-fleet/gitea-token",
                                           "vapula": Path(os.environ.get("FLEET_GITEA_TOKEN_FILE") or
                                                          Path.home() / ".config/vapula/gitea-token")},
                     browser_bind_host=os.environ.get("VAPULA_HOST", "127.0.0.1"))
    fleet_isolation.set_pool_verifier(app.compute_router.verify_snapshot)
    if worker_routes is not None and cfg.compute.enabled:
        from vapula import compute
        worker_routes[compute.PREFIX + "/"] = compute.WorkerComputeRoute(app, eng.worker_compute_tokens)
    if handoff is not None:
        threading.Thread(target=_loop, args=("handoff", 2, wake, handoff.tick), daemon=True).start()
    server.serve(app, os.environ.get("VAPULA_HOST", "127.0.0.1"),
                 int(os.environ.get("VAPULA_PORT", "8800")))


if __name__ == "__main__":
    main()
