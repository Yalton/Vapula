"""Entry point for fleet-catalog.service: python3 -m catalog.service"""

from __future__ import annotations

import os
from pathlib import Path

from catalog import server

CONFIG = Path.home() / ".config" / "agent-fleet"


def token_file() -> Path:
    """The owner's read:repository token, or the scanner bot's until one is installed.

    The owner's token reads every repository the owner has, new ones included;
    the bot's reads only those it was granted (docs/runbook.md).
    """
    configured = os.environ.get("FLEET_CATALOG_TOKEN_FILE")
    if configured:
        return Path(configured)
    owner = CONFIG / "catalog-token"
    return owner if owner.is_file() else CONFIG / "gitea-token"


def owners() -> list[str]:
    return [o for o in os.environ.get("FLEET_CATALOG_OWNERS", "").replace(",", " ").split() if o]


def main() -> None:
    host, _, port = os.environ.get("FLEET_CATALOG_LISTEN", "172.17.0.1:8792").rpartition(":")
    gitea = os.environ.get("GITEA_URL", "")
    if not gitea or not owners():
        raise SystemExit("GITEA_URL and FLEET_CATALOG_OWNERS must be set; the install configuration "
                         "(~/.config/agent-fleet/install.env, written by deploy.sh) sets them")
    source = token_file()
    upstream = server.Upstream(gitea, source.read_text().strip())
    served = owners()
    httpd = server.serve((host, int(port)), server.make_handler(upstream, served,
                                                                log=lambda line: print(line, flush=True)))
    print(f"fleet-catalog listening on {host}:{port}, gitea {gitea}, token {source.name}, "
          f"owners {', '.join(served) or 'all'}", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
