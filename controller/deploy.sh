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

# run_provider_check <release bin directory under the host's home> [flags].
run_provider_check() {
  local bin="$1" quoted=""
  shift
  for arg in "$@"; do quoted+=" \"${arg}\""; done
  ssh "$HOST" "bash -s -- \"\$HOME/${bin}\"${quoted}" < "$SRC/scripts/provider-check.sh"
}

if [ "$finish_broker" = yes ]; then
  # The Go broker saves its grants, so it restarts without quiescing.
  ssh "$HOST" "systemctl --user restart vapula-broker.service && systemctl --user is-active vapula-broker.service"
  exit 0
fi

# 1. Rebuild the worker image when its inputs changed (or --force), smoke it,
# then retag it as fleet-worker:latest. Done before the binaries flip, so a
# failed build leaves both the old binaries and the old image in place.
# The previous image stays tagged
# fleet-worker:previous for rollback (docker tag fleet-worker:previous
# fleet-worker:latest). Containers already running keep the image they
# started with. Inputs: controller/worker-image, bin/vapula and the pinned
# Eyesol8 and Arc commits, fetched here so the host needs no access to them.
EYESOL8_REPO="${FLEET_EYESOL8_REPO:-$(read_env_key "$install_config" FLEET_EYESOL8_REPO)}"
EYESOL8_REPO="${EYESOL8_REPO:-https://github.com/Yalton/Eyesol8.git}"
EYESOL8_REV="${FLEET_EYESOL8_REV:-9db5748cb9d56835d672479ccec81d8f3a227f64}"
if [ -z "${FLEET_ARC_REPO:-}" ] && [ -f "$HOME/.config/agent-fleet/arc-build.env" ]; then
  FLEET_ARC_REPO="$(read_env_key "$HOME/.config/agent-fleet/arc-build.env" FLEET_ARC_REPO)"
fi
ARC_REPO="${FLEET_ARC_REPO:-}"
ARC_REV="${FLEET_ARC_REV:-29dde025fc22eeaa41b801b11ac007508e42c533}" # v0.5.0
# Worker images carry this label, so the prune below removes only the fleet's
# own dangling images on a host whose Docker also runs other services.
FLEET_IMAGE_LABEL=io.vapula.fleet=1
image_inputs="$(git -C "$ROOT" rev-parse HEAD:controller/worker-image HEAD:bin/vapula) ${EYESOL8_REV} ${ARC_REPO:+$ARC_REV}"
image_hash="$(printf '%s\n' "$image_inputs" | sha256sum | cut -c1-12)"
remote_image_hash="$(ssh "$HOST" "cat \$HOME/.config/agent-fleet/worker-image.sha256 2>/dev/null || true")"
if [ "$force" = yes ] || [ "$first_install" = yes ] || [ "$image_hash" != "$remote_image_hash" ] \
  || ! ssh "$HOST" "docker image inspect fleet-worker:latest >/dev/null 2>&1"; then
  echo "building worker image fleet-worker:${image_hash} (was ${remote_image_hash:-none})..."
  stage="$(mktemp -d)"
  trap 'rm -rf "$stage"' EXIT
  git -C "$ROOT" archive --prefix=worker-image/ HEAD:controller/worker-image | tar -C "$stage" -xf -
  git -C "$ROOT" show HEAD:bin/vapula > "$stage/worker-image/vapula"
  if ! git clone --quiet --bare "$EYESOL8_REPO" "$stage/eyesol8.git" \
    || ! git -C "$stage/eyesol8.git" archive --prefix=worker-image/eyesol8/ "$EYESOL8_REV" | tar -C "$stage" -xf -; then
    echo "could not fetch Eyesol8 ${EYESOL8_REV} from ${EYESOL8_REPO}; the worker image needs it" >&2
    exit 1
  fi
  mkdir -p "$stage/worker-image/arc-src"
  if [ -n "$ARC_REPO" ]; then
    if ! git clone --quiet --bare "$ARC_REPO" "$stage/arc.git" \
      || ! git -C "$stage/arc.git" archive --prefix=worker-image/arc-src/ "$ARC_REV" | tar -C "$stage" -xf -; then
      echo "could not fetch Arc ${ARC_REV} from ${ARC_REPO}" >&2
      exit 1
    fi
  fi
  remote_ctx="/tmp/vapula-worker-image-${image_hash}"
  tar -C "$stage/worker-image" -cf - . | ssh "$HOST" "rm -rf ${remote_ctx} && mkdir -p ${remote_ctx} && tar -C ${remote_ctx} -xf -"
  if ! ssh "$HOST" "docker build -q -t fleet-worker:${image_hash} --label ${FLEET_IMAGE_LABEL} ${remote_ctx} >/dev/null; rc=\$?; rm -rf ${remote_ctx}; exit \$rc"; then
    echo "worker image build failed on ${HOST}; fleet-worker:latest is unchanged" >&2
    exit 1
  fi
  new_image="fleet-worker:${image_hash}"
