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

# The providers whose login the running broker reports as needs-login (its
# status op asks the vendors' free usage endpoints). A vendor error is not
# counted: it may pass, and says nothing about the broker.
needs_login() {
  admin '{"op":"status"}' | python3 -c '
import json, sys
providers = json.load(sys.stdin).get("providers") or {}
for name in ("claude", "codex"):
    p = providers.get(name) or {}
    print(("broker: %s %s %s" % (name, p.get("state"), p.get("detail") or "")).rstrip(), file=sys.stderr)
print(" ".join(n for n in ("claude", "codex") if (providers.get(n) or {}).get("state") == "needs-login"))
'
}

# One free request down the path a worker's takes: a short grant from the
# admin socket, then count_tokens through the workers' port (grant lookup,
# route and model checks, the login swap, the model proxy, the reply
# filter). The grant is revoked whatever the answer.
probe() {
  local worker reply token code model
  # A model the broker itself lists (its models op), the smallest it has.
  model="$(admin '{"op":"models","provider":"claude"}' | python3 -c '
import json, sys
ids = [m.get("id") for m in json.load(sys.stdin).get("models") or [] if m.get("id")]
print(next((i for i in ids if "haiku" in i), ids[0] if ids else ""))
')" || model=""
  if [ -z "$model" ]; then
    echo "broker: probe found no claude model to ask about" >&2
    return 1
  fi
  worker="fleet-direct-$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')"
  reply="$(admin "{\"op\":\"register\",\"worker\":\"$worker\",\"provider\":\"claude\",\"token_budget\":null,\"deadline_seconds\":120}")" || return 1
  token="$(python3 -c 'import json, sys; print(json.load(sys.stdin).get("token") or "")' <<<"$reply")"
  if [ -z "$token" ]; then
    echo "broker: probe grant refused: $reply" >&2
    return 1
  fi
  # The grant token goes in a header file, never on the command line.
  code="$(curl -sS -m 60 -o /dev/null -w '%{http_code}' -X POST \
    -H @<(printf 'Authorization: Bearer %s\n' "$token") -H 'content-type: application/json' -H 'anthropic-version: 2023-06-01' \
    -d "{\"model\":\"${model}\",\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}]}" \
    "http://${listen}/v1/messages/count_tokens")" || code="none"
  admin "{\"op\":\"revoke\",\"worker\":\"$worker\"}" >/dev/null || true
  echo "broker: probe count_tokens (${model}) through ${listen}: ${code}" >&2
  [ "$code" = 200 ]
}

# The Go broker is up and answers on the workers' port.
up() {
  for _ in $(seq 1 15); do
    if systemctl --user is-active --quiet "$unit" && curl -fsS -m 3 -o /dev/null "$health"; then
      return 0
    fi
    sleep 1
  done
  return 1
}

# The Go broker does at least what the old one did: no login it can use
# turns needs-login, and the probe passes if it passed on the old broker.
healthy() {
  up || { echo "broker: $unit does not answer on ${listen}" >&2; return 1; }
  local now
  now="$(needs_login)" || return 1
  for name in $now; do
    case " $OLD_NEEDS_LOGIN " in
      *" $name "*) ;;
      *) echo "broker: $unit cannot use the $name login" >&2; return 1 ;;
    esac
  done
  if [ "$OLD_PROBE" = ok ] && ! probe; then
    return 1
  fi
  return 0
}

if ! systemctl --user is-active --quiet "$old"; then
  systemctl --user enable --quiet "$unit" && systemctl --user restart "$unit" \
    || { echo "broker: $unit did not start" >&2; exit 1; }
  up || { echo "broker: $unit does not answer on ${listen}" >&2; exit 1; }
  # The probe needs the claude login; without one it cannot judge the broker.
  case " $(needs_login) " in
    *" claude "*) echo "broker: claude needs login; probe skipped" >&2 ;;
    *) probe || { echo "broker: $unit failed the probe" >&2; exit 1; } ;;
  esac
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

# What the old broker manages, for the Go broker to match.
OLD_NEEDS_LOGIN="$(needs_login)" || OLD_NEEDS_LOGIN="claude codex"
if probe; then
  OLD_PROBE=ok
elif case " $OLD_NEEDS_LOGIN " in *" claude "*) true ;; *) false ;; esac; then
  OLD_PROBE=skipped # it needs the claude login
else
  restore_vapula
  echo "broker: the probe fails on $old too, so it cannot judge $unit; the switch waits for the next deploy"
  exit 3
fi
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
