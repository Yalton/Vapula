#!/usr/bin/env bash
# Deploy the fleet scanner to the path the Canvas automation actually executes.
# That path is ~/.openhands (dotted) and NOT ~/openhands; deploying to the latter
# silently does nothing, which cost a full evening on 2026-09-10.
set -euo pipefail

HOST="${FLEET_HOST:-yalt@192.168.1.154}"
DEST='$HOME/agent-fleet/controller'
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Derived, never hardcoded: a list written by hand silently omits a module the
# scanner imports, and the scan then dies in the container while every local
# test passes. fleet/merge.py and fleet/project.py were both missed this way.
files=("agent-fleet-scan.py" "agent-fleet-watchdog.py")
while IFS= read -r module; do
  files+=("${module#"$SRC"/}")
done < <(find "$SRC/fleet" -name '*.py' -type f | sort)
while IFS= read -r module; do
  files+=("${module#"$SRC"/}")
done < <(find "$SRC/broker" -name '*.py' -type f | sort)
while IFS= read -r module; do
  files+=("${module#"$SRC"/}")
done < <(find "$SRC/messenger" -name '*.py' -type f | sort)

# Everything the running broker executes. A deploy restarts the broker only if
# one of these changed, because a restart drops every in-flight grant.
broker_files=""
for f in "${files[@]}"; do
  case "$f" in broker/*|fleet/__init__.py|fleet/subscription.py) broker_files="${broker_files} ${DEST}/${f}" ;; esac
done
broker_unit='$HOME/.config/systemd/user/fleet-broker.service'
broker_fingerprint() {
  ssh "$HOST" "sudo sha256sum ${broker_files} ${broker_unit} 2>&1 | sha256sum | cut -d' ' -f1"
}
broker_before="$(broker_fingerprint)"
broker_was_active=no
if ssh "$HOST" "systemctl --user is-active --quiet fleet-broker.service"; then
  broker_was_active=yes
fi

echo "staging to ${HOST}"
tar -C "$SRC" -cf - "${files[@]}" | ssh "$HOST" "cat > /tmp/fleet-deploy.tar"

ssh "$HOST" "sudo mkdir -p ${DEST}/fleet ${DEST}/broker ${DEST}/messenger \
&& sudo tar -C ${DEST} -xf /tmp/fleet-deploy.tar \
&& rm -f /tmp/fleet-deploy.tar \
&& sudo chown -R yalt:yalt ${DEST}/agent-fleet-scan.py ${DEST}/fleet ${DEST}/broker ${DEST}/messenger \
&& sudo chmod 755 ${DEST}/agent-fleet-scan.py"

# Seed host-owned Beads state once.  Canvas's copy is retained unchanged for
# rollback; every later deploy preserves controller-generated state.
ssh "$HOST" "if [ ! -d \$HOME/agent-fleet/beads/fleet/.beads ]; then \
  sudo mkdir -p \$HOME/agent-fleet/beads && \
  sudo cp -a \$HOME/.openhands/beads/fleet \$HOME/agent-fleet/beads/fleet && \
  sudo chown -R \$(id -u):\$(id -g) \$HOME/agent-fleet/beads/fleet; \
fi"

echo "verifying checksums"
failed=0
for f in "${files[@]}"; do
  local_sum="$(sha256sum "${SRC}/${f}" | cut -d' ' -f1)"
  remote_sum="$(ssh "$HOST" "sudo sha256sum ${DEST}/${f}" | cut -d' ' -f1)"
  if [ "$local_sum" != "$remote_sum" ]; then
    echo "MISMATCH ${f}: local ${local_sum} remote ${remote_sum}" >&2
    failed=1
  else
    echo "  ok ${f}"
  fi
done
[ "$failed" -eq 0 ] || { echo "deploy FAILED" >&2; exit 1; }

# Named explicitly rather than globbed: ~/.openhands is mode 700 owned by the
# container user, so the remote shell cannot list it and a glob would be passed
# through literally.
remote_files=""
for f in "${files[@]}"; do
  remote_files="${remote_files} ${DEST}/${f}"
done
ssh "$HOST" "sudo python3 -m py_compile ${remote_files}"

# Workers get their own bridge with inter-container traffic disabled, so one
# worker can never reach another's agent server. Created idempotently before
# the image build, and so before the scan timer can launch a worker on it.
ssh "$HOST" "docker network inspect fleet-workers >/dev/null 2>&1 \
  || docker network create --driver bridge -o com.docker.network.bridge.enable_icc=false fleet-workers"
# An existing network is never recreated (workers may be attached), so prove
# it still isolates workers rather than trusting whoever created it.
icc="$(ssh "$HOST" "docker network inspect -f '{{index .Options \"com.docker.network.bridge.enable_icc\"}}' fleet-workers")"
[ "$icc" = false ] || { echo "fleet-workers allows inter-container traffic; remove it when no workers run" >&2; exit 1; }

# Workers must run the pinned image the controller was tested against. Built
# before the broker and the scan timer, so no scan launches a stale image.
tar -C "$SRC" -cf - worker-image | ssh "$HOST" "rm -rf /tmp/worker-image && tar -C /tmp -xf - \
  && image=\$(docker build -q -t fleet-worker:latest /tmp/worker-image) \
  && rm -rf /tmp/worker-image \
  && FLEET_AGENT_IMAGE=\$image PYTHONPATH=${DEST} python3 -m fleet.image_smoke \
  && umask 077 && mkdir -p \$HOME/.config/agent-fleet \
  && echo FLEET_AGENT_IMAGE=\$image > \$HOME/.config/agent-fleet/worker-image.env"

# The broker must be up before the scan timer can ask it for grants. enable
# --now starts it on first install and is a no-op while it already runs.
scp "$SRC/fleet-broker.service" "$HOST:/tmp/fleet-broker.service"
ssh "$HOST" "install -m 0644 /tmp/fleet-broker.service \$HOME/.config/systemd/user/fleet-broker.service \
  && rm -f /tmp/fleet-broker.service \
  && systemctl --user daemon-reload \
  && systemctl --user enable --now fleet-broker.service"
broker_after="$(broker_fingerprint)"
if [ "$broker_was_active" = no ]; then
  echo "broker started"
elif [ "$broker_before" = "$broker_after" ]; then
  echo "broker unchanged; not restarted"
else
  # Fail closed: if Docker cannot be asked, assume workers are running.
  if ! running_workers="$(ssh "$HOST" "docker ps -q --filter name=^fleet-worker- --filter name=^fleet-direct-")"; then
    running_workers="unknown"
  fi
  if [ -z "$running_workers" ]; then
    ssh "$HOST" "systemctl --user restart fleet-broker.service"
    echo "broker changed; restarted"
  else
    echo "broker changed; restart pending: fleet workers are running and hold grants." >&2
    echo "  once none run: ssh ${HOST} systemctl --user restart fleet-broker.service" >&2
  fi
fi

# Canvas Fleet page. fleet-view writes Canvas already mounts /projects; the
# registry holds worker keys and remains controller-only.
ssh "$HOST" "sudo install -d -o \$(id -u) -g \$(id -g) -m 0700 \$HOME/agent-fleet/view \
  && sudo install -d -o \$(id -u) -g \$(id -g) -m 0755 \$HOME/openhands/projects/.fleet-view"
scp "$SRC/fleet-view.service" "$HOST:/tmp/fleet-view.service"
ssh "$HOST" "install -m 0644 /tmp/fleet-view.service \$HOME/.config/systemd/user/fleet-view.service \
  && rm -f /tmp/fleet-view.service \
  && systemctl --user daemon-reload \
  && systemctl --user enable fleet-view.service \
  && systemctl --user restart fleet-view.service"

# Canvas installs extensions only through its API. The session key is piped
# to curl on stdin (-H @-), never exposed in a process command line.
if [[ -d "$SRC/canvas-extension/fleet" ]]; then
tar -C "$SRC/canvas-extension" -cf - fleet | ssh "$HOST" \
  "docker exec -i openhands-agent-canvas sh -c 'rm -rf /tmp/fleet-extension && mkdir -p /tmp/fleet-extension && tar -C /tmp/fleet-extension -xf -'"
ssh "$HOST" 'header() { printf "X-Session-API-Key: %s\n" "$(docker exec openhands-agent-canvas cat /home/openhands/.openhands/agent-canvas/api-key.txt)"; }
  header | curl -fsS -o /dev/null -H @- -H "Content-Type: application/json" -X POST -d "{\"source\":\"/tmp/fleet-extension/fleet\",\"force\":true}" http://127.0.0.1:8000/api/canvas-extensions/install &&
  header | curl -fsS -o /dev/null -H @- -H "Content-Type: application/json" -X PATCH -d "{\"enabled\":true}" http://127.0.0.1:8000/api/canvas-extensions/installed/fleet &&
  rm -rf /tmp/fleet-extension'
else
  echo "Canvas extension source absent; preserving the installed Fleet extension"
fi

# The scanner and Messenger share one venv: OpenCode workers need httpx.
# It must exist before the scan timer runs the scanner from it.
scp "$SRC/messenger-requirements.txt" "$HOST:/tmp/fleet-messenger-requirements.txt"
ssh "$HOST" "uv venv --allow-existing --python /usr/bin/python3 \$HOME/agent-fleet/messenger-venv \
  && uv pip install --python \$HOME/agent-fleet/messenger-venv/bin/python -r /tmp/fleet-messenger-requirements.txt \
  && rm -f /tmp/fleet-messenger-requirements.txt"

# Keep the host timer and the mounted scanner in lockstep.  The unit runs the
# scanner in the Canvas container, where its Beads database and subscription
# credential homes are actually mounted. Enabled last: image and broker exist.
scp "$SRC/agent-fleet-scan.service" "$HOST:/tmp/agent-fleet-scan.service"
scp "$SRC/agent-fleet-scan.timer" "$HOST:/tmp/agent-fleet-scan.timer"
ssh "$HOST" "install -m 0644 /tmp/agent-fleet-scan.service \$HOME/.config/systemd/user/agent-fleet-scan.service \
  && install -m 0644 /tmp/agent-fleet-scan.timer \$HOME/.config/systemd/user/agent-fleet-scan.timer \
  && rm -f /tmp/agent-fleet-scan.service /tmp/agent-fleet-scan.timer \
  && systemctl --user daemon-reload \
  && systemctl --user enable --now agent-fleet-scan.timer"
scp "$SRC/agent-fleet-watchdog.service" "$HOST:/tmp/agent-fleet-watchdog.service"
scp "$SRC/agent-fleet-watchdog.timer" "$HOST:/tmp/agent-fleet-watchdog.timer"
ssh "$HOST" "install -m 0644 /tmp/agent-fleet-watchdog.service \$HOME/.config/systemd/user/agent-fleet-watchdog.service \
 && install -m 0644 /tmp/agent-fleet-watchdog.timer \$HOME/.config/systemd/user/agent-fleet-watchdog.timer \
 && rm -f /tmp/agent-fleet-watchdog.service /tmp/agent-fleet-watchdog.timer \
 && systemctl --user daemon-reload \
 && systemctl --user enable --now agent-fleet-watchdog.timer"

# Fleet Messenger. The UI is built here, never on the host, and only dist/ is
# shipped. The unit starts only once ~/.config/agent-fleet/messenger.json
# exists: contacts and password hashes are the owner's to create. Unfinished
# OpenCode turns cannot resume after a Messenger restart, so the restart waits
# while any direct worker runs, and also when that cannot be checked.
(cd "$SRC/messenger-ui" && npm ci && npm run build)
tar -C "$SRC/messenger-ui/dist" -cf - . | ssh "$HOST" "rm -rf \$HOME/agent-fleet/messenger-ui \
  && mkdir -p \$HOME/agent-fleet/messenger-ui && tar -C \$HOME/agent-fleet/messenger-ui -xf -"
scp "$SRC/fleet-messenger.service" "$HOST:/tmp/fleet-messenger.service"
messenger_state="$(ssh "$HOST" "install -m 0644 /tmp/fleet-messenger.service \$HOME/.config/systemd/user/fleet-messenger.service \
  && rm -f /tmp/fleet-messenger.service && systemctl --user daemon-reload \
  && if [ -f \$HOME/.config/agent-fleet/messenger.json ]; then systemctl --user enable fleet-messenger.service \
       && echo 'messenger: enabled'; \
     else echo 'messenger: no ~/.config/agent-fleet/messenger.json; not started'; fi")"
echo "$messenger_state"
if [[ "$messenger_state" == *"messenger: enabled"* ]]; then
  if ! direct_workers="$(ssh "$HOST" "docker ps -q --filter name=^fleet-direct-")"; then
    direct_workers="unknown"
  fi
  if [ -z "$direct_workers" ]; then
    ssh "$HOST" "systemctl --user restart fleet-messenger.service"
    echo "messenger restarted"
  else
    echo "messenger restart pending: direct workers are running and would be interrupted." >&2
    echo "  once none run: ssh ${HOST} systemctl --user restart fleet-messenger.service" >&2
  fi
fi
echo "deploy OK"
