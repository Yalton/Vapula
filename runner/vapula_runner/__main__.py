"""The runner daemon: `python -m vapula_runner --config /etc/vapula-runner/config.json`.

It serves the data port (server.py) on the one address the configuration
names until it is told to stop. With a controller configured (controller_url
and runner_token) it also registers there, heartbeats and reports each run's
result (control.py); without one it stands alone and calls nobody. Either way
the sweeper (sweep.py) removes, now and every few minutes, the containers and
run directories of this work root that no live run owns: what a crash left.
The pruner (prune.py) deletes, now and every hour, the warm slots nobody has
used for two weeks.
On SIGTERM or SIGINT it stops listening, sweeping and pruning, cancels every run, waits
for each to remove its container and directory, and then reports their
results if the controller answers within a few seconds.
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading

from .control import Control, data_url
from .prune import Pruner
from .server import ConfigError, DataServer, load_config
from .sweep import Sweeper

log = logging.getLogger("vapula_runner")
UPDATED = 75    # exit status after a self-update: not 0, so systemd's Restart=on-failure starts the new code


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m vapula_runner", description="The Vapula compute runner.")
    parser.add_argument("--config", required=True, help="the configuration file (JSON, readable by its owner only)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(message)s")
    try:
        config = load_config(args.config)
        server = DataServer(config)
    except (ConfigError, OSError) as error:
        print(f"vapula-runner: {error}", file=sys.stderr)
        return 2

    def stop(number, frame) -> None:
        # shutdown() waits for serve_forever(), which runs in this thread.
        threading.Thread(target=server.shutdown, daemon=True).start()

    updated = threading.Event()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    host, port = server.server_address[:2]
    log.info("listening on %s port %s, work root %s, %d images allowed",
             host, port, server.service.work_root, len(config.images))
    control = None
    if config.controller_url:
        # The address is logged, the token never: it is not on the command line either.
        control = Control(config, server.service, data_url(server.server_address))
        # A newer runner installed (update.py): stop as on SIGTERM, with a status systemd restarts.
        control.on_updated = lambda: (updated.set(), stop(None, None))
        control.start()
        log.info("controller %s: registering as a pool host with data port %s", config.controller_url,
                 control.address)
    else:
        log.info("no controller configured: standing alone")
    # Before any run is admitted (the port is bound, and nothing is read from it until
    # serve_forever below): what a runner that died left of its slots, and where Docker keeps them.
    server.service.slots.recover()
    server.service.find_docker_root()
    # In a thread of its own: a Docker that hangs holds up neither the data port nor the stop.
    sweeper = Sweeper(server.service, on_lost=control.run_lost if control is not None else None)
    sweeper.start()
    pruner = Pruner(server.service)
    server.service.disk_short = pruner.ask
    if control is not None:
        control.on_prune = lambda all_volumes: pruner.prune_now(all_volumes=all_volumes)
    pruner.start()
    try:
        server.serve_forever()
    finally:
        sweeper.close()         # before the runs are cancelled: their own clean-up takes them
        pruner.close()          # ... and no slot is deleted while they release theirs
        server.close()          # every run is cancelled and cleaned up, and its result noted
        if control is not None:
            control.close()     # ... and reported, if the controller answers in time
        log.info("stopped")
    return UPDATED if updated.is_set() else 0


if __name__ == "__main__":
    sys.exit(main())
