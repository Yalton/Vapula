#!/usr/bin/env bash
# Restart fleet-broker.service with the fleet quiesced, for deploy.sh
# --finish-broker-restart (vap-c37e). Runs on the fleet host.
#
# The broker keeps every live grant in memory, so a restart cuts off any agent
# holding one. Only running agents block the restart: worker, direct and eval
# containers (fleet/isolation.py names them fleet-worker-, fleet-direct- and
# fleet-eval-). Helper containers (search, messenger, catalog) hold no grant.
# The producers of new grants are stopped first: the scan timer, any scan it
# already started (waited for, at most BROKER_RESTART_SCAN_WAIT seconds), and
# vapula.service. agent-fleet-watchdog.timer hands out no grant and keeps
# running. Whatever was running before is started again, whether or not the
# restart happened; a refusal restarts nothing else and leaves the broker as it was.
set -uo pipefail

WAIT="${BROKER_RESTART_SCAN_WAIT:-2700}"
POLL="${BROKER_RESTART_POLL:-10}"
AGENTS='^fleet-(worker|direct|eval)-'

timer_was=no
systemctl --user is-active --quiet agent-fleet-scan.timer && timer_was=yes
vapula_was=no
systemctl --user is-active --quiet vapula.service && vapula_was=yes

restore() {
  if [ "$vapula_was" = yes ] && ! systemctl --user start vapula.service; then
    echo "WARNING: could not start vapula.service again" >&2
  fi
  if [ "$timer_was" = yes ] && ! systemctl --user start agent-fleet-scan.timer; then
    echo "WARNING: could not start agent-fleet-scan.timer again" >&2
  fi
}

refuse() {
  echo "broker not restarted: $1" >&2
  restore
  exit 1
}

# Names of running agents, space separated; fails when Docker cannot be asked,
# so an unknown answer never counts as none.
agents() {
  local names
  names="$(docker ps --format '{{.Names}}')" || return 1
  grep -E "$AGENTS" <<<"$names" | tr '\n' ' ' || true
}

check_agents() {
  local running
  running="$(agents)" || refuse "could not ask Docker which agents are running"
  [ -z "$running" ] || refuse "agents are still running: ${running% }"
}

check_agents
systemctl --user stop agent-fleet-scan.timer || refuse "could not stop agent-fleet-scan.timer"
waited=0
while :; do
  state="$(systemctl --user is-active agent-fleet-scan.service)"
  case "$state" in
    active|activating|deactivating|reloading) ;;
    *) break ;;
  esac
  [ "$waited" -lt "$WAIT" ] || refuse "a scan is still running after $((WAIT / 60)) minutes"
  sleep "$POLL"
  waited=$((waited + POLL))
done
if [ "$vapula_was" = yes ]; then
  systemctl --user stop vapula.service || refuse "could not stop vapula.service"
fi
# Again, now that nothing can start one: an agent the last scan or Vapula
# launched while the first check ran.
check_agents
systemctl --user restart fleet-broker.service || refuse "fleet-broker.service did not restart"
restore
echo "broker restarted with the fleet quiesced"
