#!/usr/bin/env bash
# Remote command lines and jq programs are single-quoted on purpose.
# shellcheck disable=SC2016
# Clean-install smoke test: install Vapula on a throwaway Debian 12 host the
# way controller/README.md tells a new operator to, then run one direct job
# through the job API and check that its result persists.
#
#   bash controller/tests/smoke/clean_install.sh
#
# Needs a Docker daemon that may run privileged containers on a cgroup v2
# host, outbound internet (Debian, Docker, npm, PyPI, GitHub and the image
# registries), at least 4 CPUs and about 40 GB free for Docker. Without a
# usable Docker it prints "SKIPPED: ..." and exits 0, so CI on a Docker-less
# runner stays green. It takes 20-60 minutes, most of it building the worker
# image inside the throwaway host.
#
# Everything runs in containers on one private Docker network:
#   HOST      Debian 12, systemd as PID 1, sshd; its own Docker daemon inside
#             (docker-in-docker: privileged, private cgroup namespace,
#             /var/lib/docker and /var/lib/containerd on volumes, since
#             overlayfs cannot stack on the container's own overlay root).
#             prepare_host.sh installs the README's prerequisites and the
#             fleet account.
#   GITEA     gitea/gitea:1.22 over HTTPS with a throwaway certificate (the
#             controller clones and pushes over https://), an administrator
#             (smoke-owner), a scratch repository with one test, and an ops
#             repository. vapula.bootstrap bot makes the bot from the admin
#             token, as the README's simplest path does.
#   DEPLOYER  the "deploying machine": node:22 plus python3, git and ssh,
#             holding a clean clone of the commit under test. It runs
#             deploy.sh --first-install against HOST over ssh.
# A canned OpenAI-compatible model (stub_model.py) runs on HOST at
# docker0:8080, where worker containers reach it. Nothing else stands in for
# the real code: the job is planned, built, verified, reviewed, pushed and
# merged by the deployed controller. This script plays only the scratch
# repository's CI, posting a success status on the pull request head.
#
# Environment:
#   SMOKE_KEEP=1          keep the containers after the run, for debugging
#   SMOKE_SUBNET          the private network's subnet (default 10.213.7.0/24)
#   SMOKE_JOB_TIMEOUT     seconds to wait for the job (default 2700)
#   SMOKE_SYSBOX=real     let deploy.sh install Sysbox (default: a placeholder
#                         runtime; see prepare_host.sh)
set -euo pipefail

skip() {
  echo "SKIPPED: $*"
  echo "::notice title=clean-install smoke test::SKIPPED: $*"
  exit 0
}

if ! command -v docker >/dev/null 2>&1; then
  skip "no Docker on this runner (no docker command)"
fi
if ! docker version --format '{{.Server.Version}}' >/dev/null 2>&1; then
  skip "no Docker on this runner (no reachable Docker daemon)"
fi

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(git -C "$HERE" rev-parse --show-toplevel)"
ID="vapula-smoke-$(date +%s)-$$"
NET="${ID}-net"
HOST_CT="${ID}-host"
GITEA_CT="${ID}-gitea"
DEPLOYER_CT="${ID}-deployer"
VOLUME="${ID}-docker"
CONTAINERD_VOLUME="${ID}-containerd"
HOST_IMAGE="vapula-smoke-host:${ID#vapula-smoke-}"
GITEA_IMAGE=gitea/gitea:1.22
DEPLOYER_IMAGE=node:22-bookworm
SUBNET="${SMOKE_SUBNET:-10.213.7.0/24}"
JOB_TIMEOUT="${SMOKE_JOB_TIMEOUT:-2700}"
ACCOUNT=fleet
FLEET_HOST_NAME=fleet-host.smoke
GITEA_NAME=gitea.smoke
GITEA="https://${GITEA_NAME}:3000"
OWNER="smoke-owner"
SCRATCH="${OWNER}/scratch"
OPS="${OWNER}/fleet-ops"
MODEL="smoke-model"
INSTRUCTION='Add `smoke.txt` at the repository root containing `Vapula smoke OK` followed by a newline. Run the existing tests. Keep the change to that file.'
scratch_dir=""

