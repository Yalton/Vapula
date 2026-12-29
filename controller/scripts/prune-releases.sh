#!/usr/bin/env bash
# Run on the Vapula host by deploy-go.sh after it flips ~/agent-fleet/current:
# removes old release directories from ~/agent-fleet/releases. Each holds a
# full set of binaries (about 80 MB), and every deploy that rebuilds vapulad
# adds one, so without a limit they fill the disk.
#
# Usage: prune-releases.sh KEEP
# Keeps the KEEP newest releases and always the one current points at. Only
# directories named like a release (12 hex characters) are touched.
set -euo pipefail

keep="${1:-}"
case "$keep" in
  ''|*[!0-9]*|0) echo "prune-releases: KEEP must be a whole number of 1 or more" >&2; exit 2 ;;
esac

releases="$HOME/agent-fleet/releases"
[ -d "$releases" ] || exit 0
live="$(basename "$(readlink -f "$HOME/agent-fleet/current" 2>/dev/null || true)")"

removed=0
# Newest first by modification time; the first KEEP stay.
while IFS= read -r name; do
  [ "$name" = "$live" ] && continue
  rm -rf -- "${releases:?}/$name"
  removed=$((removed + 1))
done < <(ls -1t "$releases" | grep -E '^[0-9a-f]{12}$' | tail -n +"$((keep + 1))")

if [ "$removed" -gt 0 ]; then
  echo "removed ${removed} old release(s); $(ls -1 "$releases" | wc -l) kept"
fi
