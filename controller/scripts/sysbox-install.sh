#!/usr/bin/env bash
# Install the Sysbox runtime that live checks run their Docker-in-Docker
# sandboxes under (vap-cxyn.9), registered as sysbox-runc beside Docker's
# default runc, which stays the default. Run as root by deploy.sh with a
# private directory to download into. Idempotent: once `docker info` lists
# sysbox-runc it does nothing.
#
# The sysbox-ce package's postinst adds "bip": "172.20.0.1/16" and a
# 172.25.0.0/16 address pool to daemon.json and restarts Docker unless both keys
# are already set, and refuses to install at all while any container exists.
# On devhost that would move docker0 off 172.17.0.1 (search, the catalog and
# Vapula's worker listener all live there) onto fleet-workers' 172.20.0.0/16.
# So both keys are written first with the values Docker uses today: docker0's
# current address and Docker's built-in local pools (moby v29
# libnetwork/ipamutils). The postinst then only adds the runtime and sends
# dockerd SIGHUP, which reloads runtimes without stopping a container.
#
# Prints exactly one status line on stdout:
#   sysbox: present            already registered; nothing done
#   sysbox: installed VERSION  installed and verified
#   sysbox: skipped: REASON    not installed; nothing on the host was changed
# Anything else (a failed install or verification) exits non-zero.
set -euo pipefail

VERSION=0.7.1
URL="https://github.com/nestybox/sysbox/releases/download/v${VERSION}/sysbox-ce_${VERSION}.linux_amd64.deb"
# tests only: sudo resets the environment
SHA256="${SYSBOX_SHA256:-9d6d5484f980d0a17f86c492c1262015c2afb66280bdb97215b79fde6a0261c5}"
DAEMON_JSON="${SYSBOX_DAEMON_JSON:-/etc/docker/daemon.json}"
DOCKER_ROOT="${SYSBOX_DOCKER_ROOT:-/var/lib/docker}"
# devhost's disk was 81% full when this was written (vap-74wp). The package is
# small; the headroom is for the engine images the live checks pull.
MIN_FREE_KB=$((5 * 1024 * 1024))
POOLS='[{"base":"172.17.0.0/16","size":16},{"base":"172.18.0.0/16","size":16},
        {"base":"172.19.0.0/16","size":16},{"base":"172.20.0.0/14","size":16},
        {"base":"172.24.0.0/14","size":16},{"base":"172.28.0.0/14","size":16},
        {"base":"192.168.0.0/16","size":20}]'

fail() {
  echo "sysbox-install: $*" >&2
  exit 1
}

stage="${1:?usage: sysbox-install.sh DOWNLOAD_DIR}"

registered() {
  docker info --format '{{json .Runtimes}}' | jq -e 'has("sysbox-runc")' >/dev/null
}

if registered; then
  echo "sysbox: present"
  exit 0
fi

free_kb="$(df --output=avail -k "$DOCKER_ROOT" | tail -n 1 | tr -d ' ')"
if [ "$free_kb" -lt "$MIN_FREE_KB" ]; then
  echo "sysbox: skipped: only $((free_kb / 1024 / 1024)) GB free under ${DOCKER_ROOT}, 5 GB needed"
  exit 0
fi

deb="${stage}/sysbox-ce_${VERSION}.linux_amd64.deb"
if ! curl -fsSL --retry 2 -o "$deb" "$URL"; then
  echo "sysbox: skipped: could not download ${URL}"
  exit 0
fi
echo "${SHA256}  ${deb}" | sha256sum -c --quiet - >/dev/null 2>&1 \
  || fail "${deb} does not match the pinned sha256 ${SHA256}; not installed"

bridge="$(ip -4 -o addr show dev docker0 | awk '{print $4; exit}')"
[ -n "$bridge" ] || fail "docker0 has no IPv4 address to keep as Docker's bip"
default_runtime="$(docker info --format '{{.DefaultRuntime}}')"

# Only missing keys are added; a bip or pool list someone set is kept as is.
[ -s "$DAEMON_JSON" ] || { mkdir -p "$(dirname "$DAEMON_JSON")"; echo '{}' > "$DAEMON_JSON"; }
[ -e "${DAEMON_JSON}.pre-sysbox" ] || cp -p "$DAEMON_JSON" "${DAEMON_JSON}.pre-sysbox"
jq --indent 4 --arg bip "$bridge" --argjson pools "$POOLS" '
  (if (.bip // "") == "" then .bip = $bip else . end)
  | (if ((."default-address-pools" // []) | length) == 0
     then ."default-address-pools" = $pools else . end)' "$DAEMON_JSON" > "${DAEMON_JSON}.tmp"
mv "${DAEMON_JSON}.tmp" "$DAEMON_JSON"

DEBIAN_FRONTEND=noninteractive apt-get install -y -q "$deb" >&2 \
  || fail "apt-get could not install ${deb}; daemon.json before this run is ${DAEMON_JSON}.pre-sysbox"

# The postinst's SIGHUP reloads the runtimes asynchronously.
for _ in $(seq 10); do registered && break; sleep 1; done
registered || fail "sysbox-ce ${VERSION} installed, but docker info does not list sysbox-runc"
[ "$(docker info --format '{{.DefaultRuntime}}')" = "$default_runtime" ] \
  || fail "Docker's default runtime is no longer ${default_runtime}"
[ "$(ip -4 -o addr show dev docker0 | awk '{print $4; exit}')" = "$bridge" ] \
  || fail "docker0 is no longer ${bridge}"
echo "sysbox: installed ${VERSION}"
