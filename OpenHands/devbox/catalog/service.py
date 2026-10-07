"""Entry point for fleet-catalog.service: python3 -m catalog.service"""

from __future__ import annotations

import os
from pathlib import Path

from catalog import server


def main() -> None:
    host, _, port = os.environ.get("FLEET_CATALOG_LISTEN", "172.17.0.1:8792").rpartition(":")
    gitea = os.environ.get("GITEA_URL", "https://gitea.example")
    token_file = Path(os.environ.get("FLEET_CATALOG_TOKEN_FILE",
                                     str(Path.home() / ".config" / "agent-fleet" / "gitea-token")))
    upstream = server.Upstream(gitea, token_file.read_text().strip())
    httpd = server.serve((host, int(port)), server.make_handler(upstream, log=lambda line: print(line, flush=True)))
    print(f"fleet-catalog listening on {host}:{port}, gitea {gitea}", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
