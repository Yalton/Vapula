"""The runner daemon: `python -m vapula_runner --config /etc/vapula-runner/config.json`.

It serves the data port (server.py) on the one address the configuration
names until it is told to stop. On SIGTERM or SIGINT it stops listening,
cancels every run and waits for each to remove its container and directory.
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading

from .server import ConfigError, DataServer, load_config

log = logging.getLogger("vapula_runner")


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

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    host, port = server.server_address[:2]
    log.info("listening on %s port %s, work root %s, %d images allowed",
             host, port, server.service.work_root, len(config.images))
    try:
        server.serve_forever()
    finally:
        server.close()
        log.info("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
