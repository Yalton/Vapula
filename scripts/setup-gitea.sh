#!/usr/bin/env bash
# Optional helper for the bundled Gitea service (`docker compose --profile gitea up -d`).
# Creates an owner account, a `fleet-bot` account, a scoped API token, and writes
# GITEA_TOKEN into .env so Vapula can connect immediately.
set -euo pipefail

GITEA_CT="${GITEA_CT:-vapula-gitea}"
OWNER="${GITEA_OWNER:-owner}"
OWNER_EMAIL="${GITEA_OWNER_EMAIL:-owner@localhost}"
OWNER_PASS="${GITEA_OWNER_PASS:-$(head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 16)}"
BOT="${GITEA_BOT:-fleet-bot}"
BOT_EMAIL="${GITEA_BOT_EMAIL:-fleet-bot@localhost}"
BOT_PASS="$(head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 20)"
ENV_FILE="${ENV_FILE:-.env}"

echo "Waiting for ${GITEA_CT} to be ready..."
for _ in $(seq 30); do
  if docker exec "$GITEA_CT" curl -fsS http://127.0.0.1:3000/api/v1/version >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

docker exec -u git "$GITEA_CT" gitea admin user create \
  --username "$OWNER" --email "$OWNER_EMAIL" --password "$OWNER_PASS" --admin --must-change-password=false 2>/dev/null || true

docker exec -u git "$GITEA_CT" gitea admin user create \
  --username "$BOT" --email "$BOT_EMAIL" --password "$BOT_PASS" --must-change-password=false 2>/dev/null || true

TOKEN="$(docker exec -u git "$GITEA_CT" gitea admin user generate-access-token \
  --username "$BOT" --token-name "vapula-$(date +%s)" \
  --scopes "read:user,write:issue,write:repository,write:organization" --raw | tail -n 1 | tr -d '[:space:]')"

if [ -z "$TOKEN" ]; then
  echo "Failed to generate Gitea token" >&2
  exit 1
fi

if [ ! -f "$ENV_FILE" ]; then
  cp .env.example "$ENV_FILE"
fi

python3 - "$ENV_FILE" "$TOKEN" <<'PY'
import sys
from pathlib import Path

env_path, token = Path(sys.argv[1]), sys.argv[2]
lines = env_path.read_text().splitlines()
updated = False
for i, line in enumerate(lines):
    if line.startswith("GITEA_TOKEN="):
        lines[i] = f"GITEA_TOKEN={token}"
        updated = True
if not updated:
    lines.append(f"GITEA_TOKEN={token}")
env_path.write_text("\n".join(lines) + "\n")
PY

if [ -z "${GITEA_PORT:-}" ] && [ -f "$ENV_FILE" ]; then
  GITEA_PORT="$(grep -E '^GITEA_PORT=' "$ENV_FILE" | tail -n 1 | cut -d= -f2- | tr -d '[:space:]' || true)"
fi
echo "Gitea ready at http://localhost:${GITEA_PORT:-3000}"
echo "  Owner login: ${OWNER} / ${OWNER_PASS}"
echo "  Bot token written to ${ENV_FILE} (GITEA_TOKEN)."
echo "Next: docker compose up -d"
