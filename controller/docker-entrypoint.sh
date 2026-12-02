#!/usr/bin/env bash
# Container entrypoint for Vapula Docker Compose installs (vap-pb23).
# Auto-bootstraps config.json and tokens from environment variables on first run,
# then runs the Vapula web UI + API server with zero host sudo or systemd needed.
set -euo pipefail

export HOME="${HOME:-/data/home}"
export PYTHONPATH="/app/controller"
export VAPULA_UI="/app/controller/vapula-ui/dist"
export FLEET_WORKSPACE_ROOT="${FLEET_WORKSPACE_ROOT:-/data/workspaces}"
export FLEET_CONTAINER_DATA_DIR="${FLEET_CONTAINER_DATA_DIR:-/data}"
export FLEET_WORKER_NETWORK="${FLEET_WORKER_NETWORK:-fleet-workers}"
export TMPDIR="${TMPDIR:-/data/tmp}"

mkdir -p \
  "$HOME/.config/vapula" \
  "$HOME/.config/agent-fleet" \
  "$HOME/.local/share/vapula" \
  "$HOME/.local/state/vapula" \
  "$HOME/vapula/projects" \
  "$FLEET_WORKSPACE_ROOT" \
  "$TMPDIR"

# Auto-detect the host path mounted at /data so sibling worker/verifier containers
# spawned via /var/run/docker.sock bind-mount the exact host directory (vap-f19t).
if [ -z "${FLEET_HOST_DATA_DIR:-}" ] && [ -S /var/run/docker.sock ]; then
  HOST_DATA=$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}' "$(hostname)" 2>/dev/null || true)
  if [ -n "$HOST_DATA" ]; then
    export FLEET_HOST_DATA_DIR="$HOST_DATA"
    echo "vapula: sibling worker mounts will map $FLEET_CONTAINER_DATA_DIR -> $FLEET_HOST_DATA_DIR" >&2
  fi
fi

# Ensure the worker image exists so the first coding job works without a manual build.
WORKER_IMG="${FLEET_AGENT_IMAGE:-fleet-worker:latest}"
if [ "${FLEET_AUTO_BUILD_WORKER_IMAGE:-1}" != "0" ] && [ -S /var/run/docker.sock ] && [ -f /app/controller/worker-image/Dockerfile ]; then
  if ! docker image inspect "$WORKER_IMG" >/dev/null 2>&1; then
    echo "vapula: building worker image $WORKER_IMG in background..." >&2
    (
      if (
        set -e
        CTX="$(mktemp -d /tmp/worker-image-ctx.XXXXXX)"
        trap 'rm -rf "$CTX"' EXIT
        cp -a /app/controller/worker-image/. "$CTX/"
        cp /app/bin/vapula "$CTX/vapula"
        EYESOL8_URL="${FLEET_EYESOL8_REPO:-https://github.com/Yalton/Eyesol8.git}"
        git clone --depth 1 "$EYESOL8_URL" "$CTX/eyesol8" >/tmp/worker-image-build.log 2>&1
        mkdir -p "$CTX/arc-src"
        if [ -n "${FLEET_ARC_REPO:-}" ]; then
          git clone --depth 1 "$FLEET_ARC_REPO" "$CTX/arc-src" >>/tmp/worker-image-build.log 2>&1
        fi
        docker build -t "$WORKER_IMG" "$CTX" >>/tmp/worker-image-build.log 2>&1
      ); then
        echo "vapula: worker image $WORKER_IMG ready" >&2
      else
        echo "vapula: worker image build failed (see /tmp/worker-image-build.log)" >&2
        tail -n 20 /tmp/worker-image-build.log >&2
      fi
    ) &
  fi
fi

# Persist GitHub or Gitea token from env if provided.
if [ -n "${GITHUB_TOKEN:-}" ]; then
  umask 077
  printf '%s\n' "$GITHUB_TOKEN" > "$HOME/.config/vapula/github-token"
  export VAPULA_FORGE="${VAPULA_FORGE:-github}"
elif [ "${VAPULA_FORGE:-}" = "github" ]; then
  umask 077
  [ -f "$HOME/.config/vapula/github-token" ] || : > "$HOME/.config/vapula/github-token"
fi

if [ -n "${GITEA_TOKEN:-}" ]; then
  umask 077
  printf '%s\n' "$GITEA_TOKEN" > "$HOME/.config/vapula/gitea-token"
  printf '%s\n' "$GITEA_TOKEN" > "$HOME/.config/agent-fleet/gitea-token"
else
  umask 077
  [ -f "$HOME/.config/vapula/gitea-token" ] || : > "$HOME/.config/vapula/gitea-token"
  [ -f "$HOME/.config/agent-fleet/gitea-token" ] || : > "$HOME/.config/agent-fleet/gitea-token"
fi

# First-run bootstrap: create config.json automatically from environment variables.
CONFIG_PATH="$HOME/.config/vapula/config.json"
if [ ! -f "$CONFIG_PATH" ]; then
  if [ -z "${VAPULA_PASSWORD:-}" ]; then
    echo "vapula: VAPULA_PASSWORD must be set in .env for first-run setup" >&2
    exit 1
  fi
  python3 - <<'PY'
import json, os
from pathlib import Path
from vapula import config

home = Path(os.environ["HOME"])
cfg_path = home / ".config" / "vapula" / "config.json"
repos = [r.strip() for r in os.environ.get("VAPULA_REPOS", "").split(",") if r.strip()]
doc = {
    "contacts": [
        {"id": "local", "name": "Forge", "tier": "local", "provider": None, "modes": ["tickets", "direct"]},
    ],
    "repos": repos,
    "password_scrypt": config.hash_password(os.environ["VAPULA_PASSWORD"]),
}
public_url = os.environ.get("VAPULA_PUBLIC_URL", "").strip()
if public_url:
    doc["public_url"] = public_url
cfg_path.write_text(json.dumps(doc, indent=2) + "\n")
os.chmod(cfg_path, 0o600)
print(f"vapula: initialized {cfg_path}")
PY
fi

if [ "${VAPULA_FORGE:-}" != "github" ]; then
  export GITEA_URL="${GITEA_URL:-http://gitea:3000}"
fi
export FLEET_OPENCODE_BASE_URL="${FLEET_OPENCODE_BASE_URL:-http://host.docker.internal:11434/v1}"
export FLEET_OPENCODE_MODEL="${FLEET_OPENCODE_MODEL:-}"
export FLEET_TEAM_MCP_HOST="${FLEET_TEAM_MCP_HOST:-0.0.0.0}"
export VAPULA_HOST="${VAPULA_HOST:-0.0.0.0}"
export VAPULA_PORT="${VAPULA_PORT:-8800}"
export VAPULA_EXPOSURE="${VAPULA_EXPOSURE:-legacy-lan}"

exec python3 -m vapula