else
  echo "fleet-worker: unchanged (${image_hash}), skipping build"
  new_image=""
fi

# Smoke the image workers will run (Python/Node/LikeC4/OpenCode/.NET offline)
# before it becomes fleet-worker:latest.
smoke_image="${new_image:-fleet-worker:latest}"
if ssh "$HOST" "docker image inspect ${smoke_image} >/dev/null 2>&1"; then
  ssh "$HOST" "docker run --rm --network=none --user \$(id -u):\$(id -g) --entrypoint sh ${smoke_image} \
    -c 'python3 -c \"import yaml, jsonschema, pytest\" && node -e \"require(\\\"os\\\").userInfo()\" && likec4 --version >/dev/null && opencode --version >/dev/null && dotnet --info >/dev/null'"
  echo "${smoke_image}: offline smoke ok ($(ssh "$HOST" "docker run --rm --entrypoint opencode ${smoke_image} --version") opencode)"
else
  echo "warning: ${smoke_image} not present on ${HOST}" >&2
fi

# 1a. Run the real provider programs with the new build and image before
# either goes live (vap-pt2ww): the new image is not yet fleet-worker:latest
# and the new release is not yet current. Only a change that could affect how
# a provider is driven is checked, at most 4 checks a day. Exit 10 keeps the
# old version live; any other failure of the check itself only warns.
# Skip it for an urgent repair with [skip provider check] in a commit message,
# or FLEET_SKIP_PROVIDER_CHECK=yes.
SKIP_CHECK="${FLEET_SKIP_PROVIDER_CHECK:-$(read_env_key "$install_config" FLEET_SKIP_PROVIDER_CHECK)}"
checked_commit="$(ssh "$HOST" "cat \$HOME/.config/agent-fleet/provider-check.commit 2>/dev/null || true")"
staged_release=""
checked_pointer=advance # keep: these changes wait for a check that can run
if [ -n "$checked_commit" ] && git -C "$ROOT" cat-file -e "${checked_commit}^{commit}" 2>/dev/null; then
  changed="$(git -C "$ROOT" diff --name-only "$checked_commit" HEAD)"
  messages="$(git -C "$ROOT" log --format=%B "${checked_commit}..HEAD")"
else
  changed="go/go.mod" # no record of what was checked: every provider
  messages="$(git -C "$ROOT" log -1 --format=%B)"
fi
# A broker change can only be checked once the new broker runs (deploy_broker).
changed="$(printf '%s\n' "$changed" | grep -Ev '^go/(internal/broker|cmd/vapula-broker)/' | grep -E '^(go/|controller/worker-image/|bin/vapula$)' | paste -sd, - || true)"
check_flags=""
[ -z "$new_image" ] || check_flags="-image-changed"
if [ "$first_install" = yes ]; then
  echo "provider check: not on a first install"
elif [ "$SKIP_CHECK" = yes ] || [[ "$messages" == *"[skip provider check]"* ]]; then
  echo "provider check: SKIPPED on request"
  SKIP_CHECK=yes
