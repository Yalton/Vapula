#!/usr/bin/env bash
# Build and atomically deploy Vapula Go static binaries via release symlink swap.
# Uses local Go when available, or falls back to building inside fleet-worker:latest on HOST.
set -euo pipefail

export PATH="/usr/local/go/bin:${HOME:-/root}/go/bin:$PATH"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOST="${FLEET_HOST:-}"
DRY_RUN=no
STAGE_ONLY=no
SWITCH_ONLY=no

usage="usage: deploy-go.sh --host user@host [--dry-run | --stage-only | --switch-only]"
while [ "$#" -gt 0 ]; do
  case "$1" in
    --host) HOST="$2"; shift 2 ;;
    --dry-run) DRY_RUN=yes; shift ;;
    # deploy.sh checks a staged release before it goes live.
    --stage-only) STAGE_ONLY=yes; shift ;;
    --switch-only) SWITCH_ONLY=yes; shift ;;
    *) echo "$usage" >&2; exit 2 ;;
  esac
done

if [ -z "$HOST" ]; then
  echo "refusing to deploy: set FLEET_HOST or pass --host user@host" >&2
  exit 1
fi

SHA="$(git -C "$ROOT" rev-parse --short=12 HEAD)"
REMOTE_REL="\$HOME/agent-fleet/releases/${SHA}/bin"

switch_release() {
  ssh "$HOST" "ln -sfn \$HOME/agent-fleet/releases/${SHA} \$HOME/agent-fleet/current.next && mv -Tf \$HOME/agent-fleet/current.next \$HOME/agent-fleet/current"
  echo "deployed ${SHA} atomically to ${HOST}:~/agent-fleet/current"
}
if [ "$SWITCH_ONLY" = yes ]; then
  switch_release
  exit 0
fi

if command -v go >/dev/null 2>&1; then
  STAGE="$(mktemp -d)"
  trap 'rm -rf "$STAGE"' EXIT
  echo "building static Go binaries for ${SHA} locally..."
  (
    cd "$ROOT/go"
    CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath -o "$STAGE/" ./cmd/...
  )
  ls -lh "$STAGE"
  if [ "$DRY_RUN" = yes ]; then
    echo "dry-run complete: would upload ${SHA} to ${HOST}:~/agent-fleet/releases/${SHA}/bin and flip ~/agent-fleet/current"
    exit 0
  fi
  ssh "$HOST" "mkdir -p ${REMOTE_REL}"
  tar -C "$STAGE" -cf - . | ssh "$HOST" "tar -C ${REMOTE_REL} -xf -"
else
  echo "local go not found; building static Go binaries for ${SHA} inside fleet-worker:latest on ${HOST}..."
  if [ "$DRY_RUN" = yes ]; then
    echo "dry-run complete: would build ${SHA} on ${HOST} in fleet-worker:latest and flip ~/agent-fleet/current"
    exit 0
  fi
  REMOTE_SRC="/tmp/vapula-go-src-${SHA}"
  ssh "$HOST" "rm -rf ${REMOTE_SRC} && mkdir -p ${REMOTE_SRC} ${REMOTE_REL}"
  tar -C "$ROOT/go" -cf - . | ssh "$HOST" "tar -C ${REMOTE_SRC} -xf -"
  ssh "$HOST" "docker run --rm --user \$(id -u):\$(id -g) \
    -v ${REMOTE_SRC}:/src -v \$HOME/agent-fleet/releases/${SHA}/bin:/out \
    -w /src -e CGO_ENABLED=0 -e GOOS=linux -e GOARCH=amd64 -e HOME=/tmp -e GOCACHE=/tmp/gocache -e GOPATH=/tmp/gopath \
    fleet-worker:latest /usr/local/go/bin/go build -trimpath -o /out/ ./cmd/... \
    && rm -rf ${REMOTE_SRC}"
fi

if [ "$STAGE_ONLY" = yes ]; then
  echo "staged ${SHA} on ${HOST}; not live yet"
  exit 0
fi
switch_release
