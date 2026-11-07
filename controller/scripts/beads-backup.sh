#!/bin/sh
# Nightly copy of every beads database: a Dolt backup under ~/beads-backup,
# plus a push to the database's "gitea" remote. A database without that remote
# gets it added (own ref, refs/dolt/<db>, in one shared repo) unless
# BEADS_BACKUP_GIT_URL is set to empty. SQL goes through the live server,
# which owns ~/beads-server while it runs.
set -u
dolt_bin="${BEADS_DOLT_BIN:-/usr/local/bin/dolt}"
# Both come from the install configuration; unset means no Gitea push.
git_url="${BEADS_BACKUP_GIT_URL-}"
host="${BEADS_SERVER_HOST:-127.0.0.1}"
port="${BEADS_SERVER_PORT:-3307}"
credentials="${BEADS_CREDENTIALS_FILE:-$HOME/.config/beads/credentials}"
# The Forgejo host's sshd drops some of the ~17 back-to-back connections a run
# opens ("kex_exchange_identification: Connection closed by remote host"), so a
# failed push is tried again after a pause before the run counts it (vap-0e4w).
push_tries="${BEADS_BACKUP_PUSH_TRIES:-3}"
push_pause="${BEADS_BACKUP_PUSH_PAUSE:-25}"
DOLT_CLI_PASSWORD="$(awk -v section="[$host:$port]" '
  /^[[:space:]]*\[/ { active = ($0 == section); next }
  active && /^[[:space:]]*password[[:space:]]*=/ {
    sub(/^[^=]*=[[:space:]]*/, ""); sub(/[[:space:]]*$/, ""); print; exit
  }
' "$credentials")" || exit 1
export DOLT_CLI_PASSWORD
mkdir -p "$HOME/beads-backup"
status=0
for dir in "$HOME"/beads-server/*/; do
  [ -d "$dir/.dolt" ] || continue
  db="$(basename "$dir")"
  q() { "$dolt_bin" --host "$host" --port "$port" --user beads --no-tls --use-db "$db" sql -q "$1"; }
  q "CALL dolt_backup('sync-url', 'file://$HOME/beads-backup/$db')" || status=1
  have=0
  if ! remotes="$(q "SELECT name FROM dolt_remotes WHERE name = 'gitea'")"; then
    status=1
    continue
  fi
  if printf '%s\n' "$remotes" | grep -q gitea; then
    have=1
  elif [ -n "$git_url" ]; then
    if q "CALL dolt_remote('add','gitea','$git_url','--ref','refs/dolt/$db')"; then
      have=1
    else
      status=1
    fi
  fi
  if [ "$have" = 1 ]; then
    try=1
    until q "CALL dolt_push('gitea', 'main')"; do
      if [ "$try" -ge "$push_tries" ]; then
        echo "beads-backup: $db: push failed $try times" >&2
        status=1
        break
      fi
      echo "beads-backup: $db: push failed (try $try of $push_tries); retrying in ${push_pause}s" >&2
      try=$((try + 1))
      sleep "$push_pause"
    done
  fi
done
exit "$status"
