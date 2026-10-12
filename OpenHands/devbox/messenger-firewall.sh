#!/bin/sh
# Keep fleet workers off Messenger's main port 8800 (vap-ggvs.15): the owner's
# UI, thread routes, job API and /mcp. Workers get their own listener on
# 172.17.0.1:8801. A worker reaches any of the host's own addresses (docker0,
# its bridge gateway, the LAN address) through its bridge, so the traffic is
# INPUT arriving on that bridge -- DOCKER-USER sits on FORWARD and never sees
# it. Only the fleet-workers bridge is dropped, not every Docker bridge.
# Idempotent; run by deploy.sh and before every start of fleet-messenger.service,
# so a reboot cannot open the port. Fails, and so stops Messenger starting,
# when the network cannot be read.
set -eu
id="$(docker network inspect -f '{{.Id}}' fleet-workers)"
case "$id" in
  *[!0-9a-f]*|"") echo "messenger-firewall: unexpected fleet-workers network id: $id" >&2; exit 1 ;;
esac
[ "${#id}" -eq 64 ] || { echo "messenger-firewall: unexpected fleet-workers network id: $id" >&2; exit 1; }
bridge="br-$(printf '%.12s' "$id")"
iptables -C INPUT -i "$bridge" -p tcp --dport 8800 -j DROP 2>/dev/null \
  || iptables -I INPUT -i "$bridge" -p tcp --dport 8800 -j DROP
