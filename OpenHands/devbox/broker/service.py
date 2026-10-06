"""Entry point for fleet-broker.service: python3 -m broker.service"""

from __future__ import annotations

import os
import threading
from pathlib import Path

from broker import admin, proxy
from broker.credentials import CredentialStore
from broker.grants import GrantTable


def main() -> None:
    home = Path(os.environ.get("FLEET_BROKER_HOME", str(Path.home() / "agent-fleet" / "broker")))
    host, _, port = os.environ.get("FLEET_BROKER_LISTEN", "172.17.0.1:8790").rpartition(":")
    upstream = os.environ.get("FLEET_BROKER_UPSTREAM", "http://172.17.0.1:8787")
    for directory in (home, home / "credentials", home / "credentials" / "claude",
                      home / "credentials" / "codex", home / "usage"):
        directory.mkdir(parents=True, exist_ok=True)
        directory.chmod(0o700)
    grants = GrantTable(home / "usage")
    credentials = CredentialStore(home / "credentials")
    control = admin.serve(home / "admin.sock", grants, credentials, upstream)
    threading.Thread(target=control.serve_forever, daemon=True).start()
    server = proxy.serve((host, int(port)), proxy.make_handler(grants, credentials, upstream,
                                                              log=lambda line: print(line, flush=True)))
    print(f"fleet-broker listening on {host}:{port}, upstream {upstream}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