elif [ -n "$changed" ] || [ -n "$new_image" ]; then
  "$ROOT/scripts/deploy-go.sh" --host "$HOST" --stage-only
  staged_release="$(git -C "$ROOT" rev-parse --short=12 HEAD)"
  build="$(git -C "$ROOT" rev-parse HEAD:go | cut -c1-12)-${image_hash}"
  check_rc=0
  run_provider_check "agent-fleet/releases/${staged_release}/bin" -changed "$changed" $check_flags \
    -image "${new_image:-fleet-worker:latest}" -build "$build" \
    -old-bin "\$HOME/agent-fleet/current/bin/vapula-providercheck" || check_rc=$?
  if [ "$check_rc" = 10 ]; then
    [ -z "$new_image" ] || ssh "$HOST" "docker rmi ${new_image} >/dev/null" || true
    echo "refusing to deploy: the provider check failed on this build; the old version stays live" >&2
    exit 1
  fi
  if [ "$check_rc" != 0 ]; then
    checked_pointer=keep
    [ "$check_rc" = 11 ] || echo "warning: the provider check did not run (exit ${check_rc}); deploying unchecked" >&2
  fi
fi

if [ -n "$new_image" ]; then
  # Keep the replaced image as previous, unless a forced rebuild produced the
  # same image; the build tag is dropped so only latest and previous remain.
  ssh "$HOST" "old=\$(docker image inspect -f '{{.Id}}' fleet-worker:latest 2>/dev/null || true); \
    new=\$(docker image inspect -f '{{.Id}}' ${new_image}); \
    { [ -z \"\$old\" ] || [ \"\$old\" = \"\$new\" ] || docker tag fleet-worker:latest fleet-worker:previous; } \
    && docker tag ${new_image} fleet-worker:latest && docker rmi ${new_image} >/dev/null \
    && mkdir -p \$HOME/.config/agent-fleet && printf '%s\n' '${image_hash}' > \$HOME/.config/agent-fleet/worker-image.sha256"
  echo "fleet-worker:latest is now ${new_image} (rollback: docker tag fleet-worker:previous fleet-worker:latest)"
fi

# 1b. Prune what earlier builds left (vap-ygek.15.3). The image that was
# previous before this deploy is now untagged; dangling images carrying the
# fleet label go. BuildKit cache records carry no labels, so the builder
# prune runs only when the install configuration sets
# FLEET_DOCKER_PRUNE_BUILD_CACHE=yes, for a host whose Docker serves the
# fleet alone. It removes records unused for FLEET_BUILD_CACHE_AGE (an age,
# not a size: the build that just ran used every record the next one needs).
# --all includes pulled base layers; each pass frees only records whose
# children went in an earlier one, hence three. A failed prune only warns.
PRUNE_BUILD_CACHE="${FLEET_DOCKER_PRUNE_BUILD_CACHE:-$(read_env_key "$install_config" FLEET_DOCKER_PRUNE_BUILD_CACHE)}"
BUILD_CACHE_AGE="${FLEET_BUILD_CACHE_AGE:-168h}"
prune="docker image prune -f --filter label=${FLEET_IMAGE_LABEL} >/dev/null"
if [ "$PRUNE_BUILD_CACHE" = yes ]; then
  prune_cache="docker builder prune -f --all --filter until=${BUILD_CACHE_AGE} >/dev/null"
  prune="${prune} && ${prune_cache} && ${prune_cache} && ${prune_cache}"
fi
ssh "$HOST" "{ ${prune}; } || echo 'could not prune the fleet images or build cache' >&2" \
  || echo "warning: could not prune Docker on ${HOST}" >&2

# 1c. Build and atomically deploy Go binaries via release symlink swap, but
# only when what vapulad runs changed: the Go sources (go/) or its unit. The UI
# is read from disk on every request and the worker image is taken when a job
# starts, so neither needs a restart. A merge that touches only docs, the
# runner or the worker image leaves vapulad and its running jobs alone.
# The install's API client policy (vap-g8kk): FLEET_API_CLIENTS_FILE names an
# api-clients.json on the deploying machine, kept in the install's own
# versioned repository. It holds no secrets: token hashes stay in config.json
# on the host. A change to it restarts vapulad like a code change does.
API_CLIENTS_FILE="${FLEET_API_CLIENTS_FILE:-$(read_env_key "$install_config" FLEET_API_CLIENTS_FILE)}"
api_clients_hash=""
if [ -n "$API_CLIENTS_FILE" ]; then
  if [ ! -f "$API_CLIENTS_FILE" ]; then
    echo "refusing to deploy: FLEET_API_CLIENTS_FILE ${API_CLIENTS_FILE} does not exist" >&2
    exit 1
  fi
  api_clients_hash="$(sha256sum < "$API_CLIENTS_FILE" | cut -c1-12)"
