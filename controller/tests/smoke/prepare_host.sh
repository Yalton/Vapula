#!/usr/bin/env bash
# Prepare the smoke test's throwaway Debian 12 host as controller/README.md
# ("1. Prepare the accounts, network, and tools", "The host" and "Sudo on the
# host") tells an operator to. clean_install.sh copies this into the host
# container and runs it there as root:
#
#   prepare_host.sh ACCOUNT AUTHORIZED_KEY_FILE GITEA_CA_FILE
#
# Two steps are the smoke test's own, not the README's: the deploying
# machine's key is authorized for ACCOUNT, and the throwaway Gitea's
# self-signed certificate is trusted system-wide (a real Gitea has a real one).
#
# SMOKE_SYSBOX=stub (the default) registers a placeholder sysbox-runc runtime
# that refuses to run, so deploy.sh's Sysbox step reports it present and skips
# the install: Sysbox cannot run nested inside this container, and only live
# checks use it, never a direct job. SMOKE_SYSBOX=real leaves it to deploy.sh.
set -euo pipefail

account="${1:?usage: prepare_host.sh ACCOUNT AUTHORIZED_KEY_FILE GITEA_CA_FILE}"
key_file="${2:?}"
ca_file="${3:?}"
BD_VERSION=1.3.0
BD_SHA256=2f92b904ecf35b607e44dc5c39229173af69c54f1183e8d709f1773540cdcf3b
export DEBIAN_FRONTEND=noninteractive

step() { printf '\n== host: %s\n' "$*"; }

step "README packages"
apt-get update -q
apt-get install -y -q git curl jq python3 iproute2 iptables

step "Docker Engine and the Compose v2 plugin from Docker's Debian packages"
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc
. /etc/os-release
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian ${VERSION_CODENAME} stable" \
  > /etc/apt/sources.list.d/docker.list
# docker0 at Docker's usual 172.17.0.1, which install.env's FLEET_DOCKER_HOST_IP
# names; written before the package starts dockerd.
mkdir -p /etc/docker
if [ "${SMOKE_SYSBOX:-stub}" = stub ]; then
  cat > /usr/local/bin/sysbox-runc-smoke-stub <<'SH'
#!/bin/sh
echo "sysbox-runc is a placeholder in the Vapula clean-install smoke test" >&2
exit 1
SH
  chmod 0755 /usr/local/bin/sysbox-runc-smoke-stub
  echo '{"bip": "172.17.0.1/16", "runtimes": {"sysbox-runc": {"path": "/usr/local/bin/sysbox-runc-smoke-stub"}}}' \
    > /etc/docker/daemon.json
else
  echo '{"bip": "172.17.0.1/16"}' > /etc/docker/daemon.json
fi
apt-get update -q
apt-get install -y -q docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
systemctl enable --now docker.service
for _ in $(seq 30); do docker info >/dev/null 2>&1 && break; sleep 2; done
docker info --format 'docker {{.ServerVersion}}, storage {{.Driver}}, cgroup {{.CgroupVersion}}'

step "the fleet account ${account}"
id "$account" >/dev/null 2>&1 || useradd -m -s /bin/bash "$account"
usermod -aG docker "$account"
loginctl enable-linger "$account"
home="$(getent passwd "$account" | cut -d: -f6)"
install -d -m 0700 -o "$account" -g "$account" "$home/.ssh"
install -m 0600 -o "$account" -g "$account" "$key_file" "$home/.ssh/authorized_keys"

step "uv, with its installer, as ${account}"
sudo -u "$account" -H sh -c 'curl -LsSf https://astral.sh/uv/install.sh | sh'
sudo -u "$account" -H "$home/.local/bin/uv" --version

step "bd ${BD_VERSION} release binary at ~/.local/bin/bd"
work="$(mktemp -d)"
curl -fsSL -o "$work/bd.tar.gz" \
  "https://github.com/gastownhall/beads/releases/download/v${BD_VERSION}/beads_${BD_VERSION}_linux_amd64.tar.gz"
echo "${BD_SHA256}  $work/bd.tar.gz" | sha256sum -c --quiet -
tar -C "$work" -xzf "$work/bd.tar.gz" bd
install -D -m 0755 -o "$account" -g "$account" "$work/bd" "$home/.local/bin/bd"
rm -rf "$work"
sudo -u "$account" -H "$home/.local/bin/bd" --version
sudo -u "$account" -H "$home/.local/bin/bd" metrics off >/dev/null 2>&1 || true

step "the README's sudoers file"
cat > /etc/sudoers.d/vapula.tmp <<SUDOERS
# Vapula fleet account. Replace "fleet" with the account's name.
Cmnd_Alias VAPULA_UNITS  = /usr/local/sbin/vapula-firewall, \\
                           /usr/local/sbin/beads-firewall, /usr/bin/chown
Cmnd_Alias VAPULA_DEPLOY = /usr/bin/install, /usr/bin/bash, \\
                           /usr/bin/rm -f /usr/local/sbin/messenger-firewall
${account} ALL=(root) NOPASSWD: VAPULA_UNITS, VAPULA_DEPLOY
SUDOERS
chmod 0440 /etc/sudoers.d/vapula.tmp
visudo -cf /etc/sudoers.d/vapula.tmp
mv /etc/sudoers.d/vapula.tmp /etc/sudoers.d/vapula

step "trust the throwaway Gitea's certificate (smoke test only)"
install -m 0644 "$ca_file" /usr/local/share/ca-certificates/vapula-smoke-gitea.crt
update-ca-certificates >/dev/null

echo "host prepared"
