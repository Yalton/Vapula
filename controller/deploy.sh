#!/usr/bin/env bash
# Deploy Vapula Go core (vapulad), Web UI, and systemd unit to FLEET_HOST.
# Replaces the retired Python fleet/vapula deploy pipeline after the Go cutover.
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SRC/.." && pwd)"

if ! git -C "$ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "deploy.sh must run from a git checkout" >&2
  exit 1
fi

force=no
first_install=no
finish_broker=no
usage="usage: deploy.sh [--force | --first-install | --finish-broker-restart]"
for arg in "$@"; do
  case "$arg" in
    --force) force=yes ;;
    --first-install) first_install=yes ;;
    --finish-broker-restart) finish_broker=yes ;;
    *) echo "$usage" >&2; exit 2 ;;
  esac
done
if [ "$#" -gt 1 ]; then
  echo "$usage" >&2
  exit 2
fi

read_env_key() {
  local file="$1" key="$2"
  [ -f "$file" ] || return 0
  awk -F= -v k="$key" '$1 == k { sub(/^[^=]*=/, ""); gsub(/^["'\'']|["'\'']$/, ""); print; exit }' "$file"
}

if [ -n "${FLEET_INSTALL_CONFIG:-}" ]; then
  install_config="$FLEET_INSTALL_CONFIG"
elif [ -f "$SRC/install.env" ]; then
  install_config="$SRC/install.env"
else
  install_config="${HOME}/.config/agent-fleet/deploy.env"
fi

HOST="${FLEET_HOST:-$(read_env_key "$install_config" FLEET_HOST)}"
if [ -z "$HOST" ]; then
  echo "refusing to deploy: set FLEET_HOST in env or ${install_config}" >&2
  exit 1
fi

if [ "$finish_broker" = yes ]; then
  ssh "$HOST" "systemctl --user restart fleet-broker.service && systemctl --user is-active fleet-broker.service"
  exit 0
fi

# 1. Build and atomically deploy Go binaries via release symlink swap.
"$ROOT/scripts/deploy-go.sh" --host "$HOST"

# 2. Build and deploy Vapula UI when its source tree hash changed (or --force).
ui_dir="$SRC/vapula-ui"
if [ -f "$ui_dir/package.json" ]; then
  ui_hash="$(git -C "$ROOT" rev-parse HEAD:controller/vapula-ui 2>/dev/null || echo unknown)"
  remote_ui_hash="$(ssh "$HOST" "cat \$HOME/.config/agent-fleet/vapula-ui.sha256 2>/dev/null || true")"
  if [ "$force" = yes ] || [ "$first_install" = yes ] || [ "$ui_hash" != "$remote_ui_hash" ]; then
    echo "building Vapula UI (${ui_hash:0:12})..."
    if command -v npm >/dev/null 2>&1; then
      (cd "$ui_dir" && npm ci --silent && npm run build)
      ssh "$HOST" "mkdir -p \$HOME/agent-fleet/vapula-ui"
      tar -C "$ui_dir/dist" -cf - . | ssh "$HOST" "tar -C \$HOME/agent-fleet/vapula-ui -xf -"
    else
      remote_ui_src="/tmp/vapula-ui-src-${ui_hash:0:12}"
      ssh "$HOST" "rm -rf ${remote_ui_src} && mkdir -p ${remote_ui_src} \$HOME/agent-fleet/vapula-ui"
      tar -C "$ui_dir" --exclude=node_modules --exclude=dist -cf - . | ssh "$HOST" "tar -C ${remote_ui_src} -xf -"
      ssh "$HOST" "docker run --rm --user \$(id -u):\$(id -g) \
        -v ${remote_ui_src}:/ui -w /ui -e HOME=/tmp \
        fleet-worker:latest sh -c 'npm ci --silent && npm run build' \
        && cp -a ${remote_ui_src}/dist/. \$HOME/agent-fleet/vapula-ui/ \
        && rm -rf ${remote_ui_src}"
    fi
    ssh "$HOST" "mkdir -p \$HOME/.config/agent-fleet && printf '%s\n' '${ui_hash}' > \$HOME/.config/agent-fleet/vapula-ui.sha256"
    echo "vapula-ui: updated (${ui_hash:0:12})"
  else
    echo "vapula-ui: unchanged (${ui_hash:0:12}), skipping build"
  fi