fi
# The workers' read-only forge catalog in vapulad (vap-y6sk), written to the
# host as vapulad-catalog.env (scripts/catalog-env.sh checks the values and
# drops a trailing comment). Its owners are the install configuration's
# FLEET_CATALOG_OWNERS: the deploying machine's, else the host's install.env,
# the list the retired Python fleet-catalog.service served; it is carried,
# never widened. It listens on VAPULA_CATALOG_LISTEN, by default port 8794 on
# the host's docker0 address; VAPULA_CATALOG_LISTEN=off turns it off. A
# missing or refused value leaves the catalog off with a warning and never
# stops the deploy. A change restarts vapulad.
CATALOG_OWNERS="${FLEET_CATALOG_OWNERS:-$(read_env_key "$install_config" FLEET_CATALOG_OWNERS)}"
if [ -z "$CATALOG_OWNERS" ]; then
  CATALOG_OWNERS="$(ssh "$HOST" "grep -m1 '^FLEET_CATALOG_OWNERS=' \$HOME/.config/agent-fleet/install.env 2>/dev/null || true")"
  CATALOG_OWNERS="${CATALOG_OWNERS#FLEET_CATALOG_OWNERS=}"
fi
CATALOG_LISTEN="${VAPULA_CATALOG_LISTEN:-$(read_env_key "$install_config" VAPULA_CATALOG_LISTEN)}"
docker0_addr="$(ssh "$HOST" "ip -4 -o addr show docker0 2>/dev/null | awk '{print \$4}' | cut -d/ -f1 | head -n1" || true)"
if [ -z "$CATALOG_LISTEN" ] && [ -n "$docker0_addr" ]; then
  CATALOG_LISTEN="${docker0_addr}:8794"
fi
catalog_env="$(bash "$SRC/scripts/catalog-env.sh" "$CATALOG_OWNERS" "$CATALOG_LISTEN" "$docker0_addr")"
CATALOG_LISTEN="$(printf '%s\n' "$catalog_env" | sed -n 's/^VAPULA_CATALOG_LISTEN=//p')"
vapulad_hash="$({ git -C "$ROOT" rev-parse HEAD:go HEAD:controller/systemd/vapula.service; \
  [ -z "$api_clients_hash" ] || echo "api-clients ${api_clients_hash}"; \
  [ -z "$catalog_env" ] || printf 'catalog %s\n' "$catalog_env"; } | sha256sum | cut -c1-12)"
remote_vapulad_hash="$(ssh "$HOST" "cat \$HOME/.config/agent-fleet/vapulad.sha256 2>/dev/null || true")"
restart_vapulad=yes
if [ "$force" != yes ] && [ "$first_install" != yes ] && [ "$vapulad_hash" = "$remote_vapulad_hash" ] \
  && ssh "$HOST" "systemctl --user is-active --quiet vapula.service"; then
  restart_vapulad=no
fi
if [ "$restart_vapulad" = yes ]; then
  if [ -z "$staged_release" ]; then
    "$ROOT/scripts/deploy-go.sh" --host "$HOST" --stage-only
    staged_release="$(git -C "$ROOT" rev-parse --short=12 HEAD)"
  fi
  # A vapulad that cannot read the host's config.json refuses every login
  # (vap-b9dfp), so the staged release reads it before it goes live.
  if ! ssh "$HOST" "\$HOME/agent-fleet/releases/${staged_release}/bin/vapula config check"; then
    echo "refusing to deploy: the new vapulad would not accept config.json on ${HOST}; nothing was switched" >&2
    exit 1
  fi
  "$ROOT/scripts/deploy-go.sh" --host "$HOST" --switch-only
  if [ -n "$API_CLIENTS_FILE" ]; then
    # Checked on the host with the vapula just deployed, the same parser
    # vapulad uses, before it replaces the live file. A refused file stops the
    # deploy before vapulad restarts, and the live file stays as it was.
    scp -q "$API_CLIENTS_FILE" "$HOST:/tmp/vapula-api-clients.json"
    if ! ssh "$HOST" "mkdir -p \$HOME/.config/vapula \
      && \$HOME/agent-fleet/current/bin/vapula api-clients check /tmp/vapula-api-clients.json \
      && install -m 0600 /tmp/vapula-api-clients.json \$HOME/.config/vapula/api-clients.json.next \
      && mv -f \$HOME/.config/vapula/api-clients.json.next \$HOME/.config/vapula/api-clients.json; \
      rc=\$?; rm -f /tmp/vapula-api-clients.json; exit \$rc"; then
      echo "refusing to deploy: ${API_CLIENTS_FILE} was refused; vapulad was not restarted" >&2
      exit 1
    fi
  fi
