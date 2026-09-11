#!/bin/sh
# Prepare the Agent Canvas container for Python work on the Gitea testbed.
#
# The image ships Python 3.13 and git but no pytest and no git identity, and the
# agent cannot commit without one. Everything here lives in the container's own
# filesystem, not in a mounted volume, so it is LOST whenever the container is
# recreated (`docker compose up --force-recreate`, an image bump). Re-run it
# after any of those.
#
#   sh agent-sandbox-setup.sh            # against the devhost container
set -eu

CONTAINER=${CONTAINER:-openhands-agent-canvas}

docker exec "$CONTAINER" sh -lc '
  pip install --quiet --break-system-packages pytest 2>/dev/null || pip install --quiet pytest
  git config --global user.name  "openhands-bot"
  git config --global user.email "openhands-bot@devhost.local"
  git config --global init.defaultBranch main
  # The agent works in throwaway clones; let it commit without extra prompting.
  git config --global advice.detachedHead false
'
docker exec "$CONTAINER" sh -lc 'python3 -c "import pytest;print(\"pytest\", pytest.__version__)"; git config --global user.name'