fi

# 3. Smoke-check fleet-worker:latest on host (verify Python/Node/LikeC4/OpenCode offline).
if ssh "$HOST" "docker image inspect fleet-worker:latest >/dev/null 2>&1"; then
  ssh "$HOST" "docker run --rm --network=none --user \$(id -u):\$(id -g) --entrypoint sh fleet-worker:latest \
    -c 'python3 -c \"import yaml, jsonschema, pytest\" && node -e \"require(\\\"os\\\").userInfo()\" && likec4 --version >/dev/null && opencode --version >/dev/null && dotnet --info >/dev/null'"
  echo "fleet-worker:latest: offline smoke ok"
else
  echo "warning: fleet-worker:latest not present on ${HOST}; build controller/worker-image/Dockerfile" >&2
fi

# 4. Install Go vapula.service unit and restart when no worker containers are active (or --force).
scp -q "$SRC/systemd/vapula.service" "$HOST:/tmp/vapula.service"
ssh "$HOST" "mkdir -p \$HOME/.config/systemd/user \
  && install -m 0644 /tmp/vapula.service \$HOME/.config/systemd/user/vapula.service \
  && rm -f /tmp/vapula.service \
  && systemctl --user daemon-reload \
  && systemctl --user enable vapula.service"

write_deployed_json() {
  local status="$1" pending_json="$2"
  local full_sha branch dirty now_utc payload
  full_sha="$(git -C "$ROOT" rev-parse HEAD)"
  branch="$(git -C "$ROOT" rev-parse --abbrev-ref HEAD)"
  dirty="false"
  if [ -n "$(git -C "$ROOT" status --porcelain)" ]; then dirty="true"; fi
  now_utc="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  payload="{\"commit\": \"${full_sha}\", \"branch\": \"${branch}\", \"dirty\": ${dirty}, \"deployed_at\": \"${now_utc}\", \"status\": \"${status}\", \"staged\": {\"commit\": \"${full_sha}\", \"branch\": \"${branch}\", \"dirty\": ${dirty}, \"deployed_at\": \"${now_utc}\"}, \"active\": {\"commit\": \"${full_sha}\", \"branch\": \"${branch}\", \"dirty\": ${dirty}, \"status\": \"running\", \"verified_at\": \"${now_utc}\"}, \"pending_restarts\": ${pending_json}}"
  ssh "$HOST" "mkdir -p \$HOME/agent-fleet/controller && printf '%s\n' '${payload}' > \$HOME/agent-fleet/controller/DEPLOYED.json && printf '%s\n' '${payload}' > \$HOME/agent-fleet/current/DEPLOYED.json"
}

active_workers="$(ssh "$HOST" "docker ps --format '{{.Names}}' | grep -E '^(fleet-worker-|vapula-run-)' || true")"
if [ -n "$active_workers" ] && [ "$force" != yes ]; then
  write_deployed_json "pending_restart" '["vapula.service"]'
  echo "vapula: active workers running; binary staged in ~/agent-fleet/current — restart vapula.service once idle:"
  printf '  %s\n' $active_workers
  exit 0
fi

ssh "$HOST" "systemctl --user restart vapula.service && sleep 2 && systemctl --user is-active vapula.service"
http_code="000"
for _ in $(seq 1 15); do
  http_code="$(ssh "$HOST" "curl -sS -m 5 -o /dev/null -w '%{http_code}' http://127.0.0.1:8800/ || echo 000")"
  if [ "$http_code" = "200" ]; then
    break
  fi
  sleep 1
done
if [ "$http_code" != "200" ]; then
  echo "vapula: health check failed after 15s (HTTP ${http_code})" >&2
  exit 1
fi
write_deployed_json "active" "[]"
echo "vapula: deployed and healthy on ${HOST} (HTTP 200)"