fi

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

# 2b. The runner bundle (vap-mqap): the runner code and run images' build
# contexts this commit has, packed with their hashes into
# ~/agent-fleet/runner-bundle on the host (vapulad's compute.runner_bundle_dir
# default). vapulad compares each pool host's reported hashes with them, so
# `vapula pool list` shows a host that runs an older runner as stale. Packed
# from a clean export of HEAD, so local edits never reach the pool.
runner_stage="$(mktemp -d)"
git -C "$ROOT" archive HEAD:runner | tar -C "$runner_stage" -xf -
runner_hash="$(PYTHONPATH="$runner_stage" python3 -m vapula_runner.bundle pack "$runner_stage" "$runner_stage.tar.gz")"
runner_images_hash="$(PYTHONPATH="$runner_stage" python3 -m vapula_runner.bundle images-hash "$runner_stage")"
remote_runner_hash="$(ssh "$HOST" "cat \$HOME/agent-fleet/runner-bundle/runner.sha256 2>/dev/null || true")"
if [ "$force" = yes ] || [ "$runner_hash" != "$remote_runner_hash" ]; then
  ssh "$HOST" "mkdir -p \$HOME/agent-fleet/runner-bundle && cat > \$HOME/agent-fleet/runner-bundle/runner.tar.gz.next" < "$runner_stage.tar.gz"
  ssh "$HOST" "cd \$HOME/agent-fleet/runner-bundle && mv -f runner.tar.gz.next runner.tar.gz \
    && printf '%s\n' '${runner_images_hash}' > images.sha256 && printf '%s\n' '${runner_hash}' > runner.sha256"
  echo "runner bundle: updated (${runner_hash:0:12})"
else
  echo "runner bundle: unchanged (${runner_hash:0:12})"
fi
rm -rf "$runner_stage" "$runner_stage.tar.gz"

# 2c. Retire the old Python controller's fleet-settings.json once vapulad has
# its own settings.json (vap-mozx). Renamed, never deleted; a later deploy
# finds nothing to do. A failure only warns.
ssh "$HOST" "bash -s" < "$SRC/scripts/retire-legacy-settings.sh" \
  || echo "warning: could not retire the legacy settings file on ${HOST}" >&2

# 2d. Keep the newest VAPULA_KEEP_RELEASES Go releases (default 5) and the
# live one; deploy-go.sh adds one each time vapulad is rebuilt (vap-mzco).
# Run on every deploy, so a backlog clears without a vapulad change. A failure
# only warns.
KEEP_RELEASES="${VAPULA_KEEP_RELEASES:-$(read_env_key "$install_config" VAPULA_KEEP_RELEASES)}"
KEEP_RELEASES="${KEEP_RELEASES:-5}"
case "$KEEP_RELEASES" in
  ''|*[!0-9]*|0) echo "warning: VAPULA_KEEP_RELEASES must be a whole number of 1 or more; old releases are kept" >&2 ;;
  *) ssh "$HOST" "bash -s -- ${KEEP_RELEASES}" < "$SRC/scripts/prune-releases.sh" \
       || echo "warning: could not remove old releases on ${HOST}" >&2 ;;
esac

