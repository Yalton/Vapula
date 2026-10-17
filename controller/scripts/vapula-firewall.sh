#!/bin/sh
# Keep fleet workers off Vapula's main port 8800 (vap-ggvs.15): the owner's
# UI, thread routes, job API and /mcp. Workers get their own listener on
# 172.17.0.1:8801, which in turn only the fleet-workers bridge may reach.
#
# A worker reaches any of the host's own addresses (docker0, its bridge
# gateway, the LAN address) through its bridge, so the traffic is INPUT
# arriving on that bridge -- DOCKER-USER sits on FORWARD and never sees it.
# Only the fleet-workers bridge loses 8800, not every Docker bridge.
#
# The rules live in their own chain, jumped to from one INPUT rule tagged
# "vapula". A changed bridge (the network was recreated) is handled by
# building the other of two chains, switching the jump to it, and then
# removing every other tagged INPUT rule, so the port is never open between.
# Rules and chains from before the rename (tag fleet-messenger, chains
# FLEET-MESSENGER-A/B) are removed the same way.
#
# `vapula-firewall network` only makes sure fleet-workers exists; it is the
# one place the network's flags are written. Idempotent; run by deploy.sh and
# before every start of vapula.service, so a reboot cannot open the
# port. Fails, and so stops Vapula starting, if the bridge cannot be found.
set -eu
NET=fleet-workers
TAG=vapula
OLD_TAG=fleet-messenger  # before vap-oek8.3
SYS_NET="${FLEET_SYS_NET:-/sys/class/net}"  # tests only: sudo resets the environment

fail() {
  echo "vapula-firewall: $*" >&2
  exit 1
}

docker network inspect "$NET" >/dev/null 2>&1 \
  || docker network create --driver bridge -o com.docker.network.bridge.enable_icc=false "$NET" >/dev/null
[ "${1:-}" = network ] && exit 0

# shellcheck disable=SC2046 # two words: the id and the bridge name option
set -- $(docker network inspect -f '{{.Id}} {{with index .Options "com.docker.network.bridge.name"}}{{.}}{{end}}' "$NET")
id="${1:-}"
name="${2:-}"
case "$id" in *[!0-9a-f]*|"") fail "unexpected $NET network id: $id" ;; esac
[ "${#id}" -eq 64 ] || fail "unexpected $NET network id: $id"
case "$name" in
  "") bridge="br-$(printf '%.12s' "$id")" ;;
  *[!A-Za-z0-9_.-]*) fail "unexpected $NET bridge name: $name" ;;
  *) bridge="$name" ;;
esac
[ -e "$SYS_NET/$bridge" ] || fail "no interface $bridge for $NET"

jump() {
  echo "-p tcp -m multiport --dports 8800,8801 -m comment --comment $TAG -j $1"
}
# One rule per line: workers lose 8800 and keep 8801, which every other bridge loses.
rules() {
  printf '%s\n' "-i $bridge -p tcp --dport 8800 -j DROP" \
    "-i $bridge -p tcp --dport 8801 -j RETURN" \
    "-i docker0 -p tcp --dport 8801 -j DROP" \
    "-i br-+ -p tcp --dport 8801 -j DROP"
}
tagged() {
  iptables -S INPUT | tr -d '"' | grep -e "--comment $TAG " -e "--comment $OLD_TAG " || true
}

active=""
for chain in VAPULA-A VAPULA-B; do
  # shellcheck disable=SC2046
  iptables -C INPUT $(jump "$chain") 2>/dev/null && active="$chain"
done
if [ -n "$active" ] && [ "$(tagged | wc -l)" -eq 1 ] \
    && [ "$(iptables -S "$active" | grep -c -e '^-A ')" -eq "$(rules | wc -l)" ]; then
  current=yes
  while read -r rule; do
    # shellcheck disable=SC2086
    iptables -C "$active" $rule 2>/dev/null || current=no
  done <<EOF
$(rules)
EOF
  [ "$current" = yes ] && exit 0
fi

new=VAPULA-A
[ "$active" = VAPULA-A ] && new=VAPULA-B
iptables -N "$new" 2>/dev/null || iptables -F "$new"
while read -r rule; do
  # shellcheck disable=SC2086
  iptables -A "$new" $rule
done <<EOF
$(rules)
EOF
# shellcheck disable=SC2046
iptables -I INPUT $(jump "$new")
set -f
tagged | grep -v -e "-j $new\$" | while read -r line; do
  # shellcheck disable=SC2086
  set -- $line
  shift 2  # "-A INPUT"
  iptables -D INPUT "$@"
done
for chain in VAPULA-A VAPULA-B FLEET-MESSENGER-A FLEET-MESSENGER-B; do
  [ "$chain" = "$new" ] && continue
  if iptables -S "$chain" >/dev/null 2>&1; then
    iptables -F "$chain"
    iptables -X "$chain"
  fi
done
