#!/usr/bin/env bash
# Move the worker checkouts (FLEET_WORKSPACE_ROOT) from ~/openhands/projects,
# their place before the rename, to ~/vapula/projects once, and leave a
# symlink at the old path. Nothing is ever deleted.
#
# The symlink is what keeps an existing install working: Vapula's job store,
# the scanner's beads and every git worktree record checkouts by their old
# absolute path, and a stopped worker container restarts with its old bind
# mount source. All of those resolve through the link. A running container
# keeps its mount: a rename does not change what a bind mount refers to.
#
# Runs before the new units are installed, so no service is pointed at the new
# path before the move. It holds the scanner's lock so no scan creates a
# checkout mid-move; Vapula, still running the old path, only ever sees the
# directory under one of its two names.
set -euo pipefail

old="$HOME/openhands/projects"
new="$HOME/vapula/projects"

if [ -L "$old" ] || [ ! -e "$old" ]; then
  # Already moved, or never there (a host installed after the rename).
  echo "workspaces: ${new}"
  exit 0
fi
if [ ! -d "$old" ]; then
  echo "WARNING: workspaces: ${old} is not a directory; left it, and workers use ${new}" >&2
  exit 0
fi
# An empty new directory is one bootstrap made before this move ran.
if [ -d "$new" ] && [ ! -L "$new" ] && [ -z "$(ls -A "$new")" ]; then
  rmdir "$new"
fi
if [ -e "$new" ] || [ -L "$new" ]; then
  echo "WARNING: workspaces: both ${old} and ${new} exist; left both as they are." \
    "Workers now use ${new}; checkouts in ${old} stay reachable by their full path." \
    "Merge them by hand, then replace ${old} with a symlink to ${new}." >&2
  exit 0
fi

state="${FLEET_STATE_DIR:-$HOME/.local/state/agent-fleet}"
mkdir -p "$state" "$(dirname "$new")"
exec 9>>"$state/scanner.lock"
if ! flock -w "${WORKSPACE_MIGRATE_LOCK_SECONDS:-900}" 9; then
  echo "workspaces: a scan still holds ${state}/scanner.lock; nothing moved" >&2
  exit 1
fi
# The link is made first under a temporary name, so the old path is missing
# only between two renames.
link="$(dirname "$old")/.projects.moving"
rm -f "$link"
ln -s "$new" "$link"
if ! mv -T "$old" "$new"; then
  rm -f "$link"
  echo "workspaces: could not move ${old} to ${new}; nothing moved" >&2
  exit 1
fi
if ! mv -T "$link" "$old"; then
  echo "workspaces: moved ${old} to ${new}, but something recreated ${old} before its" \
    "symlink went in; both now exist. ${link} points at ${new}." >&2
  exit 1
fi
echo "workspaces: moved ${old} to ${new}; ${old} links there"
