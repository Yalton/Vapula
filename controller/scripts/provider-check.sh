#!/usr/bin/env bash
# Runs on the fleet host: the check of the real provider programs
# (go/cmd/vapula-providercheck) with vapulad's own environment, read from its
# unit, so the check drives the providers as jobs do.
# usage: provider-check.sh <release bin directory> [checker flags]
set -euo pipefail

bin="$1"; shift
unit="${VAPULA_UNIT:-vapula.service}"
props=()
for pair in $(systemctl --user show -p Environment --value "$unit"); do
  props+=(--setenv="$pair")
done
while read -r file _; do
  [ -f "$file" ] && props+=(--property="EnvironmentFile=$file")
done < <(systemctl --user show -p EnvironmentFiles --value "$unit")

# The checker stops itself after 10 minutes; this bounds a checker that cannot.
exec systemd-run --user --pipe --wait --quiet --collect --property=RuntimeMaxSec=660 \
  "${props[@]}" "$bin/vapula-providercheck" "$@"
