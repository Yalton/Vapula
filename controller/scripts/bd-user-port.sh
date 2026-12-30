#!/bin/sh
# bd-user-port.sh PORT: set `dolt.port` in this account's own bd config
# (${XDG_CONFIG_HOME:-~/.config}/bd/config.yaml). bd 1.4 needs the shared beads
# server's port there or in each workspace; bd 1.3 accepts it. bd writes other
# keys into the file, so every other line is kept. A second run changes nothing.
set -eu
port="${1:-}"
case "$port" in ''|*[!0-9]*) echo "bd-user-port: not a port: '$port'" >&2; exit 2 ;; esac
file="${XDG_CONFIG_HOME:-$HOME/.config}/bd/config.yaml"
line="dolt.port: $port"
if [ -f "$file" ] && grep -qxF "$line" "$file"; then exit 0; fi
umask 077
mkdir -p "$(dirname "$file")"
next="$(mktemp "$file.XXXXXX")"
trap 'rm -f "$next"' EXIT
if [ -f "$file" ]; then
  awk -v line="$line" '
    /^["\047]?dolt\.port["\047]?[ \t]*:/ { if (!done) print line; done = 1; next }
    { print }
    END { if (!done) print line }' "$file" > "$next"
else
  printf '%s\n' "$line" > "$next"
fi
mv -f "$next" "$file"
trap - EXIT
echo "bd: set $line in $file"
