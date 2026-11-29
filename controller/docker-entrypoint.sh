#!/usr/bin/env bash
# Container entrypoint for Vapula Docker Compose installs (vap-pb23).
# Auto-bootstraps config.json and tokens from environment variables on first run,
# then runs the Vapula web UI + API server with zero host sudo or systemd needed.
set -euo pipefail

export HOME="${HOME:-/data/home}"
export PYTHONPATH="/app/controller"
export VAPULA_UI="/app/controller/vapula-ui/dist"
export FLEET_WORKSPACE_ROOT="${FLEET_WORKSPACE_ROOT:-/data/workspaces}"

mkdir -p \
  "$HOME/.config/vapula" \
  "$HOME/.config/agent-fleet" \
  "$HOME/.local/share/vapula" \
  "$HOME/.local/state/vapula" \
  "$HOME/vapula/projects" \
  "$FLEET_WORKSPACE_ROOT"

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
export FLEET_OPENCODE_MODEL="${FLEET_OPENCODE_MODEL:-qwen3-coder:30b}"
export FLEET_TEAM_MCP_HOST="${FLEET_TEAM_MCP_HOST:-0.0.0.0}"
export VAPULA_HOST="${VAPULA_HOST:-0.0.0.0}"
export VAPULA_PORT="${VAPULA_PORT:-8800}"
export VAPULA_EXPOSURE="${VAPULA_EXPOSURE:-legacy-lan}"

exec python3 -m vapula
