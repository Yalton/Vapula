#!/bin/sh
# Keep containers away from the shared beads server (vap-y6j.6): SQL on 3307.
# A worker reaches the host's own address through a Docker bridge, which is
# INPUT traffic -- DOCKER-USER sits on FORWARD and never sees it. Idempotent;
# run before every start of beads-dolt.service, so a reboot cannot open the port.
set -eu
for iface in docker0 'br-+'; do
  iptables -C INPUT -i "$iface" -p tcp --dport 3307 -j DROP 2>/dev/null \
    || iptables -I INPUT -i "$iface" -p tcp --dport 3307 -j DROP
done