step() { printf '\n==== %s: %s\n' "$(date -u +%H:%M:%S)" "$*"; }
fail() { echo "SMOKE FAILED: $*" >&2; exit 1; }
secret() { head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24; }
in_host() { docker exec -i "$HOST_CT" "$@"; }
in_deployer() { docker exec -i "$DEPLOYER_CT" "$@"; }
# A command line run on HOST as the fleet account, over the deployer's ssh.
on_fleet() { in_deployer ssh "${ACCOUNT}@${FLEET_HOST_NAME}" "$@"; }
# One Gitea API call with the administrator token: on_gitea METHOD PATH [JSON].
on_gitea() {
  in_deployer curl -fsS --cacert /smoke/tls/cert.pem -H @/smoke/admin-header \
    -H 'Content-Type: application/json' -X "$1" "${GITEA}/api/v1$2" ${3:+--data "$3"}
}
# Copy a path out of one container into a directory of another.
container_copy() { docker cp "$1" - | docker cp - "$2"; }

diagnostics() {
  docker inspect "$HOST_CT" >/dev/null 2>&1 || return 0
  echo "---- diagnostics from the throwaway host" >&2
  in_host journalctl -n 150 --no-pager _SYSTEMD_USER_UNIT=vapula.service >&2 || true
  in_host journalctl -n 60 --no-pager -u vapula-smoke-model.service >&2 || true
  in_host docker ps -a >&2 || true
}

