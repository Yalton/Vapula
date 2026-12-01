#!/usr/bin/env bash
# Sign the fleet in to Google Antigravity, or check that sign-in (vap-ysdr).
#
# Run on the controller host as the fleet user, after a deploy has built the worker image:
#
#   controller/scripts/antigravity-login.sh login   # interactive: one owner sign-in
#   controller/scripts/antigravity-login.sh check   # the broker's usage poll, run once by hand
#
# `login` runs Google's own agy, interactively, in the fleet worker image, with
# the master home (~/agent-fleet/antigravity) as its HOME. The container has no
# D-Bus, so agy keeps its token in file storage under .gemini/ there. It then
# turns paid AI credits off in that home's settings.json. The fleet never reads,
# refreshes or forwards that token: agy itself does, in the broker's usage poll
# and in each worker's throwaway copy (docs/design.md, "Antigravity").
#
# `check` runs `agy -p /usage --output-format json` on the master home, exactly
# as the broker does. It starts no agent turn and spends no quota.
set -euo pipefail

HOME_DIR="${FLEET_ANTIGRAVITY_HOME:-$HOME/agent-fleet/antigravity}"
IMAGE_ENV="$HOME/.config/agent-fleet/worker-image.env"
CONTROLLER="${FLEET_CONTROLLER_DIR:-$HOME/agent-fleet/controller}"

usage() {
  echo "usage: $0 login|check" >&2
  exit 2
}

image() {
  if [ -n "${FLEET_AGENT_IMAGE:-}" ]; then
    echo "$FLEET_AGENT_IMAGE"
  elif [ -r "$IMAGE_ENV" ]; then
    sed -n 's/^FLEET_AGENT_IMAGE=//p' "$IMAGE_ENV"
  else
    echo "no worker image: deploy first (deploy.sh writes $IMAGE_ENV)" >&2
    exit 1
  fi
}

login() {
  install -d -m 0700 "$HOME_DIR"
  echo "Starting agy in the worker image. Sign in with the owner's Google account,"
  echo "then leave agy (/quit or Ctrl-D) once it shows its prompt."
  # agy's exit status after /quit or Ctrl-D is not always 0, and set -e would then skip the
  # credit setting below. What decides is whether agy wrote a sign-in.
  local status=0
  docker run -it --rm --network bridge \
    --user "$(id -u):$(id -g)" \
    -e HOME=/agy -e AGY_CLI_DISABLE_AUTO_UPDATE=1 \
    -v "$HOME_DIR:/agy" -w /agy \
    --entrypoint agy "$(image)" || status=$?
  [ "$status" -eq 0 ] || echo "agy exited with status $status; checking for a sign-in anyway" >&2
  if [ ! -d "$HOME_DIR/.gemini" ]; then
    echo "agy wrote no sign-in to $HOME_DIR/.gemini; Antigravity stays off" >&2
    exit 1
  fi
  # Never spend paid AI credits: the poll and every worker also pass this per run.
  python3 - "$HOME_DIR/.gemini/antigravity-cli/settings.json" <<'PY'
import json, os, sys
path = sys.argv[1]
os.makedirs(os.path.dirname(path), exist_ok=True)
try:
    with open(path) as handle:
        settings = json.load(handle)
except (OSError, ValueError):
    settings = {}
if not isinstance(settings, dict):
    settings = {}
settings["useG1Credits"] = False
with open(path, "w") as handle:
    json.dump(settings, handle, indent=2)
os.chmod(path, 0o600)
PY
  chmod -R go-rwx "$HOME_DIR"
  echo "Signed in. Run '$0 check' to see the quota the fleet will gate on."
}

check() {
  cd "$CONTROLLER"
  python3 - <<'PY'
from fleet import antigravity, subscription
try:
    window = antigravity.usage_window()
except antigravity.NotConfigured as exc:
    raise SystemExit(f"not signed in: {exc}")
except subscription.CredentialMissing as exc:
    raise SystemExit(f"sign-in expired, run login again: {exc}")
except subscription.PollError as exc:
    raise SystemExit(f"usage unreadable (Antigravity stays gated): {exc}")
print(subscription.summary({"antigravity": window}))
for name, used in sorted(window.get("buckets", {}).items()):
    print(f"  {name}: {used:.0f}% used")
PY
}

case "${1:-}" in
  login) login ;;
  check) check ;;
  *) usage ;;
esac
