#!/usr/bin/env bash
# Create the scanner's Beads database (FLEET_BEADS_DIR in the scan and watchdog
# units) once; every later deploy leaves it alone.
#
# A host that ran the fleet under OpenHands copies that database, and the
# ~/.openhands original stays unchanged for rollback. Any other host, a first
# install included, gets an empty one: the queue is projected from Gitea, so
# the scanner fills it on its first pass. The prefix and the git boundary
# match what devhost's existing database was created with.
set -euo pipefail

dir="$HOME/agent-fleet/beads/fleet"
legacy="$HOME/.openhands/beads/fleet"
bd="${BD_BIN:-$HOME/.local/bin/bd}"

if [ -d "$dir/.beads" ]; then
  echo "fleet beads: present"
  exit 0
fi
mkdir -p "$dir"
if [ -d "$legacy/.beads" ]; then
  # The legacy copy belongs to the OpenHands account, hence sudo.
  sudo cp -a "$legacy/." "$dir/"
  sudo chown -R "$(id -u):$(id -g)" "$dir"
  echo "fleet beads: copied from ${legacy}"
else
  # bd finds its workspace through git; an ancestor's repository must not
  # capture this one.
  [ -e "$dir/.git" ] || git init -q "$dir"
  (cd "$dir" && "$bd" init --prefix fleet --non-interactive --stealth --skip-agents --skip-hooks --quiet)
  echo "fleet beads: created"
fi
