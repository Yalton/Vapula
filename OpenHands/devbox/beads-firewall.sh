#!/bin/sh
# Keep containers away from the shared beads server (vap-y6j.6): SQL on 3307
# and the Dolt remotes API on 50051. A worker reaches the host's own address
# through a Docker bridge, which is INPUT traffic -- DOCKER-USER sits on
# FORWARD and never sees it. Idempotent; run by deploy.sh and before every
# start of beads-dolt.service, so a reboot cannot open the ports.
set -eu
for iface in docker0 'br-+'; do
  iptables -C INPUT -i "$iface" -p tcp -m multiport --dports 3307,50051 -j DROP 2>/dev/null \
    || iptables -I INPUT -i "$iface" -p tcp -m multiport --dports 3307,50051 -j DROP
done
