#!/usr/bin/env bash
# Run vapula-broker.service as the credential broker, for deploy.sh
# (vap-4tf6.4). Runs on the fleet host after the release is in place.
#
# The Go broker saves its grants, so restarting it keeps running jobs'
# grants. The Python fleet-broker.service it replaces keeps them in memory
# only, so the first switch would cut off every agent holding one: it happens
# only when no running worker holds an old grant, asked with vapula.service
# stopped so no new grant appears meanwhile. Otherwise the switch waits for
# the next deploy (exit 3). A Go broker that does not come up hands the work
# back to the old one.
set -uo pipefail

unit=vapula-broker.service
old=fleet-broker.service
home="$HOME/agent-fleet/broker"
bin="$HOME/agent-fleet/current/bin/vapula-broker"
# The address workers reach the broker on, from the install configuration
# the unit reads too.
listen="$(awk -F= '$1 == "FLEET_BROKER_LISTEN" { sub(/^[^=]*=/, ""); gsub(/^["'\'']|["'\'']$/, ""); print; exit }' \
  "$HOME/.config/agent-fleet/install.env" 2>/dev/null)"
[ -n "$listen" ] || { echo "broker: FLEET_BROKER_LISTEN is not in ~/.config/agent-fleet/install.env; not switched" >&2; exit 1; }
health="http://${listen}/healthz"

[ -x "$bin" ] || { echo "broker: $bin is missing; not switched" >&2; exit 1; }
mkdir -p "$home"
systemctl --user daemon-reload

# One admin op on the broker socket, printing the JSON reply.
admin() {
  python3 - "$home/admin.sock" "$1" <<'PY'
import socket, sys
s = socket.socket(socket.AF_UNIX)
s.settimeout(30)
s.connect(sys.argv[1])
s.sendall(sys.argv[2].encode() + b"\n")
buf = b""
while not buf.endswith(b"\n"):
    chunk = s.recv(65536)
    if not chunk:
        break
    buf += chunk
sys.stdout.write(buf.decode())
PY
}

# Up, answering on the workers' port, and reading the claude and codex logins
# (the status op asks the vendors' free usage endpoints with them). A login
# the old broker could not use either is reported, not held against the switch.
healthy() {
  local up=no
  for _ in $(seq 1 15); do
    if systemctl --user is-active --quiet "$unit" && curl -fsS -m 3 -o /dev/null "$health"; then
      up=yes
      break
    fi
    sleep 1
  done
  [ "$up" = yes ] || return 1
  admin '{"op":"status"}' | python3 -c '
import json, sys
providers = json.load(sys.stdin).get("providers") or {}
bad = []
for name in ("claude", "codex"):
    p = providers.get(name) or {}
    print(("broker: %s %s %s" % (name, p.get("state"), p.get("detail") or "")).rstrip())
    if p.get("state") != "ok":
        bad.append(name)
expected = set(sys.argv[1].split())
sys.exit(1 if set(bad) - expected else 0)
' "${LOGINS_ALREADY_BAD:-}"
}

if ! systemctl --user is-active --quiet "$old"; then
  # A restart need only come up; a login problem is the status op's to report.
  LOGINS_ALREADY_BAD="claude codex"
  systemctl --user enable --quiet "$unit" && systemctl --user restart "$unit" \
    || { echo "broker: $unit did not start" >&2; exit 1; }
  healthy || { echo "broker: $unit is not healthy" >&2; exit 1; }
  echo "broker: $unit restarted"
  exit 0
fi

# How many of the old broker's grants belong to a running container (a
# worker's container is named after its grant). A grant whose container is
# gone leaked from a crash and is lost harmlessly. Fails when the broker or
# Docker cannot be asked, so an unknown answer never counts as none.
live_grants() {
  local running reply
  running="$(docker ps --format '{{.Names}}')" || return 1
  reply="$(admin '{"op":"usage"}')" || return 1
  python3 - "$running" "$reply" <<'PY'
import json, sys
reply = json.loads(sys.argv[2])
if not reply.get("ok"):
    sys.exit(2)
running = set(sys.argv[1].split())
print(sum(1 for worker in (reply.get("grants") or {}) if worker in running))
PY
}

vapula_was=no
systemctl --user is-active --quiet vapula.service && vapula_was=yes
restore_vapula() {
  if [ "$vapula_was" = yes ] && ! systemctl --user start vapula.service; then
    echo "WARNING: could not start vapula.service again" >&2
  fi
}

live="$(live_grants)" || { echo "broker: could not ask $old for its live grants; not switched" >&2; exit 3; }
if [ "$live" != 0 ]; then
  echo "broker: $old holds $live live grant(s); the switch waits for the next deploy"
  exit 3
fi
if [ "$vapula_was" = yes ]; then
  systemctl --user stop vapula.service || { echo "broker: could not stop vapula.service; not switched" >&2; exit 3; }
fi
# Again, now that vapulad cannot register one.
live="$(live_grants)" || { restore_vapula; echo "broker: could not ask $old for its live grants; not switched" >&2; exit 3; }
if [ "$live" != 0 ]; then
  restore_vapula
  echo "broker: $old holds $live live grant(s); the switch waits for the next deploy"
  exit 3
fi

# Logins the old broker cannot use either do not block the switch.
LOGINS_ALREADY_BAD="$(admin '{"op":"status"}' | python3 -c '
import json, sys
providers = json.load(sys.stdin).get("providers") or {}
print(" ".join(n for n in ("claude", "codex") if (providers.get(n) or {}).get("state") != "ok"))
' || echo "claude codex")"
systemctl --user stop "$old"
systemctl --user disable --quiet "$old" 2>/dev/null || true
if systemctl --user enable --quiet "$unit" && systemctl --user start "$unit" && healthy; then
  restore_vapula
  echo "broker: switched from $old to $unit"
  exit 0
fi
echo "broker: $unit did not come up; handing back to $old" >&2
systemctl --user stop "$unit"
systemctl --user disable --quiet "$unit" 2>/dev/null || true
systemctl --user enable --quiet "$old" 2>/dev/null || true
systemctl --user start "$old" || echo "WARNING: could not start $old again" >&2
restore_vapula
exit 1