cleanup() {
  status=$?
  [ "$status" -eq 0 ] || diagnostics
  [ -z "$scratch_dir" ] || rm -rf -- "$scratch_dir"
  if [ -n "${SMOKE_KEEP:-}" ]; then
    echo "SMOKE_KEEP: kept ${HOST_CT}, ${GITEA_CT}, ${DEPLOYER_CT}, ${NET}, ${VOLUME} and ${CONTAINERD_VOLUME}" >&2
    exit "$status"
  fi
  docker rm -f -v "$HOST_CT" "$GITEA_CT" "$DEPLOYER_CT" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
  docker volume rm "$VOLUME" "$CONTAINERD_VOLUME" >/dev/null 2>&1 || true
  docker image rm "$HOST_IMAGE" >/dev/null 2>&1 || true
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

[ "$(docker info --format '{{.CgroupVersion}}')" = 2 ] \
  || fail "the Docker host must use cgroup v2 for a systemd container"

step "throwaway network ${NET} (${SUBNET})"
docker network create --subnet "$SUBNET" "$NET" >/dev/null

step "deploying machine (${DEPLOYER_IMAGE})"
docker run -d --name "$DEPLOYER_CT" --network "$NET" "$DEPLOYER_IMAGE" sleep infinity >/dev/null
in_deployer env GITEA_NAME="$GITEA_NAME" bash -euc '
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -q >/dev/null
  apt-get install -y -q openssh-client python3 git curl jq openssl ca-certificates >/dev/null
  git config --global --add safe.directory "*"
  mkdir -p -m 0700 /root/.ssh
  # Gitea runs as its git user, which must read the copied directory.
  mkdir -p -m 0755 /smoke/tls
  ssh-keygen -q -t ed25519 -N "" -f /root/.ssh/id_ed25519
  openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=$GITEA_NAME" \
    -addext "subjectAltName=DNS:$GITEA_NAME" -keyout /smoke/tls/key.pem -out /smoke/tls/cert.pem 2>/dev/null
  # Gitea runs as its git user, which must read the (throwaway) key.
  chmod 0644 /smoke/tls/key.pem
  python3 --version; node --version; npm --version'

step "the commit under test, as a clean clone"
scratch_dir="$(mktemp -d)"
git init -q "$scratch_dir/vapula"
git -C "$scratch_dir/vapula" config receive.shallowUpdate true
git -C "$REPO" push -q "$scratch_dir/vapula" HEAD:refs/heads/smoke-under-test
git -C "$scratch_dir/vapula" checkout -q smoke-under-test
echo "commit $(git -C "$scratch_dir/vapula" rev-parse --short HEAD)"
in_deployer mkdir -p /src
tar -C "$scratch_dir" -cf - vapula | docker cp - "${DEPLOYER_CT}:/src"

step "throwaway Gitea (${GITEA_IMAGE})"
docker create --name "$GITEA_CT" --network "$NET" --network-alias "$GITEA_NAME" \
  -e USER_UID=1000 -e USER_GID=1000 \
  -e GITEA__database__DB_TYPE=sqlite3 \
  -e GITEA__security__INSTALL_LOCK=true \
  -e GITEA__server__PROTOCOL=https \
  -e GITEA__server__DOMAIN="$GITEA_NAME" \
  -e GITEA__server__HTTP_PORT=3000 \
  -e GITEA__server__ROOT_URL="${GITEA}/" \
  -e GITEA__server__CERT_FILE=/tls/cert.pem \
  -e GITEA__server__KEY_FILE=/tls/key.pem \
  -e GITEA__server__DISABLE_SSH=true \
  -e GITEA__service__DISABLE_REGISTRATION=true \
  -e GITEA__repository__DEFAULT_BRANCH=main \
  -e GITEA__actions__ENABLED=false \
  -e GITEA__log__LEVEL=Warn \
  "$GITEA_IMAGE" >/dev/null
container_copy "${DEPLOYER_CT}:/smoke/tls" "${GITEA_CT}:/"
docker start "$GITEA_CT" >/dev/null
for _ in $(seq 60); do
  in_deployer curl -fsS --cacert /smoke/tls/cert.pem "${GITEA}/api/v1/version" >/dev/null 2>&1 && break
  sleep 2
done
in_deployer curl -fsS --cacert /smoke/tls/cert.pem "${GITEA}/api/v1/version" || fail "Gitea did not start"
echo
docker exec -u git "$GITEA_CT" gitea admin user create --username "$OWNER" --password "$(secret)" \
  --email "${OWNER}@example.invalid" --admin --must-change-password=false >/dev/null
admin_token="$(docker exec -u git "$GITEA_CT" gitea admin user generate-access-token --username "$OWNER" \
  --token-name smoke-admin --scopes write:admin,write:repository,read:user --raw | tail -n 1 | tr -d '[:space:]')"
[ -n "$admin_token" ] || fail "Gitea gave no administrator token"
printf 'Authorization: token %s\n' "$admin_token" | in_deployer sh -c 'umask 077; cat > /smoke/admin-header'

step "scratch repository ${SCRATCH} and ops repository ${OPS}"
# Through the admin route: POST /user/repos would need a write:user scope the
# README's administrator token does not have.
for name in scratch fleet-ops; do
  on_gitea POST "/admin/users/${OWNER}/repos" "{\"name\":\"${name}\",\"auto_init\":true,\"default_branch\":\"main\",\"private\":false}" >/dev/null
done
# What the README's "Prove one local job" asks of the scratch repository: tests
# the verifier finds and a .gitignore. Its CI is this script (see below).
add_file() {
  local content
  content="$(printf '%s' "$2" | base64 | tr -d '\n')"
  on_gitea POST "/repos/${SCRATCH}/contents/$1" \
    "{\"branch\":\"main\",\"message\":\"Add $1\",\"content\":\"${content}\"}" >/dev/null
}
add_file .gitignore $'__pycache__/\n*.pyc\n'
add_file .fleet.json $'{"git_authority": {"merge": "agent"}}\n'
add_file .gitea/workflows/ci.yml $'name: ci\non: [pull_request]\njobs:\n  smoke:\n    runs-on: ubuntu-latest\n    steps:\n      - run: true\n'
add_file tests/test_smoke.py $'import unittest\n\n\nclass Smoke(unittest.TestCase):\n    def test_truth(self):\n        self.assertTrue(True)\n\n\nif __name__ == "__main__":\n    unittest.main()\n'

step "throwaway Debian 12 host"
docker build -q -t "$HOST_IMAGE" -f "$HERE/host.Dockerfile" "$HERE" >/dev/null
docker volume create "$VOLUME" >/dev/null
docker volume create "$CONTAINERD_VOLUME" >/dev/null
docker run -d --name "$HOST_CT" --hostname fleet-host --network "$NET" --network-alias "$FLEET_HOST_NAME" \
  --privileged --cgroupns=private --tmpfs /run --tmpfs /run/lock \
  -v "${VOLUME}:/var/lib/docker" -v "${CONTAINERD_VOLUME}:/var/lib/containerd" "$HOST_IMAGE" >/dev/null
for _ in $(seq 60); do
  case "$(in_host systemctl is-system-running 2>/dev/null || true)" in
    running|degraded) break ;;
  esac
  sleep 2
