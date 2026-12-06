#!/usr/bin/env bash
# Build and atomically deploy Vapula Go static binaries via release symlink swap.
# Replaces live in-place Python tarball extraction (eliminating vap-cpcf lazy-import skew).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOST="${FLEET_HOST:-}"
DRY_RUN=no

usage="usage: deploy-go.sh --host user@host [--dry-run]"
while [ "$#" -gt 0 ]; do
  case "$1" in
    --host) HOST="$2"; shift 2 ;;
    --dry-run) DRY_RUN=yes; shift ;;
    *) echo "$usage" >&2; exit 2 ;;
  esac
done

if [ -z "$HOST" ]; then
  echo "refusing to deploy: set FLEET_HOST or pass --host user@host" >&2
  exit 1
fi

SHA="$(git -C "$ROOT" rev-parse --short=12 HEAD)"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

echo "building static Go binaries for ${SHA}..."
(
  cd "$ROOT/go"
  CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath -o "$STAGE/" ./cmd/...
)
ls -lh "$STAGE"

if [ "$DRY_RUN" = yes ]; then
  echo "dry-run complete: would upload ${SHA} to ${HOST}:~/agent-fleet/releases/${SHA}/bin and flip ~/agent-fleet/current"
  exit 0
fi

REMOTE_REL="\$HOME/agent-fleet/releases/${SHA}/bin"
ssh "$HOST" "mkdir -p ${REMOTE_REL}"
tar -C "$STAGE" -cf - . | ssh "$HOST" "tar -C ${REMOTE_REL} -xf -"
ssh "$HOST" "ln -sfn \$HOME/agent-fleet/releases/${SHA} \$HOME/agent-fleet/current.next && mv -Tf \$HOME/agent-fleet/current.next \$HOME/agent-fleet/current"
echo "deployed ${SHA} atomically to ${HOST}:~/agent-fleet/current"
