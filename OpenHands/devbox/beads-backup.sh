#!/bin/sh
# Nightly copy of every beads database: a Dolt backup under ~/beads-backup,
# plus a push to the database's "gitea" remote when one is configured. SQL
# goes through the live server, which owns ~/beads-server while it runs.
set -u
host="${BEADS_SERVER_HOST:-192.168.1.154}"
DOLT_CLI_PASSWORD="$(sed -n 's/^password *= *//p' "$HOME/.config/beads/credentials" | head -n 1)"
export DOLT_CLI_PASSWORD
mkdir -p "$HOME/beads-backup"
status=0
for dir in "$HOME"/beads-server/*/; do
  [ -d "$dir/.dolt" ] || continue
  db="$(basename "$dir")"
  q() { /usr/local/bin/dolt --host "$host" --port 3307 --user beads --no-tls --use-db "$db" sql -q "$1"; }
  q "CALL dolt_backup('sync-url', 'file://$HOME/beads-backup/$db')" || status=1
  if q "SELECT name FROM dolt_remotes WHERE name = 'gitea'" | grep -q gitea; then
    q "CALL dolt_push('gitea', 'main')" || status=1
  fi
done
exit "$status"