done
in_host systemctl is-active --quiet ssh.service || fail "the host's systemd or sshd did not start"
in_host mkdir -p /root/smoke /opt/vapula-smoke
container_copy "${DEPLOYER_CT}:/root/.ssh/id_ed25519.pub" "${HOST_CT}:/root/smoke"
container_copy "${DEPLOYER_CT}:/smoke/tls/cert.pem" "${HOST_CT}:/root/smoke"
docker cp "$HERE/prepare_host.sh" "${HOST_CT}:/root/smoke/prepare_host.sh"
docker cp "$HERE/stub_model.py" "${HOST_CT}:/opt/vapula-smoke/stub_model.py"
in_host env SMOKE_SYSBOX="${SMOKE_SYSBOX:-stub}" \
  bash /root/smoke/prepare_host.sh "$ACCOUNT" /root/smoke/id_ed25519.pub /root/smoke/cert.pem

step "canned model server on the host's docker0 (${MODEL})"
in_host systemd-run --quiet --unit=vapula-smoke-model --property=Restart=on-failure \
  /usr/bin/python3 /opt/vapula-smoke/stub_model.py --host 0.0.0.0 --port 8080 --model "$MODEL"
for _ in $(seq 15); do in_host curl -fsS http://172.17.0.1:8080/v1/models >/dev/null 2>&1 && break; sleep 1; done
in_host curl -fsS http://172.17.0.1:8080/v1/models || fail "the stub model server did not start"
echo

step "ssh from the deploying machine (the host key accepted once, as the README asks)"
in_deployer bash -euc "
  cat > /root/.ssh/config <<CONFIG
Host ${FLEET_HOST_NAME}
  BatchMode yes
  StrictHostKeyChecking yes
  ServerAliveInterval 30
CONFIG
  ssh-keyscan -t ed25519 ${FLEET_HOST_NAME} > /root/.ssh/known_hosts 2>/dev/null"
on_fleet 'id; docker version --format "docker {{.Server.Version}}"; systemctl --user is-system-running || true'

step "install configuration from install.env.example"
in_deployer env GITEA="$GITEA" HOST="${ACCOUNT}@${FLEET_HOST_NAME}" OWNER="$OWNER" OPS="$OPS" MODEL="$MODEL" \
  python3 - <<'PY'
import os
values = {
    "FLEET_HOST": os.environ["HOST"],
    "GITEA_URL": os.environ["GITEA"],
    "FLEET_CATALOG_OWNERS": os.environ["OWNER"],
    "FLEET_OPS_REPO": os.environ["OPS"],
    "FLEET_OPENCODE_BASE_URL": "http://172.17.0.1:8080/v1",
    "FLEET_OPENCODE_MODEL": os.environ["MODEL"],
}
out = []
with open("/src/vapula/controller/install.env.example") as example:
    for line in example:
        key, sep, _ = line.partition("=")
        out.append(f"{key}={values.pop(key)}\n" if sep and key in values and not line.startswith("#") else line)
if values:
    raise SystemExit(f"install.env.example has no line for {sorted(values)}")
with open("/root/smoke-install.env", "w") as handle:
    handle.writelines(out)
PY
in_deployer bash -euc 'cd /src/vapula/controller \
  && python3 -m fleet.install_config render /root/smoke-install.env --required --first-install'

step "deploy.sh --first-install"
docker exec -i -w /src/vapula -e FLEET_INSTALL_CONFIG=/root/smoke-install.env "$DEPLOYER_CT" \
  bash controller/deploy.sh --first-install

step "bootstrap the bot with the administrator token"
printf '%s\n' "$admin_token" | on_fleet 'umask 077; cat > ~/gitea-admin-token'
on_fleet "cd ~/agent-fleet/controller && python3 -m vapula.bootstrap bot --bot fleet-bot --repo ${SCRATCH} \
  --admin-token-file ~/gitea-admin-token"
on_fleet 'rm -f ~/gitea-admin-token'

step "bootstrap Vapula and start it"
secret | on_fleet 'umask 077; cat > ~/smoke-password'
on_fleet "cd ~/agent-fleet/controller && python3 -m vapula.bootstrap --repo ${SCRATCH} \
  --password-file ~/smoke-password --start"
on_fleet 'rm -f ~/smoke-password; systemctl --user is-active vapula.service fleet-broker.service'

