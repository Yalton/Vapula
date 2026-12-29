#!/usr/bin/env bash
# The vapulad-catalog.env deploy.sh writes for the workers' forge catalog
# (vap-y6sk): catalog-env.sh OWNERS LISTEN BRIDGE_ADDR, the first two as read
# from the install configuration, the last the host's docker0 address.
# Prints the file's lines, or nothing when the catalog is to be off, and
# says why on stderr. Always exits 0: the catalog is optional,
# so a bad value never stops a deploy.
#
# The catalog has no login, so LISTEN must be a literal loopback IP or the
# bridge's own address, never a LAN address, a wildcard or a host name.
# vapulad applies the same rule (config.CheckCatalogListen, onTheBridge).
set -u

# clean drops a trailing " # comment", surrounding blanks and quotes.
clean() {
  printf '%s' "$1" | sed -e 's/[[:space:]]#.*$//' -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' \
    -e 's/^["'\'']//' -e 's/["'\'']$//'
}

owners="$(clean "${1:-}" | tr -s ', ' ',,' | sed -e 's/^,//' -e 's/,$//')"
listen="$(clean "${2:-}")"
bridge="${3:-}"

off() {
  echo "warning: catalog off: $*" >&2
  exit 0
}

# listen_ok accepts 127.x.x.x, [::1] or the bridge's address, with a port.
listen_ok() {
  local host port a b c d
  case "$1" in
    "[::1]:"*) port="${1#\[::1\]:}" ;;
    *:*) host="${1%:*}"; port="${1##*:}"
      IFS=. read -r a b c d <<EOF
$host
EOF
      for octet in "$a" "$b" "$c" "$d"; do
        case "$octet" in ''|*[!0-9]*) return 1 ;; esac
        [ "$octet" -le 255 ] || return 1
      done
      [ "$host" = "$a.$b.$c.$d" ] || return 1
      [ "$a" = 127 ] || { [ -n "$bridge" ] && [ "$host" = "$bridge" ]; } || return 1 ;;
    *) return 1 ;;
  esac
  case "$port" in ''|*[!0-9]*) return 1 ;; esac
  [ "$port" -ge 1 ] && [ "$port" -le 65535 ]
}

if [ "$listen" = off ]; then
  echo "catalog: off (VAPULA_CATALOG_LISTEN=off)" >&2
  exit 0
fi
[ -n "$owners" ] || off "no FLEET_CATALOG_OWNERS"
[ -n "$listen" ] || off "no VAPULA_CATALOG_LISTEN and no docker0 address"
case "$owners" in
  *[!A-Za-z0-9_.,-]*) off "FLEET_CATALOG_OWNERS has an unexpected character" ;;
esac
listen_ok "$listen" || off "VAPULA_CATALOG_LISTEN ${listen} is not a loopback address or docker0's (${bridge:-none}) with a port; the catalog has no login"
printf 'VAPULA_CATALOG_LISTEN=%s\nVAPULA_CATALOG_OWNERS=%s\n' "$listen" "$owners"
