#!/usr/bin/env bash
# Deploy the fleet scanner to the path the Canvas automation actually executes.
# That path is ~/.openhands (dotted) and NOT ~/openhands; deploying to the latter
# silently does nothing, which cost a full evening on 2026-09-10.
set -euo pipefail

HOST="${FLEET_HOST:-yalt@192.168.1.154}"
DEST='$HOME/.openhands'
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Derived, never hardcoded: a list written by hand silently omits a module the
# scanner imports, and the scan then dies in the container while every local
# test passes. fleet/merge.py and fleet/project.py were both missed this way.
files=("agent-fleet-scan.py")
while IFS= read -r module; do
  files+=("${module#"$SRC"/}")
done < <(find "$SRC/fleet" -name '*.py' -type f | sort)

echo "staging to ${HOST}"
tar -C "$SRC" -cf - "${files[@]}" | ssh "$HOST" "cat > /tmp/fleet-deploy.tar"

ssh "$HOST" "sudo mkdir -p ${DEST}/fleet \
  && sudo tar -C ${DEST} -xf /tmp/fleet-deploy.tar \
  && rm -f /tmp/fleet-deploy.tar \
  && sudo chown -R 10001:yalt ${DEST}/agent-fleet-scan.py ${DEST}/fleet \
  && sudo chmod 755 ${DEST}/agent-fleet-scan.py"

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
echo "deploy OK"