wait_vapula() {
  on_fleet 'for i in $(seq 60); do curl -s -o /dev/null -m 3 http://127.0.0.1:8800/ && exit 0; sleep 2; done; exit 1' \
    || fail "Vapula did not answer on 127.0.0.1:8800"
}

step "job API client"
api_token=""
for _ in $(seq 10); do
  if minted="$(on_fleet "cd ~/agent-fleet/controller && python3 -m vapula.apitoken smoke --contact local \
      --repo ${SCRATCH}")"; then
    api_token="$(tail -n 1 <<<"$minted" | tr -d '[:space:]')"
    break
  fi
  sleep 3  # Vapula writes fleet-settings.json, which the client's contact is checked against, on its first start
done
[[ "$api_token" == vap_* ]] || fail "vapula.apitoken printed no token"
printf 'Authorization: Bearer %s\n' "$api_token" | on_fleet 'umask 077; cat > ~/smoke-api-header'
on_fleet 'systemctl --user restart vapula.service'
wait_vapula
api() {  # api METHOD PATH [JSON], against Vapula on the host's loopback
  on_fleet "curl -fsS -H @\$HOME/smoke-api-header -H 'Content-Type: application/json' -X $1 \
    http://127.0.0.1:8800/api/v1$2 ${3:+--data-binary @-}" <<<"${3:-}"
}
api GET /agents

step "submit one direct job"
body="$(in_deployer jq -cn --arg repo "$SCRATCH" --arg instruction "$INSTRUCTION" \
  '{contact: "local", repo: $repo, instruction: $instruction, client_ref: "clean-install-smoke"}')"
job="$(api POST /jobs "$body")"
job_id="$(in_deployer jq -r .id <<<"$job")"
[[ "$job_id" =~ ^d-[0-9a-f]+$ ]] || fail "the job API gave no job id: ${job}"
echo "job ${job_id}"

step "follow ${job_id} (up to ${JOB_TIMEOUT}s)"
deadline=$(( $(date +%s) + JOB_TIMEOUT ))
last="" posted=""
while :; do
  job="$(api GET "/jobs/${job_id}")"
  read -r state pr <<<"$(in_deployer jq -r '"\(.state) \(.pr_number // "-")"' <<<"$job")"
  seen="${state} pr=${pr} $(in_deployer jq -r '.reason // ""' <<<"$job")"
  [ "$seen" = "$last" ] || { echo "$(date -u +%H:%M:%S) ${seen}"; last="$seen"; }
  case "$state" in
    merged) break ;;
    done|stalled|failed|stopped) fail "job ${job_id} ended ${state}: $(in_deployer jq -r .reason <<<"$job")" ;;
    awaiting-ci)
      # The scratch repository's CI: a success status on the PR head, which
      # is what Vapula waits for before it merges into integration.
      sha="$(on_gitea GET "/repos/${SCRATCH}/pulls/${pr}" | in_deployer jq -r .head.sha)"
      if [ -n "$sha" ] && [ "$sha" != "$posted" ]; then
        on_gitea POST "/repos/${SCRATCH}/statuses/${sha}" \
          '{"state":"success","context":"smoke/ci","description":"clean-install smoke test stands in for CI"}' >/dev/null
        posted="$sha"
        echo "posted a success status on ${sha:0:12}"
      fi ;;
  esac
  [ "$(date +%s)" -lt "$deadline" ] || fail "job ${job_id} still ${state} after ${JOB_TIMEOUT}s"
  sleep 15
done

step "check the persisted result"
on_fleet 'systemctl --user restart vapula.service'
wait_vapula
job="$(api GET "/jobs/${job_id}")"
in_deployer jq -e '.state == "merged" and .done == true and .outcome == "merged" and (.prs | length) >= 1
  and .prs[-1].state == "merged"' <<<"$job" >/dev/null \
  || fail "after a restart Vapula reports ${job_id} as: ${job}"
smoke="$(on_gitea GET "/repos/${SCRATCH}/raw/smoke.txt?ref=integration")" \
  || fail "integration has no smoke.txt"
[ "$smoke" = "Vapula smoke OK" ] || fail "integration's smoke.txt holds '${smoke}'"
echo "job ${job_id} merged $(in_deployer jq -r '.prs[-1].pr_url' <<<"$job") into integration"
echo "SMOKE PASSED"