write_deployed_json() {
  local status="$1" pending_json="$2"
  local full_sha branch dirty now_utc payload
  full_sha="$(git -C "$ROOT" rev-parse HEAD)"
  branch="$(git -C "$ROOT" rev-parse --abbrev-ref HEAD)"
  dirty="false"
  if [ -n "$(git -C "$ROOT" status --porcelain)" ]; then dirty="true"; fi
  now_utc="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  payload="{\"commit\": \"${full_sha}\", \"branch\": \"${branch}\", \"dirty\": ${dirty}, \"deployed_at\": \"${now_utc}\", \"status\": \"${status}\", \"staged\": {\"commit\": \"${full_sha}\", \"branch\": \"${branch}\", \"dirty\": ${dirty}, \"deployed_at\": \"${now_utc}\"}, \"active\": {\"commit\": \"${full_sha}\", \"branch\": \"${branch}\", \"dirty\": ${dirty}, \"status\": \"running\", \"verified_at\": \"${now_utc}\"}, \"pending_restarts\": ${pending_json}}"
  [ "$checked_pointer" = keep ] \
    || ssh "$HOST" "mkdir -p \$HOME/.config/agent-fleet && printf '%s\n' '${full_sha}' > \$HOME/.config/agent-fleet/provider-check.commit"
  ssh "$HOST" "mkdir -p \$HOME/agent-fleet/controller && printf '%s\n' '${payload}' > \$HOME/agent-fleet/controller/DEPLOYED.json && printf '%s\n' '${payload}' > \$HOME/agent-fleet/current/DEPLOYED.json"
}

# 4. Install Go vapula.service unit and restart it, when step 1c deployed.
# Run the Go credential broker (vapula-broker.service) when its code or unit
# changed, or it is not running yet (vap-4tf6.4). It saves its grants, so a
# restart keeps running jobs' grants. The first switch from the Python
# fleet-broker.service waits until no running worker holds an old grant
# (scripts/broker-switch.sh); until then each deploy tries again. Runs last,
# so a broker failure never stops the rest of the deploy; a build that failed
# is not retried until the broker changes again or --force.
broker_failed=no
deploy_broker() {
  local hash remote failed rc=0
  hash="$(git -C "$ROOT" rev-parse HEAD:go/internal/broker HEAD:go/cmd/vapula-broker HEAD:go/internal/config \
    HEAD:go/go.mod HEAD:controller/systemd/vapula-broker.service HEAD:controller/scripts/broker-switch.sh | sha256sum | cut -c1-12)"
  remote="$(ssh "$HOST" "cat \$HOME/.config/agent-fleet/vapula-broker.sha256 2>/dev/null || true")"
  failed="$(ssh "$HOST" "cat \$HOME/.config/agent-fleet/vapula-broker.failed 2>/dev/null || true")"
  if [ "$force" != yes ] && [ "$first_install" != yes ] && [ "$hash" = "$remote" ] \
    && ssh "$HOST" "systemctl --user is-active --quiet vapula-broker.service"; then
    echo "vapula-broker: unchanged (${hash}), not restarted"
    return 0
  fi
  if [ "$force" != yes ] && [ "$hash" = "$failed" ]; then
    echo "vapula-broker: ${hash} failed before; not retried (deploy.sh --force retries it)" >&2
    broker_failed=yes
    return 0
  fi
  scp -q "$SRC/systemd/vapula-broker.service" "$HOST:/tmp/vapula-broker.service"
  scp -q "$SRC/scripts/broker-switch.sh" "$HOST:/tmp/vapula-broker-switch.sh"
  ssh "$HOST" "mkdir -p \$HOME/.config/systemd/user \
    && install -m 0644 /tmp/vapula-broker.service \$HOME/.config/systemd/user/vapula-broker.service \
    && rm -f /tmp/vapula-broker.service"
  ssh "$HOST" "bash /tmp/vapula-broker-switch.sh; rc=\$?; rm -f /tmp/vapula-broker-switch.sh; exit \$rc" || rc=$?
  case "$rc" in
    0) ssh "$HOST" "mkdir -p \$HOME/.config/agent-fleet && printf '%s\n' '${hash}' > \$HOME/.config/agent-fleet/vapula-broker.sha256 \
         && rm -f \$HOME/.config/agent-fleet/vapula-broker.failed"
       # Only an alert: there is no old broker left to compare with.
       if [ -n "$remote" ] && [ "$hash" != "$remote" ] && [ "$first_install" != yes ] && [ "$SKIP_CHECK" != yes ]; then
         run_provider_check agent-fleet/current/bin -changed go/internal/broker/proxy.go \
           || echo "warning: the provider check after the broker restart did not run" >&2
       fi ;;
    3) echo "vapula-broker: switch pending; the Python broker keeps serving" ;;
    *) echo "vapula-broker: failed (exit ${rc}); see journalctl --user -u vapula-broker on ${HOST}" >&2
       ssh "$HOST" "mkdir -p \$HOME/.config/agent-fleet && printf '%s\n' '${hash}' > \$HOME/.config/agent-fleet/vapula-broker.failed"
       broker_failed=yes ;;
  esac
}

