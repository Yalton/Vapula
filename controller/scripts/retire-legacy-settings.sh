#!/usr/bin/env bash
# Retire the settings file the old Python controller left on the host
# (vap-mozx). Nothing reads ~/.config/agent-fleet/fleet-settings.json any more:
# vapulad reads settings.json in its state directory. A stale copy that looks
# real misleads whoever edits it, so once vapulad's own settings.json exists
# the old file and its .last-good copy are renamed to *.retired-<date>. They are
# kept, never deleted; other backups (.bak) are left alone. A second run finds
# nothing to rename and prints nothing.
#
# Usage: retire-legacy-settings.sh [DATE]   (DATE defaults to today, UTC)
# The state directory is VAPULA_STATE_DIR from the environment, else from
# ~/.config/agent-fleet/vapulad-go.env, else ~/agent-fleet/go-state, the
# same default vapula.service uses.
set -euo pipefail

day="${1:-$(date -u +%Y-%m-%d)}"
legacy_dir="$HOME/.config/agent-fleet"
state_dir="${VAPULA_STATE_DIR:-}"
if [ -z "$state_dir" ] && [ -f "$legacy_dir/vapulad-go.env" ]; then
  state_dir="$(awk -F= '$1 == "VAPULA_STATE_DIR" { sub(/^[^=]*=/, ""); gsub(/^["'\'']|["'\'']$/, ""); print; exit }' \
    "$legacy_dir/vapulad-go.env")"
fi
state_dir="${state_dir:-$HOME/agent-fleet/go-state}"

[ -f "$state_dir/settings.json" ] || exit 0
for name in fleet-settings.json fleet-settings.json.last-good; do
  old="$legacy_dir/$name"
  [ -f "$old" ] || continue
  new="$old.retired-$day"
  if [ -e "$new" ]; then
    echo "legacy settings: $old kept; $new already exists" >&2
    continue
  fi
  mv -- "$old" "$new"
  echo "legacy settings: renamed $old to $new (vapulad reads $state_dir/settings.json)"
done