# The Python fleet-catalog.service ran from the pre-Go checkout until
# vapulad's catalog had served a real job (vap-y6sk). A host that still has
# its unit gets it stopped and removed, with the catalog.env it wrote, on
# every deploy, whether or not vapulad restarts.
ssh "$HOST" "if [ -f \$HOME/.config/systemd/user/fleet-catalog.service ]; then \
    systemctl --user disable --now fleet-catalog.service; \
    rm -f \$HOME/.config/systemd/user/fleet-catalog.service \$HOME/.config/agent-fleet/catalog.env; \
    systemctl --user daemon-reload; echo 'retired fleet-catalog.service'; fi"

# agy runs only in the worker image, at the build its Dockerfile pins. The
# host copy the retired Python broker ran updated itself and fell out of step
# with the image (vap-mcxm), so each deploy removes it.
ssh "$HOST" "rm -f \$HOME/agent-fleet/bin/agy \$HOME/agent-fleet/bin/agy.*.old"

# bd 1.4 no longer reads a workspace's port file for a server on another
# machine. dolt.port in the account's own bd config covers every workspace on
# the host; bd 1.3 accepts it too. Only with a shared beads server.
beads_setting() { # KEY: environment, then install config, then the host's install.env
  local value="${!1:-$(read_env_key "$install_config" "$1")}"
  [ -n "$value" ] || value="$(ssh "$HOST" "sed -n 's/^$1=//p' \$HOME/.config/agent-fleet/install.env 2>/dev/null | head -n1")"
  printf '%s' "$value"
}
if [ -n "$(beads_setting BEADS_SERVER_HOST)" ]; then
  beads_port="$(beads_setting BEADS_SERVER_PORT)"
  ssh "$HOST" "sh -s -- ${beads_port:-3307}" < "$SRC/scripts/bd-user-port.sh"
fi

if [ "$restart_vapulad" = no ]; then
  echo "vapulad: unchanged (${vapulad_hash}), not restarted"
  # The running vapulad is built from this commit's go/ tree, so this commit is
  # what is active; Jenkins checks the stamp names it (vap-1i4j).
  write_deployed_json "active" "[]"
  deploy_broker
  [ "$broker_failed" = no ] || exit 1
  exit 0
fi
scp -q "$SRC/systemd/vapula.service" "$HOST:/tmp/vapula.service"
ssh "$HOST" "mkdir -p \$HOME/.config/systemd/user \
  && install -m 0644 /tmp/vapula.service \$HOME/.config/systemd/user/vapula.service \
  && rm -f /tmp/vapula.service \
  && systemctl --user daemon-reload \
  && systemctl --user enable vapula.service"
if [ -n "$catalog_env" ]; then
  printf '%s\n' "$catalog_env" | ssh "$HOST" "umask 077 && mkdir -p \$HOME/.config/agent-fleet \
    && cat > \$HOME/.config/agent-fleet/vapulad-catalog.env.next \
    && mv -f \$HOME/.config/agent-fleet/vapulad-catalog.env.next \$HOME/.config/agent-fleet/vapulad-catalog.env"
else
  ssh "$HOST" "rm -f \$HOME/.config/agent-fleet/vapulad-catalog.env"
fi


# Running jobs are not waited for: their agents keep working in their worker
# containers and the restarted vapulad reattaches them.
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
ssh "$HOST" "printf '%s\n' '${vapulad_hash}' > \$HOME/.config/agent-fleet/vapulad.sha256"
echo "vapula: deployed and healthy on ${HOST} (HTTP 200)"
if [ -n "$catalog_env" ]; then
  # Only a warning: vapulad runs without the catalog (no catalog-token, for one).
  catalog_health="$(ssh "$HOST" "curl -sS -m 5 http://${CATALOG_LISTEN}/health" 2>/dev/null || true)"
  if [[ "$catalog_health" == *'"ok": true'* ]]; then
    echo "catalog: answering on ${CATALOG_LISTEN}"
  else
    echo "warning: catalog not answering on ${CATALOG_LISTEN}; see journalctl --user -u vapula | grep 'catalog off' on ${HOST}" >&2
  fi
fi
deploy_broker
[ "$broker_failed" = no ] || exit 1
