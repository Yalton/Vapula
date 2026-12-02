#!/usr/bin/env bash
# Deploy the fleet controller (scanner, watchdog, broker, Vapula) to the host
# the install configuration names (FLEET_HOST).
set -euo pipefail

DEST='$HOME/agent-fleet/controller'
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Derived, never hardcoded: a list written by hand silently omits a module the
# scanner imports, and the scan then dies in the container while every local
# test passes. fleet/merge.py and fleet/project.py were both missed this way.
# Only git-tracked modules ship: an untracked work-in-progress file in the
# checkout must never reach the host before it is committed and reviewed.
if ! git -C "$SRC" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "deploy.sh must run from a git checkout: the payload is the tracked files" >&2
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

# The install configuration (fleet/install_config.py), the first of: the file
# FLEET_INSTALL_CONFIG names; install.env in this checkout; the operator's own
# ~/.config/agent-fleet/deploy.env, which a fresh worktree finds without a copy.
# FLEET_HOST, FLEET_EYESOL8_REPO and FLEET_SKILLS_REPO set in this shell
# override it. There are no built-in values for the host, Gitea, owners or
# model endpoint: a missing key is refused by name. Validated before anything
# on the host is touched.
if [ -n "${FLEET_INSTALL_CONFIG:-}" ]; then
  install_config="$FLEET_INSTALL_CONFIG"
elif [ -f "$SRC/install.env" ]; then
  install_config="$SRC/install.env"
else
  install_config="$HOME/.config/agent-fleet/deploy.env"
fi
required=()
# A first install, or a file named outright, must set every key, even those
# with a neutral default: leaving one out should be a choice, never a slip.
if [ "$first_install" = yes ]; then
  required=(--required --first-install)
elif [ -n "${FLEET_INSTALL_CONFIG:-}" ]; then
  required=(--required)
fi
if ! install_shell="$(PYTHONPATH="$SRC" python3 -m fleet.install_config shell "$install_config" "${required[@]}")" \
    || ! install_env="$(PYTHONPATH="$SRC" python3 -m fleet.install_config render "$install_config" "${required[@]}")"; then
  echo "refusing to deploy: fix the install configuration (${install_config})" >&2
  exit 1
fi
eval "$install_shell"
HOST="$FLEET_HOST"
DOCKER_IP="$FLEET_DOCKER_HOST_IP"
ui_managed=no
ui_source=none
ui_sha=-

# A Settings-page edit makes the host's validated install.env authoritative for
# later deploys. FLEET_HOST remains the deploy machine's destination choice.
if [ "$first_install" = no ]; then
  ui_managed="$(ssh "$HOST" "if test -f \$HOME/.config/agent-fleet/install-ui-managed; then echo yes; else echo no; fi")"
  if [ "$ui_managed" = yes ]; then
    ui_source="$(ssh "$HOST" "if test -f \$HOME/.config/agent-fleet/install.env.pending; then echo pending; else echo active; fi")"
    if [ "$ui_source" = pending ]; then
      host_install="$(ssh "$HOST" "cat \$HOME/.config/agent-fleet/install.env.pending")"
    else
      host_install="$(ssh "$HOST" "cat \$HOME/.config/agent-fleet/install.env")"
    fi
    ui_sha="$(printf '%s\n' "$host_install" | sha256sum | cut -d' ' -f1)"
    ui_install_file="$(mktemp)"
    trap 'rm -f "$ui_install_file"' EXIT
    HOST_INSTALL="$host_install" TARGET_HOST="$HOST" PRUNE_BUILD_CACHE="$FLEET_DOCKER_PRUNE_BUILD_CACHE" PYTHONPATH="$SRC" python3 - >"$ui_install_file" <<'PY'
import os
from fleet import install_config

values = {}
for line in os.environ["HOST_INSTALL"].splitlines():
    key, sep, value = line.partition("=")
    if sep and key in install_config.KEYS and key not in install_config.DEPLOY_ONLY:
        if key in values:
            raise SystemExit(f"duplicate UI-managed install key: {key}")
        values[key] = value
values["FLEET_HOST"] = os.environ["TARGET_HOST"]
values["FLEET_DOCKER_PRUNE_BUILD_CACHE"] = os.environ["PRUNE_BUILD_CACHE"]
print(install_config.render(values), end="")
PY
    install_shell="$(env -u FLEET_EYESOL8_REPO -u FLEET_SKILLS_REPO \
      PYTHONPATH="$SRC" python3 -m fleet.install_config shell "$ui_install_file" --required)"
    install_env="$(env -u FLEET_EYESOL8_REPO -u FLEET_SKILLS_REPO \
      PYTHONPATH="$SRC" python3 -m fleet.install_config render "$ui_install_file" --required)"
    eval "$install_shell"
    DOCKER_IP="$FLEET_DOCKER_HOST_IP"
    echo "using UI-managed host install values"
  fi
fi

# Never replace a controller this checkout does not contain. The host records the
# commit each deploy shipped (DEPLOYED.json, written below); a deploy from a
# commit that lacks it would silently remove whatever that deploy added, as two
# master deploys did to the unmerged maintenance scanner on 2026-10-14.
head="$(git -C "$SRC" rev-parse HEAD)"
branch="$(git -C "$SRC" rev-parse --abbrev-ref HEAD)"
local_dirty=false
[ -z "$(git -C "$SRC" status --porcelain -- .)" ] || local_dirty=true
stamp="$(ssh "$HOST" "cat ${DEST}/DEPLOYED.json 2>/dev/null || true")"
# --first-install is for a host no deploy has touched: no stamp and no
# controller. One with either keeps the guard below.
installed=no
if [ "$first_install" = yes ] && [ -z "$stamp" ]; then
  installed="$(ssh "$HOST" "if [ -e ${DEST} ]; then echo yes; else echo no; fi")"
fi
# --finish-broker-restart (vap-c37e): a partial deploy waiting only on the
# broker gets it restarted here, with the fleet quiesced
# (scripts/broker-restart.sh), and the deploy below then finishes as a plain
# rerun does. Refused, with nothing changed, unless the stamp is exactly that.
if [ "$finish_broker" = yes ]; then
  not_ready="$(STAMP="$stamp" HEAD_SHA="$head" SRC="$SRC" TARGET_HOST="$HOST" python3 - <<'PY'
import json, os, subprocess
host = os.environ["TARGET_HOST"]
try:
    deployed = json.loads(os.environ["STAMP"])
    status, pending = deployed.get("status"), deployed.get("pending_restarts")
    staged = deployed.get("staged", {}).get("commit")
    invocation = deployed.get("broker_invocation")
except (ValueError, TypeError, AttributeError):
    print(f"{host} has no readable deploy stamp")
else:
    if status != "partial" or pending != ["fleet-broker.service"]:
        print(f"{host} has no partial deploy waiting only on fleet-broker.service "
              f"(status {status}, pending {pending})")
    elif not (isinstance(invocation, str) and invocation):
        print(f"{host}'s stamp does not record the broker it was waiting on; rerun deploy.sh first")
    elif not (isinstance(staged, str) and staged) or subprocess.run(
            ["git", "-C", os.environ["SRC"], "merge-base", "--is-ancestor", staged, os.environ["HEAD_SHA"]],
            capture_output=True).returncode != 0:
        print(f"{host} staged {str(staged)[:12]}, which is not contained in {os.environ['HEAD_SHA'][:12]}")
PY
)"
  if [ -n "$not_ready" ]; then
    echo "refusing --finish-broker-restart: ${not_ready}" >&2
    exit 1
  fi
  scp "$SRC/scripts/broker-restart.sh" "$HOST:/tmp/fleet-broker-restart.sh"
  if ! ssh "$HOST" "bash /tmp/fleet-broker-restart.sh; code=\$?; rm -f /tmp/fleet-broker-restart.sh; exit \$code"; then
    echo "--finish-broker-restart: the broker was not restarted; nothing else changed" >&2
    exit 1
  fi
fi

# A partial deploy waiting on deferred service restarts (fleet-broker.service
# and/or vapula.service) may be finished by a plain rerun once every pending
# service has restarted (its InvocationID changed) and the staged commit is an
# ancestor of HEAD.
preflight_broker_invocation=""
preflight_vapula_invocation=""
if [ -n "$stamp" ]; then
  preflight_broker_invocation="$(ssh "$HOST" "systemctl --user show -p InvocationID --value fleet-broker.service" \
    2>/dev/null)" || preflight_broker_invocation=""
  preflight_vapula_invocation="$(ssh "$HOST" "systemctl --user show -p InvocationID --value vapula.service" \
    2>/dev/null)" || preflight_vapula_invocation=""
fi
refusal="$(STAMP="$stamp" HEAD_SHA="$head" LOCAL_DIRTY="$local_dirty" SRC="$SRC" TARGET_HOST="$HOST" \
  FIRST_INSTALL="$first_install" INSTALLED="$installed" \
  BROKER_INVOCATION="$preflight_broker_invocation" VAPULA_INVOCATION="$preflight_vapula_invocation" \
  python3 - <<'PY'
import json, os, subprocess
stamp, head, src = os.environ["STAMP"].strip(), os.environ["HEAD_SHA"], os.environ["SRC"]
first = os.environ["FIRST_INSTALL"] == "yes"
host = os.environ["TARGET_HOST"]
if os.environ["LOCAL_DIRTY"] == "true":
    print(f"uncommitted changes in {src}; commit them first so {host} runs a known commit")
elif first and stamp:
    print(f"{host} has a deploy stamp, so this is not a first install; rerun without --first-install")
elif first and os.environ["INSTALLED"] != "no":
    print(f"{host} already has a controller directory but no deploy stamp, so this is not a first "
          "install; compare its files with this commit, then rerun with --force")
elif first:
    pass
elif not stamp:
    print(f"{host} has no deploy stamp, so what it runs is unknown; compare its files with this "
          "commit, then rerun with --force to deploy and write the first stamp (a host with "
          "nothing installed takes --first-install instead)")
else:
    try:
        deployed = json.loads(stamp)
        commit, branch = str(deployed["commit"]), str(deployed.get("branch", "?"))
        dirty = deployed.get("dirty") is True
        status = deployed.get("status")
        staged_commit = deployed.get("staged", {}).get("commit")
        pending = deployed.get("pending_restarts", [])
        stamped_broker = deployed.get("broker_invocation")
        stamped_vapula = deployed.get("vapula_invocation")
    except (ValueError, KeyError, TypeError, AttributeError):
        print(f"{host}'s deploy stamp is unreadable; check what it runs, then rerun with --force")
    else:
        invocations = {
            "fleet-broker.service": (stamped_broker, os.environ.get("BROKER_INVOCATION", "").strip()),
            "vapula.service": (stamped_vapula, os.environ.get("VAPULA_INVOCATION", "").strip()),
        }
        pending_restarted = (
            status == "partial" and isinstance(pending, list) and bool(pending)
            and all(svc in invocations
                    and isinstance(invocations[svc][0], str) and invocations[svc][0]
                    and invocations[svc][1] and invocations[svc][1] != invocations[svc][0]
                    for svc in pending)
            and isinstance(staged_commit, str) and staged_commit
            and subprocess.run(["git", "-C", src, "merge-base", "--is-ancestor", staged_commit, head],
                               capture_output=True).returncode == 0)
        if status == "partial" and pending and not pending_restarted:
            print(f"{host} has a partial deploy pending restart for {', '.join(pending)} "
                  f"(running {commit[:12]}, staged {str(staged_commit)[:12]}); finish the restart or rerun with --force")
        elif dirty:
            print(f"{host} runs {commit[:12]} ({branch}) with uncommitted changes; land them, "
                  "then rerun with --force")
        elif subprocess.run(["git", "-C", src, "merge-base", "--is-ancestor", commit, head],
                            capture_output=True).returncode != 0:
            print(f"{host} runs {commit[:12]} ({branch}), which is not contained in {head[:12]}; "
                  "merge it (or fetch it) first, or rerun with --force to discard it")
PY
)"
if [ -n "$refusal" ]; then
  if [ "$force" = yes ]; then
    echo "WARNING: --force: deploying anyway: ${refusal}" >&2
  else
    echo "refusing to deploy: ${refusal}" >&2
    exit 1
  fi
fi

# Tools the steps below run on the host. Checked here, before anything on it
# changes, so a clean host missing one is refused rather than left half done.
# uv's installer puts it in ~/.local/bin, which a non-interactive ssh session's
# PATH on Debian does not include, so that is looked in too, and the path
# found is the one the venv step below runs.
host_tools="$(ssh "$HOST" 'missing=; for tool in jq docker git curl python3; do \
  command -v $tool >/dev/null || missing="$missing $tool"; done; \
  uv=$(command -v uv) || uv=; \
  if [ -z "$uv" ] && [ -x "$HOME/.local/bin/uv" ]; then uv="$HOME/.local/bin/uv"; fi; \
  [ -n "$uv" ] || missing=" uv$missing"; echo "tools:$missing"; echo "uv:$uv"')" || host_tools=""
tools_line="$(head -n 1 <<<"$host_tools")"
uv_bin="$(sed -n 's/^uv://p' <<<"$host_tools")"
case "$tools_line" in
  "tools:") ;;
  "tools: "*) echo "${HOST} lacks:${tools_line#tools:}; install them first (uv: https://docs.astral.sh/uv/)" >&2
     exit 1 ;;
  *) echo "could not check the tools on ${HOST}" >&2; exit 1 ;;
esac
if [[ ! "$uv_bin" =~ ^/[A-Za-z0-9._/+-]+$ ]]; then
  echo "could not check the tools on ${HOST}: uv found at an unusable path '${uv_bin}'" >&2
  exit 1
fi

# Workstations share repo beads with the scanner through one Dolt server on
# bd 1.3 (vap-y6j.6). An older bd here would talk to it with another schema.
bd_version="$(ssh "$HOST" "\$HOME/.local/bin/bd --version")" || bd_version=""
case "$bd_version" in
  "bd version 1."[3-9]*|"bd version 1."[1-9][0-9]*|"bd version "[2-9]*) ;;
  *) echo "${HOST} bd must be 1.3.0 or newer (found: ${bd_version:-none}); upgrade ~/.local/bin/bd first" >&2
     exit 1 ;;
esac

# Root on the host. The deploy runs as the fleet account and touches only
# that account's files, except for the steps marked ROOT below: the firewall
# scripts in /usr/local/sbin, the IO-accounting drop-ins in /etc/systemd, the
# retired messenger-firewall, and the Sysbox install. Each one is recorded in
# root_actions and summarised at the end.
root_actions=()

# Early deploys extracted and compiled the controller with sudo, so a host may
# still hold root-owned files under DEST (DEPLOYED.json and __pycache__ on
# the controller host). Every later step writes there as the fleet account, so ownership is
# taken back once, here, with the deploy's only sudo outside the ROOT steps.
owner_state="$(ssh "$HOST" "dest=${DEST}; if [ ! -e \$dest ]; then echo own; exit 0; fi; \
  first=\$(find \$dest ! -user \$(id -un) -print -quit 2>/dev/null); \
  if [ -z \"\$first\" ]; then echo own; \
  else echo \"foreign \$(find \$dest ! -user \$(id -un) 2>/dev/null | wc -l) \$(id -un) \$first\"; fi")" || owner_state=""
case "$owner_state" in
  own) ;;
  "foreign "*)
    read -r _ owner_count owner_name owner_first <<<"$owner_state"
    echo "${DEST} holds ${owner_count} path(s) not owned by ${owner_name} (first: ${owner_first}), left by" \
      "deploys that wrote it as root; taking them back once with sudo chown -R ${owner_name}: ${DEST}"
    ssh "$HOST" "sudo chown -h -R -P \$(id -un): ${DEST}"
    root_actions+=("chown -R ${owner_name}: ${DEST} (${owner_count} paths, once)")
    ;;
  *) echo "could not check who owns ${DEST} on ${HOST}" >&2; exit 1 ;;
esac

# scripts/antigravity-login.sh is the owner's Antigravity sign-in, run by hand on the host.
files=("agent-fleet-scan.py" "agent-fleet-watchdog.py" "scripts/antigravity-login.sh")
while IFS= read -r module; do
  files+=("$module")
done < <(git -C "$SRC" ls-files -- 'fleet/*.py' 'broker/*.py' 'catalog/*.py' 'vapula/*.py' | sort)

# Everything the running broker executes. A change to these files leaves the
# running broker in place and records a pending restart: restarting drops grants.
broker_files=""
for f in "${files[@]}"; do
  # fleet/antigravity.py: the broker's Antigravity usage poll; fleet/usage.py: what subscription imports.
  case "$f" in broker/*|fleet/__init__.py|fleet/subscription.py|fleet/usage.py|fleet/antigravity.py)
    broker_files="${broker_files} ${DEST}/${f}" ;;
  esac
done
# The install configuration carries the broker's listen and upstream addresses.
broker_unit='$HOME/.config/systemd/user/fleet-broker.service'
broker_fingerprint() {
  ssh "$HOST" "env_file=\$HOME/.config/agent-fleet/install.env; \
    if [ '$1' = before ] && test -f \$HOME/.config/agent-fleet/install.env.applied; then \
      env_file=\$HOME/.config/agent-fleet/install.env.applied; fi; \
    { sha256sum ${broker_files} ${broker_unit} 2>&1; \
      sha256sum \$env_file 2>&1 | cut -d' ' -f1; } | sha256sum | cut -d' ' -f1"
}
broker_before="$(broker_fingerprint before)"
# The installed files/config at entry may differ from what the running broker
# loaded. Keep this separate from the applied-config comparison above: a
# later restart can only certify a candidate already installed at entry.
broker_installed_before="$(broker_fingerprint installed)"
broker_was_active=no
if ssh "$HOST" "systemctl --user is-active --quiet fleet-broker.service"; then
  broker_was_active=yes
fi

# A deploy keeps the scan timer as it found it: an operator who paused the
# fleet must not have it resumed by a redeploy. Only a first install enables
# it, and only once the host has the bot's Gitea token: a new host stays idle
# until python3 -m vapula.bootstrap --start, never claiming work by surprise.
token_gate='[ -s $HOME/.config/agent-fleet/gitea-token ]'
no_token="echo 'no ~/.config/agent-fleet/gitea-token; scanner and watchdog left off until python3 -m vapula.bootstrap --start'"
scan_timer_state="$(ssh "$HOST" "unit=agent-fleet-scan.timer; \
  if [ ! -f \$HOME/.config/systemd/user/\$unit ]; then echo new; exit 0; fi; \
  e=disabled; systemctl --user is-enabled --quiet \$unit && e=enabled; \
  a=inactive; systemctl --user is-active --quiet \$unit && a=active; \
  echo \$e \$a")"
case "$scan_timer_state" in
  new) scan_timer_restore="if ${token_gate}; then systemctl --user enable --now agent-fleet-scan.timer; else ${no_token}; fi" ;;
  "enabled active") scan_timer_restore="systemctl --user enable --now agent-fleet-scan.timer" ;;
  "enabled inactive") scan_timer_restore="systemctl --user enable agent-fleet-scan.timer" ;;
  "disabled active") scan_timer_restore="systemctl --user start agent-fleet-scan.timer" ;;
  "disabled inactive") scan_timer_restore="true" ;;
  *) echo "could not read agent-fleet-scan.timer state: ${scan_timer_state}" >&2; exit 1 ;;
esac

# The watchdog also stays paused when an operator disabled it. In particular,
# a clean-host smoke test may have a bot token while its fleet intake remains
# intentionally off; redeploying code must not start posting ops issues.
watchdog_timer_state="$(ssh "$HOST" "unit=agent-fleet-watchdog.timer; \
  if [ ! -f \$HOME/.config/systemd/user/\$unit ]; then echo new; exit 0; fi; \
  e=disabled; systemctl --user is-enabled --quiet \$unit && e=enabled; \
  a=inactive; systemctl --user is-active --quiet \$unit && a=active; \
  echo \$e \$a")"
case "$watchdog_timer_state" in
  new) watchdog_timer_restore="if ${token_gate}; then systemctl --user enable --now agent-fleet-watchdog.timer; else ${no_token}; fi" ;;
  "enabled active") watchdog_timer_restore="systemctl --user enable --now agent-fleet-watchdog.timer" ;;
  "enabled inactive") watchdog_timer_restore="systemctl --user enable agent-fleet-watchdog.timer" ;;
  "disabled active") watchdog_timer_restore="systemctl --user start agent-fleet-watchdog.timer" ;;
  "disabled inactive") watchdog_timer_restore="true" ;;
  *) echo "could not read agent-fleet-watchdog.timer state: ${watchdog_timer_state}" >&2; exit 1 ;;
esac

echo "staging to ${HOST}"
remote_stage="$(ssh "$HOST" "mktemp -d /tmp/fleet-deploy.XXXXXXXXXX")"
if [[ ! "$remote_stage" =~ ^/tmp/fleet-deploy\.[A-Za-z0-9]{10}$ ]]; then
  echo "could not create a private remote staging directory" >&2
  exit 1
fi
stage=""
cleanup_stage() {
  [ -z "$stage" ] || rm -rf -- "$stage"
  ssh "$HOST" "rm -rf -- '$remote_stage'" || true
}
trap cleanup_stage EXIT
tar -C "$SRC" -cf - "${files[@]}" | ssh "$HOST" "cat > '$remote_stage/controller.tar'"

# A new account has none of the directories the units and scripts install
# into. Create them as the deploy user.
ssh "$HOST" "mkdir -p ${DEST} \$HOME/.config/systemd/user \$HOME/.local/bin \$HOME/.local/state"

# Before replacing any live broker code or configuration, record that the
# running process may no longer match the installed files. Invalidate earlier
# restart evidence now: any later failure must leave a fail-closed stamp.
# The original $stamp stays in memory for this run's successful recovery check.
stamp_cmd="$(HEAD_SHA="$head" BRANCH="$branch" LOCAL_DIRTY="$local_dirty" DEST="$DEST" STAMP="$stamp" BROKER_ACTIVE="$broker_was_active" python3 - <<'PY'
import json, os, shlex, time
stamp_str = os.environ.get("STAMP", "").strip()
prior = {}
if stamp_str:
    try:
        prior = json.loads(stamp_str)
    except Exception:
        prior = {}
prior_commit = prior.get("active", {}).get("commit") or prior.get("commit")
prior_branch = prior.get("active", {}).get("branch") or prior.get("branch")
pending = prior.get("pending_restarts", [])
pending = pending if isinstance(pending, list) else []
if os.environ["BROKER_ACTIVE"] == "yes" and "fleet-broker.service" not in pending:
    pending.append("fleet-broker.service")
broker_pending = "fleet-broker.service" in pending
now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
body = json.dumps({"commit": os.environ["HEAD_SHA"], "branch": os.environ["BRANCH"],
                   "dirty": os.environ["LOCAL_DIRTY"] == "true",
                   "deployed_at": now,
                   "status": "staged",
                   "staged": {"commit": os.environ["HEAD_SHA"], "branch": os.environ["BRANCH"],
                              "dirty": os.environ["LOCAL_DIRTY"] == "true", "staged_at": now},
                   "active": {"commit": prior_commit, "branch": prior_branch,
                              "status": "running" if prior_commit else "none"},
                   "pending_restarts": pending,
                   **({"broker_invocation": None, "broker_pending_fingerprint": None}
                      if broker_pending else {}),
                   **({"vapula_invocation": None}
                      if "vapula.service" in pending else {})})
dest = os.environ["DEST"]
print(f"printf '%s\\n' {shlex.quote(body)} > {dest}/DEPLOYED.json.tmp"
      f" && mv {dest}/DEPLOYED.json.tmp {dest}/DEPLOYED.json")
PY
)"
ssh "$HOST" "$stamp_cmd"

ssh "$HOST" "mkdir -p ${DEST}/fleet ${DEST}/broker ${DEST}/catalog ${DEST}/vapula \
&& tar -C ${DEST} -xf '$remote_stage/controller.tar' \
&& rm -f '$remote_stage/controller.tar' \
&& chmod 755 ${DEST}/agent-fleet-scan.py"

# The install configuration every unit loads. Shipped on each deploy, so the
# host always runs what this checkout's configuration says. It is checked
# against the host itself before it replaces the live file: the scan and
# watchdog timers read that file on every tick, so a wrong docker0 or beads
# address must never reach it. install_changed tells the long-running
# services below whether to restart for it.
printf '%s\n' "$install_env" | ssh "$HOST" "umask 077 && mkdir -p \$HOME/.config/agent-fleet \
  && cat > \$HOME/.config/agent-fleet/install.env.tmp"
if ! ssh "$HOST" "PYTHONPATH=${DEST} python3 -m fleet.install_config check-host \$HOME/.config/agent-fleet/install.env.tmp"; then
  ssh "$HOST" "rm -f \$HOME/.config/agent-fleet/install.env.tmp" || true
  echo "deploy FAILED: the install configuration does not match ${HOST}" >&2
  exit 1
fi
install_changed="$(ssh "$HOST" "PYTHONPATH=${DEST} python3 -m vapula.operator_install promote \
  \$HOME/.config/agent-fleet/install.env ${ui_managed} ${ui_source} ${ui_sha} \
  \$HOME/.config/agent-fleet/install.env.tmp")" || {
  echo "deploy FAILED: host settings changed during deploy; retry with current values" >&2
  exit 1
}

# The scanner's Beads database, created or copied once (scripts/fleet-beads-seed.sh).
scp "$SRC/scripts/fleet-beads-seed.sh" "$HOST:$remote_stage/"
ssh "$HOST" "bash '$remote_stage/fleet-beads-seed.sh'"

# Worker checkouts moved from ~/openhands/projects to ~/vapula/projects once,
# before the units below are pointed at the new path
# (scripts/workspace-migrate.sh).
scp "$SRC/scripts/workspace-migrate.sh" "$HOST:$remote_stage/"
if ! ssh "$HOST" "bash '$remote_stage/workspace-migrate.sh'"; then
  echo "deploy FAILED: the worker checkouts were not moved; the units still use the old path. Retry the deploy" >&2
  exit 1
fi

echo "verifying checksums"
failed=0
for f in "${files[@]}"; do
  local_sum="$(sha256sum "${SRC}/${f}" | cut -d' ' -f1)"
  remote_sum="$(ssh "$HOST" "sha256sum ${DEST}/${f}" | cut -d' ' -f1)"
  if [ "$local_sum" != "$remote_sum" ]; then
    echo "MISMATCH ${f}: local ${local_sum} remote ${remote_sum}" >&2
    failed=1
  else
    echo "  ok ${f}"
  fi
done
[ "$failed" -eq 0 ] || { echo "deploy FAILED" >&2; exit 1; }

# Named explicitly rather than globbed: only the files this deploy shipped are
# compiled, never a stale module left in the controller directory.
remote_files=""
for f in "${files[@]}"; do
  case "$f" in *.py) remote_files="${remote_files} ${DEST}/${f}" ;; esac
done
ssh "$HOST" "python3 -m py_compile ${remote_files}"

# ---- ROOT block --------------------------------------------------------------
# The root steps that need no particular moment, together: each installs a
# root-owned file outside $HOME. The rest (vapula-firewall's port rules with
# Vapula's restart, the messenger-firewall removal, Sysbox) are marked ROOT
# where their order requires them.
#
# Workers get their own bridge with inter-container traffic disabled, so one
# worker can never reach another's server. Created idempotently before
# the image build, and so before the scan timer can launch a worker on it.
# vapula-firewall (vap-ggvs.15) is the one place its flags are written:
# Vapula's unit runs it before every start, and it creates a missing
# network the same way. `network` only creates it; the port rules that keep
# workers off Vapula's port 8800 are applied when Vapula restarts below.
scp "$SRC/scripts/vapula-firewall.sh" "$HOST:$remote_stage/"
ssh "$HOST" "sudo install -m 0755 -o root -g root '$remote_stage/vapula-firewall.sh' /usr/local/sbin/vapula-firewall \
  && sudo /usr/local/sbin/vapula-firewall network"
root_actions+=("install /usr/local/sbin/vapula-firewall" "vapula-firewall network")

# With a shared beads server (BEADS_SERVER_HOST, below), its firewall goes in
# first, so no fleet worker can reach SQL (3307) or the remotes API (50051)
# once the server starts.
if [ -n "$BEADS_SERVER_HOST" ]; then
  scp "$SRC/scripts/beads-firewall.sh" "$HOST:$remote_stage/"
  ssh "$HOST" "sudo install -m 0755 -o root -g root '$remote_stage/beads-firewall.sh' /usr/local/sbin/beads-firewall \
    && sudo /usr/local/sbin/beads-firewall"
  root_actions+=("install /usr/local/sbin/beads-firewall" "beads-firewall")
fi

# IO accounting (vap-y31d): systemd drop-ins so every unit and container scope
# reports the bytes it wrote. A file is rewritten only when its content
# differs. systemd reads them at boot, so nothing is reloaded here: a changed
# file is reported and the operator reboots the host when it suits.
scp -r "$SRC/systemd" "$HOST:$remote_stage/"
io_state="$(ssh "$HOST" "changed=; for pair in system.conf.d/io-accounting.conf:system.conf.d \
    user.conf.d/io-accounting.conf:user.conf.d user@.service.d/delegate-io.conf:system/user@.service.d; do \
    src='$remote_stage/systemd/'\${pair%%:*}; dest=/etc/systemd/\${pair#*:}/\${src##*/}; \
    cmp -s \$src \$dest && continue; \
    sudo install -D -m 0644 -o root -g root \$src \$dest || exit 1; \
    changed=\"\$changed \$dest\"; done; \
  echo \"io-accounting:\${changed:- unchanged}\"")"
case "$io_state" in
  "io-accounting: unchanged") ;;
  "io-accounting: /"*)
    root_actions+=("install${io_state#io-accounting:}")
    echo "IO accounting drop-ins changed (${io_state#io-accounting: }); reboot ${HOST#*@} for them to take effect" ;;
  *) echo "could not install the IO accounting drop-ins: ${io_state:-no output}" >&2; exit 1 ;;
esac

# ---- end of the ROOT block -------------------------------------------------

# An existing network is never recreated (workers may be attached), so prove
# it still isolates workers rather than trusting whoever created it.
icc="$(ssh "$HOST" "docker network inspect -f '{{index .Options \"com.docker.network.bridge.enable_icc\"}}' fleet-workers")"
[ "$icc" = false ] || { echo "fleet-workers allows inter-container traffic; remove it when no workers run" >&2; exit 1; }

# Eyesol8, the MCP server that runs GUI programs in a headless display, is
# fetched here (public, https://github.com/Yalton/Eyesol8 by default) at a
# pinned commit and shipped inside the image's build context. A failed fetch
# stops the deploy: the image smoke would fail without it anyway.
EYESOL8_REPO="$FLEET_EYESOL8_REPO"
EYESOL8_REV="${FLEET_EYESOL8_REV:-9db5748cb9d56835d672479ccec81d8f3a227f64}"
stage="$(mktemp -d)"
cp -R "$SRC/worker-image" "$stage/"
cp "$SRC/../bin/vapula" "$stage/worker-image/vapula"
if ! git clone --quiet --bare "$EYESOL8_REPO" "$stage/eyesol8.git" \
  || ! git -C "$stage/eyesol8.git" archive --prefix=worker-image/eyesol8/ "$EYESOL8_REV" | tar -C "$stage" -xf -; then
  echo "could not fetch Eyesol8 ${EYESOL8_REV} from ${EYESOL8_REPO}; the worker image needs it" >&2
  exit 1
fi
mkdir -p "$stage/worker-image/arc-src"
if [ -z "${FLEET_ARC_REPO:-}" ] && [ -z "${FAKE_SRC:-}" ] && [ -f "$HOME/.config/agent-fleet/arc-build.env" ]; then
  # shellcheck disable=SC1090
  . "$HOME/.config/agent-fleet/arc-build.env"
fi
ARC_REPO="${FLEET_ARC_REPO:-}"
ARC_REV="${FLEET_ARC_REV:-c5639ccff2a46f5a5ad1a9d2ce2348121c9dabfd}"
if [ -n "$ARC_REPO" ]; then
  if ! git clone --quiet --bare "$ARC_REPO" "$stage/arc.git" \
    || ! git -C "$stage/arc.git" archive --prefix=worker-image/arc-src/ "$ARC_REV" | tar -C "$stage" -xf -; then
    echo "could not fetch Arc ${ARC_REV} from ${ARC_REPO}" >&2
    exit 1
  fi
fi

# Workers must run the pinned image the controller was tested against. Built
# before the broker and the scan timer, so no scan launches a stale image.
# A deferred Vapula restart keeps its original image digest in the live
# process even if worker-image.env was replaced by an earlier deploy. Keep that
# exact image tagged before replacing latest; fail before build if it is gone.
# The Dockerfile pins every input, so unchanged inputs are a BuildKit cache hit,
# not a rebuild. Each changed build untags the previous image and leaves its
# layers in the build cache, though (the build cache can otherwise fill the controller's disk),
# so a successful build trims what the fleet left behind, and only that: the
# host's Docker may be shared, so nothing another workload built or pulled is
# pruned. The worker image carries the label FLEET_IMAGE_LABEL, and the image
# prune removes only dangling images with it (an image a container uses or a
# tag such as vapula-active names is never dangling).
# BuildKit cache records carry no labels, so `docker builder prune` cannot be
# narrowed to the fleet's own records: it runs only when the install
# configuration sets FLEET_DOCKER_PRUNE_BUILD_CACHE=yes, for a host whose
# Docker serves the fleet alone. Under the containerd image store a dangling
# image holds the cache records it was built from, so the builder prune follows
# the image prune. Records unused for BUILD_CACHE_AGE go: an age, not a size,
# since the build that just ran used every record the next build needs, and
# one full build's records (over 8 GB) outgrew a size cap, so each deploy
# rebuilt from scratch. --all includes pulled base layers; each pass frees only
# records whose children went in an earlier one, hence three. A failed prune
# only warns.
FLEET_IMAGE_LABEL=io.vapula.fleet=1
BUILD_CACHE_AGE="${FLEET_BUILD_CACHE_AGE:-168h}"
PRUNE_IMAGES="docker image prune -f --filter label=${FLEET_IMAGE_LABEL} >/dev/null"
if [ "$FLEET_DOCKER_PRUNE_BUILD_CACHE" = yes ]; then
  PRUNE_CACHE="docker builder prune -f --all --filter until=${BUILD_CACHE_AGE} >/dev/null"
  PRUNE="${PRUNE_IMAGES} && ${PRUNE_CACHE} && ${PRUNE_CACHE} && ${PRUNE_CACHE}"
else
  PRUNE="${PRUNE_IMAGES}"
fi
ssh "$HOST" "PYTHONPATH=${DEST} python3 -m fleet.pin_worker_image"
tar -C "$stage" -cf - worker-image | ssh "$HOST" "rm -rf /tmp/worker-image && tar -C /tmp -xf - \
  && image=\$(docker build -q -t fleet-worker:latest --label ${FLEET_IMAGE_LABEL} /tmp/worker-image) \
  && rm -rf /tmp/worker-image \
  && FLEET_AGENT_IMAGE=\$image PYTHONPATH=${DEST} python3 -m fleet.image_smoke \
  && umask 077 && mkdir -p \$HOME/.config/agent-fleet \
  && echo FLEET_AGENT_IMAGE=\$image > \$HOME/.config/agent-fleet/worker-image.env \
  && { { ${PRUNE}; } || echo 'could not prune the fleet images or build cache' >&2; }"

# The host's copy of the image's agy, for the broker's Antigravity usage poll. An
# image built while Google's download failed has none (worker-image/Dockerfile):
# then any old copy goes too, so the poll fails and Antigravity stays gated, and the
# deploy carries on: an install that never uses Antigravity never depends on Google.
ssh "$HOST" ". \$HOME/.config/agent-fleet/worker-image.env && bin=\$HOME/agent-fleet/bin \
  && mkdir -p \$bin \$HOME/agent-fleet/antigravity \$HOME/agent-fleet/antigravity-workers \
  && chmod 0700 \$HOME/agent-fleet/antigravity && chmod 0750 \$HOME/agent-fleet/antigravity-workers \
  && cid=\$(docker create \$FLEET_AGENT_IMAGE) \
  && if docker cp \$cid:/usr/local/bin/agy \$bin/agy.new 2>/dev/null; then \
       chmod 0755 \$bin/agy.new && mv \$bin/agy.new \$bin/agy; \
     else rm -f \$bin/agy \$bin/agy.new; \
       echo 'the worker image has no agy; Antigravity stays unavailable' >&2; fi \
  && docker rm \$cid >/dev/null"

# An image pulled by digest alone has no tag, so any `docker image prune` (an
# operator's, or this deploy's before it was scoped to the fleet label) deletes
# it as dangling: GO_IMAGE went on 2026-10-18 and every Go scan then timed out
# pulling 1.25 GB. fleet.pinned_images pulls each digest-pinned image the
# controller names back and tags it, so a later prune keeps it. A failed pull
# fails the deploy: the scans would only fail later.
if ! ssh "$HOST" "PYTHONPATH=${DEST} python3 -m fleet.pinned_images"; then
  echo "could not pull the controller's pinned images; scans that need them would fail" >&2
  exit 1
fi

# The strict handoff pilot (VAPULA_HANDOFF_CONFIG in a vapula.service drop-in) runs this
# release's OpenCode plugin in an image built from strict-image.Dockerfile. Both were
# once copied and built by hand and went stale (vap-4976); vapula.handoff_refresh brings
# them up to date before Vapula restarts below. The pilot is optional, so a failure
# only warns.
handoff_config="$(ssh "$HOST" "systemctl --user show vapula.service -p Environment --value" 2>/dev/null \
  | tr ' ' '\n' | sed -n 's/^VAPULA_HANDOFF_CONFIG=//p')"
if [ -n "$handoff_config" ]; then
  if ! tar -C "$SRC/../adapters" --exclude node_modules -cf - opencode-vapula \
      | ssh "$HOST" "tar -C '$remote_stage' -xf - \
        && PYTHONPATH=${DEST} python3 -m vapula.handoff_refresh '$handoff_config' \
           '$remote_stage/opencode-vapula' '$remote_stage/opencode-vapula/strict-image.Dockerfile'"; then
    echo "could not refresh the handoff pilot's plugin and image; it keeps the old ones" >&2
  fi
fi

# Web search for OpenCode workers: an HTTP MCP server (search/compose.yml) in
# front of the SearXNG the install configuration names (FLEET_SEARXNG_URL;
# none, and search is stopped). --remove-orphans drops the local
# SearXNG this project used to run, and its old secret goes with it.
# search.env hands the MCP URL to the scanner and Vapula only once the
# server is up, so a failed start leaves workers without search rather than
# pointed at a dead server, and does not stop the controller deploy.
tar -C "$SRC" -cf - search | ssh "$HOST" "mkdir -p \$HOME/agent-fleet && rm -rf \$HOME/agent-fleet/search \
  && tar -C \$HOME/agent-fleet -xf - \
  && umask 077 && mkdir -p \$HOME/.config/agent-fleet && rm -f \$HOME/.config/agent-fleet/searxng.env \
  && if [ -z '${FLEET_SEARXNG_URL}' ]; then \
       FLEET_SEARXNG_URL=http://127.0.0.1 FLEET_DOCKER_HOST_IP=${DOCKER_IP} \
         docker compose -p fleet-search -f \$HOME/agent-fleet/search/compose.yml down --remove-orphans >/dev/null || exit 1; \
       rm -f \$HOME/.config/agent-fleet/search.env; echo 'search: no FLEET_SEARXNG_URL; workers run without web search'; \
     elif FLEET_SEARXNG_URL=${FLEET_SEARXNG_URL} FLEET_DOCKER_HOST_IP=${DOCKER_IP} \
       docker compose -p fleet-search -f \$HOME/agent-fleet/search/compose.yml up -d --wait --remove-orphans; then \
       echo FLEET_SEARXNG_MCP_URL=http://${DOCKER_IP}:8791/mcp > \$HOME/.config/agent-fleet/search.env \
       && echo 'search: up'; \
     else rm -f \$HOME/.config/agent-fleet/search.env; \
       echo 'search: FAILED to start; workers run without web search' >&2; fi"

# The read-only Gitea catalog for the search-first skill (catalog/server.py).
# It holds no state, so it is restarted on every deploy, once the host has a
# Gitea token for it (a first install has none until vapula.bootstrap). catalog.env hands its
# URL to the scanner and Vapula only once it answers, so a failed start
# leaves workers without the catalog rather than with a dead URL.
scp "$SRC/systemd/fleet-catalog.service" "$HOST:/tmp/fleet-catalog.service"
ssh "$HOST" "install -m 0644 /tmp/fleet-catalog.service \$HOME/.config/systemd/user/fleet-catalog.service \
  && rm -f /tmp/fleet-catalog.service \
  && systemctl --user daemon-reload; \
  if ! [ -s \$HOME/.config/agent-fleet/catalog-token ] && ! ${token_gate}; then \
    systemctl --user disable --now fleet-catalog.service 2>/dev/null; rm -f \$HOME/.config/agent-fleet/catalog.env; \
    echo 'catalog: no Gitea token yet; deploy again after python3 -m vapula.bootstrap'; exit 0; fi; \
  systemctl --user enable fleet-catalog.service \
  && systemctl --user restart fleet-catalog.service \
  && for i in \$(seq 15); do curl -sf -m 2 http://${DOCKER_IP}:8792/health >/dev/null && break; sleep 1; done; \
  if curl -sf -m 2 http://${DOCKER_IP}:8792/health >/dev/null; then \
    echo FLEET_CATALOG_URL=http://${DOCKER_IP}:8792 > \$HOME/.config/agent-fleet/catalog.env && echo 'catalog: up'; \
  else rm -f \$HOME/.config/agent-fleet/catalog.env; \
    echo 'catalog: FAILED to start; workers run without the Gitea catalog' >&2; fi"

# The broker must be up before the scan timer can ask it for grants. enable
# --now starts it on first install and is a no-op while it already runs.
scp "$SRC/systemd/fleet-broker.service" "$HOST:/tmp/fleet-broker.service"
# The unit's ReadWritePaths must exist before it starts.
ssh "$HOST" "mkdir -p -m 0700 \$HOME/agent-fleet/broker \
  && install -m 0644 /tmp/fleet-broker.service \$HOME/.config/systemd/user/fleet-broker.service \
  && rm -f /tmp/fleet-broker.service \
  && systemctl --user daemon-reload \
  && systemctl --user enable --now fleet-broker.service"
broker_after="$(broker_fingerprint after)"
pending_restarts=()
vapula_invocation=""
broker_invocation="$(ssh "$HOST" "systemctl --user show -p InvocationID --value fleet-broker.service" 2>/dev/null)" \
  || broker_invocation=""
read -r prior_broker_pending prior_broker_invocation prior_broker_fingerprint < <(STAMP="$stamp" python3 - <<'PY'
import json, os
try:
    prior = json.loads(os.environ.get("STAMP") or "{}")
except (TypeError, ValueError):
    prior = {}
pending = prior.get("pending_restarts", []) if isinstance(prior, dict) else []
invocation = prior.get("broker_invocation") if isinstance(prior, dict) else None
fingerprint = prior.get("broker_pending_fingerprint") if isinstance(prior, dict) else None
print("yes" if isinstance(pending, list) and "fleet-broker.service" in pending else "no",
      invocation if isinstance(invocation, str) and invocation else "-",
      fingerprint if isinstance(fingerprint, str) and fingerprint else "-")
PY
)
if [ "$broker_was_active" = no ]; then
  echo "broker started"
elif [ "$broker_before" = "$broker_after" ] && [ "$prior_broker_pending" = no ]; then
  echo "broker unchanged; not restarted"
elif [ "$prior_broker_pending" = yes ] && [ "$prior_broker_fingerprint" = "$broker_after" ] \
  && [ "$broker_installed_before" = "$broker_after" ] \
  && [ "$prior_broker_invocation" != - ] \
  && [ -n "$broker_invocation" ] && [ "$prior_broker_invocation" != "$broker_invocation" ]; then
  echo "broker restart observed since prior partial deploy"
else
  # A worker can receive a grant before its container exists. Checking Docker
  # and the scanner does not exclude a concurrent grant from either the
  # scanner or Vapula, even when check and restart share one remote shell.
  # Keep the running broker and its in-memory grants until an operator can
  # quiesce all grant producers and restart it deliberately.
  pending_restarts+=(fleet-broker.service)
  echo "broker changed; restart pending: quiesce grant producers before restarting fleet-broker.service." >&2
fi

# Shared skills: a checkout of the fleet-skills repository that workers mount
# read-only (fleet.settings.skills_dir). Fetched with the host's own SSH key,
# never the bot token: a repository the bot can see becomes a tracked fleet
# repo. A repository that cannot be reached leaves the current checkout (or
# none) in place and only warns; workers then start without fleet skills.
SKILLS_REPO="$FLEET_SKILLS_REPO"
ssh "$HOST" "dir=\$HOME/agent-fleet/skills; \
  if [ -z '${SKILLS_REPO}' ]; then echo 'skills: no FLEET_SKILLS_REPO; workers start without fleet skills'; \
  elif [ -d \$dir/.git ]; then \
    if git -C \$dir pull --ff-only --quiet; then echo \"skills: \$(git -C \$dir rev-parse --short HEAD)\"; \
    else echo 'skills: pull FAILED; keeping the current checkout' >&2; fi; \
  elif [ -e \$dir ]; then echo \"skills: \$dir is not a git checkout; workers start without fleet skills\" >&2; \
  elif git clone --quiet ${SKILLS_REPO} \$dir; then echo \"skills: cloned \$(git -C \$dir rev-parse --short HEAD)\"; \
  else echo 'skills: could not clone ${SKILLS_REPO}; workers start without fleet skills' >&2; fi"

# The worker registry Vapula reads holds worker keys and stays
# controller-only.
ssh "$HOST" "install -d -m 0700 \$HOME/agent-fleet/view"

# fleet-view (the retired Canvas Fleet page) is gone: remove an installed unit
# and the controller modules only it and the Canvas backend imported.
ssh "$HOST" "unit=\$HOME/.config/systemd/user/fleet-view.service; \
  if [ -f \$unit ]; then \
    systemctl --user disable --now fleet-view.service || true; \
    rm -f \$unit && systemctl --user daemon-reload && echo 'fleet-view: removed'; \
  fi; \
  rm -f ${DEST}/fleet/native_canvas.py ${DEST}/fleet/canvas_mirror.py \
    ${DEST}/fleet/view.py ${DEST}/fleet/view_events.py"

# The shared beads server (vap-y6j.6), optional. With BEADS_SERVER_HOST empty
# there is none: its units are stopped and disabled if an earlier deploy
# enabled them, and nothing is installed. Firewall rules an earlier deploy
# applied stay: they only drop ports nothing serves any more.
# Otherwise its firewall is already in place (the ROOT block above).
# The server itself starts only once an operator has created ~/beads-server
# and installed dolt; until then the units are installed and left stopped.
# beads-backup.timer runs only with BEADS_BACKUP_GIT_URL set.
# enable --now leaves a running unit alone, so one whose file this deploy
# changes is restarted; beads-backup.service is a oneshot the timer re-reads.
if [ -z "$BEADS_SERVER_HOST" ]; then
  beads_state="$(ssh "$HOST" "for u in beads-backup.timer beads-dolt.service; do \
    if systemctl --user is-enabled --quiet \$u || systemctl --user is-active --quiet \$u; then \
      systemctl --user disable --now \$u && echo \"beads-server: no BEADS_SERVER_HOST; \$u stopped\"; fi; done; \
    echo 'beads-server: no BEADS_SERVER_HOST; no shared beads server (scanner uses its local queue only)'")"
else
  if [ -n "$BEADS_BACKUP_GIT_URL" ]; then
    beads_units="beads-dolt.service beads-backup.timer"
    backup_off=""
  else
    beads_units="beads-dolt.service"
    backup_off="if systemctl --user is-enabled --quiet beads-backup.timer \
        || systemctl --user is-active --quiet beads-backup.timer; then \
        systemctl --user disable --now beads-backup.timer; fi; \
      echo 'beads-server: no BEADS_BACKUP_GIT_URL; beads-backup.timer off'; "
  fi
  scp "$SRC/scripts/beads-backup.sh" "$SRC/systemd/beads-dolt.service" \
    "$SRC/systemd/beads-backup.service" "$SRC/systemd/beads-backup.timer" "$HOST:$remote_stage/"
  beads_state="$(ssh "$HOST" "changed=; for u in ${beads_units}; do \
      systemctl --user is-active --quiet \$u && ! cmp -s '$remote_stage/'\$u \$HOME/.config/systemd/user/\$u \
        && changed=\"\$changed \$u\"; done; \
    if [ '${install_changed}' = yes ] && systemctl --user is-active --quiet beads-dolt.service; then \
      case \" \$changed \" in *' beads-dolt.service '*) ;; *) changed=\"\$changed beads-dolt.service\" ;; esac; fi; \
    install -m 0755 '$remote_stage/beads-backup.sh' \$HOME/.local/bin/beads-backup \
    && install -m 0644 '$remote_stage/beads-dolt.service' '$remote_stage/beads-backup.service' '$remote_stage/beads-backup.timer' \$HOME/.config/systemd/user/ \
    && systemctl --user daemon-reload \
    && { ${backup_off}:; } \
    && if [ -d \$HOME/beads-server ] && [ -x /usr/local/bin/dolt ]; then \
         systemctl --user enable --now ${beads_units} \
         && { [ -z \"\$changed\" ] || systemctl --user restart \$changed; } \
         && echo \"beads-server: enabled\${changed:+; restarted\$changed}\"; \
       else echo 'beads-server: ~/beads-server or dolt missing; not started'; fi")"
fi
echo "$beads_state"

# The scanner and Vapula share one venv: OpenCode workers need httpx.
# It must exist before the scan timer runs the scanner from it.
scp "$SRC/vapula-requirements.txt" "$HOST:/tmp/vapula-requirements.txt"
ssh "$HOST" "'${uv_bin}' venv --allow-existing --python /usr/bin/python3 \$HOME/agent-fleet/vapula-venv \
  && '${uv_bin}' pip install --python \$HOME/agent-fleet/vapula-venv/bin/python -r /tmp/vapula-requirements.txt \
  && rm -f /tmp/vapula-requirements.txt"

# Keep the host timer and the deployed scanner in lockstep.  The unit runs the
# scanner on the host from the controller directory against host-owned Beads
# state. Restored last, to its pre-deploy state: image and broker exist.
scp "$SRC/systemd/agent-fleet-scan.service" "$HOST:/tmp/agent-fleet-scan.service"
scp "$SRC/systemd/agent-fleet-scan.timer" "$HOST:/tmp/agent-fleet-scan.timer"
scp "$SRC/systemd/agent-fleet-mcp-tunnel.service" "$HOST:/tmp/agent-fleet-mcp-tunnel.service"
ssh "$HOST" "install -m 0644 /tmp/agent-fleet-scan.service \$HOME/.config/systemd/user/agent-fleet-scan.service \
  && install -m 0644 /tmp/agent-fleet-scan.timer \$HOME/.config/systemd/user/agent-fleet-scan.timer \
  && install -m 0644 /tmp/agent-fleet-mcp-tunnel.service \$HOME/.config/systemd/user/agent-fleet-mcp-tunnel.service \
  && rm -f /tmp/agent-fleet-scan.service /tmp/agent-fleet-scan.timer /tmp/agent-fleet-mcp-tunnel.service \
  && systemctl --user daemon-reload \
  && ${scan_timer_restore}"
# The remote MCP SSH tunnel is enabled by hand (docs/remote-mcps.md). With no host
# configured it is stopped, since ssh with no destination would restart-loop;
# a running one restarts when the configuration changed.
if [ -z "$FLEET_MCP_TUNNEL_HOST" ]; then
  ssh "$HOST" "if systemctl --user is-enabled --quiet agent-fleet-mcp-tunnel.service \
      || systemctl --user is-active --quiet agent-fleet-mcp-tunnel.service; then \
    systemctl --user disable --now agent-fleet-mcp-tunnel.service && echo 'mcp tunnel: no host; stopped'; fi"
elif [ "$install_changed" = yes ]; then
  ssh "$HOST" "if systemctl --user is-active --quiet agent-fleet-mcp-tunnel.service; then \
    systemctl --user restart agent-fleet-mcp-tunnel.service && echo 'mcp tunnel: restarted'; fi"
fi
if [ "$scan_timer_state" != new ] && [ "${scan_timer_state#* }" = inactive ]; then
  echo "scan timer was stopped before this deploy; left stopped" >&2
fi
scp "$SRC/systemd/agent-fleet-watchdog.service" "$HOST:/tmp/agent-fleet-watchdog.service"
scp "$SRC/systemd/agent-fleet-watchdog.timer" "$HOST:/tmp/agent-fleet-watchdog.timer"
ssh "$HOST" "mkdir -p \$HOME/.local/state/agent-fleet \
 && install -m 0644 /tmp/agent-fleet-watchdog.service \$HOME/.config/systemd/user/agent-fleet-watchdog.service \
 && install -m 0644 /tmp/agent-fleet-watchdog.timer \$HOME/.config/systemd/user/agent-fleet-watchdog.timer \
 && rm -f /tmp/agent-fleet-watchdog.service /tmp/agent-fleet-watchdog.timer \
 && systemctl --user daemon-reload \
 && ${watchdog_timer_restore}"

# Vapula. The UI is built here, never on the host, and only dist/ is
# shipped. The unit starts only once ~/.config/vapula/config.json
# exists: contacts and password hashes are the owner's to create, with
# python3 -m vapula.bootstrap on the host (vapula/bootstrap.py). Unfinished
# Recorded OpenCode turns with durable session IDs can be reattached after a
# restart. Other direct workers still defer it, as does an uncertain listing.
# Agent pictures live in ~/agent-fleet/avatars, outside the UI directory that
# each deploy replaces. On first start Vapula writes
# ~/.config/agent-fleet/fleet-settings.json from config.json and the
# bundled portraits; after that the settings page owns agents and models.
(cd "$SRC/vapula-ui" && npm ci && npm run build)
tar -C "$SRC/vapula-ui/dist" -cf - . | ssh "$HOST" "rm -rf \$HOME/agent-fleet/vapula-ui \
  && mkdir -p \$HOME/agent-fleet/vapula-ui && tar -C \$HOME/agent-fleet/vapula-ui -xf -"
scp "$SRC/systemd/vapula.service" "$HOST:/tmp/vapula.service"
# Before vap-oek8.3 Vapula ran as fleet-messenger.service with its config in
# ~/.config/agent-fleet/messenger.json and its database in
# ~/.local/state/fleet-messenger. While that unit is installed, vapula.service
# is not enabled (both would bind 8800 at boot): the move happens below with
# the restart, once no direct worker runs, because the database moves with
# Vapula stopped.
vapula_state="$(ssh "$HOST" "install -d -m 0755 \$HOME/agent-fleet/avatars \
  && install -m 0644 /tmp/vapula.service \$HOME/.config/systemd/user/vapula.service \
  && rm -f /tmp/vapula.service && systemctl --user daemon-reload \
  && if [ -f \$HOME/.config/systemd/user/fleet-messenger.service ]; then echo 'vapula: migrate'; \
     elif [ -f \$HOME/.config/vapula/config.json ]; then systemctl --user enable vapula.service \
       && echo 'vapula: enabled'; \
     else echo 'vapula: no ~/.config/vapula/config.json; not started. Create it on the host with:'; \
       echo '  cd ~/agent-fleet/controller && python3 -m vapula.bootstrap --start'; fi")"
echo "$vapula_state"
vapula_restarted=no
if [[ "$vapula_state" == *"vapula: enabled"* || "$vapula_state" == *"vapula: migrate"* ]]; then
  if ! direct_workers="$(ssh "$HOST" "docker ps --format '{{.Names}}' --filter name=^fleet-direct-")"; then
    direct_workers="unknown"
  fi
  report=""
  names="$(tr -s '[:space:]' ' ' <<<"$direct_workers")"
  if [ -n "$direct_workers" ] && [ "$direct_workers" != unknown ] \
      && [[ "$names" =~ ^[A-Za-z0-9_.\ -]+$ ]]; then
    report="$(ssh "$HOST" "PYTHONPATH=${DEST} python3 -m vapula.direct_containers ${names}")" || report=""
  fi
  reattachable=no
  if [ -n "$report" ] && [[ "$vapula_state" != *"vapula: migrate"* ]]; then
    expected="$(wc -w <<<"$names")"
    actual="$(wc -l <<<"$report")"
    if [ "$actual" -eq "$expected" ] && awk -F '\t' \
        'NF != 2 || $1 !~ /^[A-Za-z0-9_.-]+$/ || ($2 != "reattachable" && $2 != "finished") { exit 1 }' \
        <<<"$report"; then
      reattachable=yes
    fi
  fi
  if [ -z "$direct_workers" ] || [ "$reattachable" = yes ]; then
    if [[ "$vapula_state" == *"vapula: migrate"* ]]; then
      # Each move happens once: a target that exists is never overwritten,
      # so a re-run after a partial move picks up where it stopped.
      ssh "$HOST" "set -e; systemctl --user disable --now fleet-messenger.service; \
        mv_once() { if [ -e \"\$1\" ] && [ ! -e \"\$2\" ]; then mv \"\$1\" \"\$2\"; fi; }; \
        install -d -m 0700 \$HOME/.config/vapula \$HOME/.local/state/vapula; \
        mv_once \$HOME/.config/agent-fleet/messenger.json \$HOME/.config/vapula/config.json; \
        mv_once \$HOME/.config/agent-fleet/messenger-gitea-token \$HOME/.config/vapula/gitea-token; \
        mv_once \$HOME/agent-fleet/messenger-token \$HOME/agent-fleet/vapula-token; \
        for suffix in '' -wal -shm; do \
          mv_once \$HOME/.local/state/fleet-messenger/messenger.db\$suffix \$HOME/.local/state/vapula/vapula.db\$suffix; \
        done; \
        rmdir \$HOME/.local/state/fleet-messenger 2>/dev/null || true; \
        rm -f \$HOME/.config/systemd/user/fleet-messenger.service; \
        rm -rf \$HOME/agent-fleet/messenger-venv \$HOME/agent-fleet/messenger-ui; \
        sudo rm -f /usr/local/sbin/messenger-firewall; \
        docker image rm fleet-worker:messenger-active >/dev/null 2>&1 || true; \
        systemctl --user daemon-reload; \
        if [ -f \$HOME/.config/vapula/config.json ]; then systemctl --user enable vapula.service; fi"
      # ROOT: the move above removes the retired /usr/local/sbin/messenger-firewall.
      root_actions+=("rm /usr/local/sbin/messenger-firewall")
      echo "vapula: moved from fleet-messenger.service"
    fi
    # The scanner's client must be allowed to report outcomes (no token
    # rotation); done before the restart so the restart applies it.
    ssh "$HOST" "PYTHONPATH=${DEST} python3 -m vapula.apitoken --grant-scanner-outcomes \$HOME/agent-fleet/vapula-token" \
      || echo "vapula: could not check the scanner client's may_report_outcomes" >&2
    # The port rules change what workers can reach, so they are applied with
    # the restart and never under a running job; the unit's ExecStartPre
    # applies them again before Vapula can launch a worker. ROOT.
    ssh "$HOST" "sudo /usr/local/sbin/vapula-firewall && systemctl --user restart vapula.service"
    root_actions+=("vapula-firewall")
    vapula_restarted=yes
    echo "vapula restarted"
    # The package was called messenger before vap-oek8.2. Its old copy goes
    # only once the restarted service runs from vapula/: a running Vapula
    # still imports from it lazily.
    ssh "$HOST" "rm -rf ${DEST}/messenger ${DEST}/fleet/messenger_client.py"
  else
    pending_restarts+=(vapula.service)
    vapula_invocation="$(ssh "$HOST" "systemctl --user show -p InvocationID --value vapula.service" 2>/dev/null)" \
      || vapula_invocation=""
    echo "vapula restart pending: direct workers cannot all be reattached." >&2
    # Name each blocker and say whether Vapula's store knows it. Vapula
    # reaps only containers it recorded (Docker is shared), so an unrecorded
    # one (started before names were recorded, or lost in a crash) would
    # block every restart; it is reported, never removed, here.
    if [ -n "$report" ]; then
      sed 's/^/  /' <<<"$report" >&2
      if grep -q 'unrecorded$' <<<"$report"; then
        echo "  'unrecorded' containers are never reaped by Vapula. If no one still needs one:" >&2
        echo "    ssh ${HOST} docker rm --force --volumes NAME" >&2
      fi
    elif [ "$direct_workers" != unknown ]; then
      sed 's/^/  /' <<<"$direct_workers" >&2
    fi
    if [[ "$vapula_state" == *"vapula: migrate"* ]]; then
      echo "  once none run, deploy again: Vapula still runs as fleet-messenger.service until then" >&2
    else
      echo "  once none run: ssh ${HOST} systemctl --user restart vapula.service" >&2
    fi
  fi
fi

# Prove the worker ports from a throwaway container on fleet-workers, as a
# worker connects. 8800 must not answer on docker0, the fleet-workers gateway
# or the host's LAN address (each is resolved on the host), and a probe that cannot
# run or reports less than all three fails the deploy. 8801 must answer once
# a Vapula restarted by this deploy has bound it. While the restart is
# pending the rules may not be applied yet, so both are only reported then.
tries=1
[ "$vapula_restarted" = yes ] && tries=30
ports="$(ssh "$HOST" "lan=\$(ip -4 route get 1.1.1.1 | grep -o 'src [0-9.]*' | cut -d' ' -f2); \
  gateway=\$(docker network inspect -f '{{range .IPAM.Config}}{{.Gateway}}{{end}}' fleet-workers); \
  docker run --rm --network fleet-workers fleet-worker:latest bash -c '\
    for a in \"\$@\"; do curl -s -m 3 -o /dev/null http://\$a:8800/; rc=\$?; \
      case \$rc in 0) echo \$a:8800 open ;; 7|28) echo \$a:8800 blocked ;; *) echo \$a:8800 error \$rc ;; esac; \
    done; \
    for i in \$(seq ${tries}); do curl -s -m 3 -o /dev/null http://${DOCKER_IP}:8801/ && { echo 8801 open; exit 0; }; \
      sleep 2; done; echo 8801 closed' probe ${DOCKER_IP} \"\$gateway\" \"\$lan\"")" || ports=""
blocked="$(grep -cE '^[0-9.]+:8800 blocked$' <<<"$ports" || true)"
open="$(grep -cE '^[0-9.]+:8800 open$' <<<"$ports" || true)"
if [ "$((blocked + open))" -ne 3 ]; then
  echo "could not check whether fleet workers reach Vapula's port 8800: ${ports:-no output}" >&2
  exit 1
fi
if [ "$open" -gt 0 ]; then
  if [ "$vapula_restarted" = yes ]; then
    echo "fleet workers can reach Vapula's port 8800: $(tr '\n' ' ' <<<"$ports")" >&2
    exit 1
  fi
  echo "fleet workers still reach Vapula's port 8800; vapula-firewall applies at Vapula's next start" >&2
fi
if [[ "$ports" != *"8801 open"* ]]; then
  if [ "$vapula_restarted" = yes ]; then
    echo "fleet workers cannot reach Vapula's worker listener on ${DOCKER_IP}:8801" >&2
    exit 1
  fi
  echo "worker listener ${DOCKER_IP}:8801 is not up yet; it starts with Vapula's next restart" >&2
fi
echo "worker ports: $(tr '\n' ' ' <<<"$ports")"

# The Sysbox runtime for live checks (vap-cxyn.9; docs/runbook.md, "Live-check
# sandbox"). Last, so a failed install can stop nothing else this deploy does.
# Nothing uses it while it is missing, so a skip (low disk, no download) only
# warns; a failed install fails the deploy, because it may have left dpkg or
# daemon.json half done. ROOT: it runs apt-get and writes /etc/docker, so it
# runs as root with bash, from the staging directory this deploy just made.
scp "$SRC/scripts/sysbox-install.sh" "$HOST:$remote_stage/"
sysbox_state="$(ssh "$HOST" "sudo bash '$remote_stage/sysbox-install.sh' '$remote_stage'")" || sysbox_state=""
case "$sysbox_state" in
  "sysbox: present") echo "$sysbox_state"; root_actions+=("sysbox-install.sh (present)") ;;
  "sysbox: installed "*) echo "$sysbox_state"; root_actions+=("sysbox-install.sh (installed)") ;;
  "sysbox: skipped: "*) echo "${sysbox_state}; live checks cannot run until it is installed" >&2
     root_actions+=("sysbox-install.sh (skipped)") ;;
  *) echo "could not install the Sysbox runtime: ${sysbox_state:-no output}" >&2; exit 1 ;;
esac
echo "root actions: $(IFS=';'; echo "${root_actions[*]}" | sed 's/;/; /g')"
if [ "${#pending_restarts[@]}" -gt 0 ]; then
  partial_stamp="$(HEAD_SHA="$head" BRANCH="$branch" LOCAL_DIRTY="$local_dirty" DEST="$DEST" STAMP="$stamp" PENDING="${pending_restarts[*]}" BROKER_INVOCATION="$broker_invocation" BROKER_FINGERPRINT="$broker_after" VAPULA_INVOCATION="$vapula_invocation" python3 - <<'PY'
import json, os, shlex, time
stamp_str = os.environ.get("STAMP", "").strip()
prior = {}
if stamp_str:
    try:
        prior = json.loads(stamp_str)
    except Exception:
        prior = {}
prior_commit = prior.get("active", {}).get("commit") or prior.get("commit")
prior_branch = prior.get("active", {}).get("branch") or prior.get("branch")
now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
pending = os.environ.get("PENDING", "").split()
body = json.dumps({
    "commit": prior_commit or os.environ["HEAD_SHA"],
    "branch": prior_branch or os.environ["BRANCH"],
    "dirty": os.environ["LOCAL_DIRTY"] == "true",
    "deployed_at": now,
    "status": "partial",
    "staged": {
        "commit": os.environ["HEAD_SHA"],
        "branch": os.environ["BRANCH"],
        "dirty": os.environ["LOCAL_DIRTY"] == "true",
        "staged_at": now,
    },
    "active": {
        "commit": prior_commit,
        "branch": prior_branch,
        "status": "running" if prior_commit else "none",
    },
    "pending_restarts": pending,
    **({"broker_invocation": os.environ.get("BROKER_INVOCATION") or None}
       if "fleet-broker.service" in pending else {}),
    **({"broker_pending_fingerprint": os.environ.get("BROKER_FINGERPRINT") or None}
       if "fleet-broker.service" in pending else {}),
    **({"vapula_invocation": os.environ.get("VAPULA_INVOCATION") or None}
       if "vapula.service" in pending else {}),
})
dest = os.environ["DEST"]
print(f"printf '%s\\n' {shlex.quote(body)} > {dest}/DEPLOYED.json.tmp"
      f" && mv {dest}/DEPLOYED.json.tmp {dest}/DEPLOYED.json")
PY
)"
  ssh "$HOST" "$partial_stamp"
  echo "deploy PARTIAL: restart pending for ${pending_restarts[*]}" >&2
  exit 3
fi

active_stamp="$(HEAD_SHA="$head" BRANCH="$branch" LOCAL_DIRTY="$local_dirty" DEST="$DEST" python3 - <<'PY'
import json, os, shlex, time
now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
body = json.dumps({
    "commit": os.environ["HEAD_SHA"],
    "branch": os.environ["BRANCH"],
    "dirty": os.environ["LOCAL_DIRTY"] == "true",
    "deployed_at": now,
    "status": "active",
    "staged": {
        "commit": os.environ["HEAD_SHA"],
        "branch": os.environ["BRANCH"],
        "dirty": os.environ["LOCAL_DIRTY"] == "true",
        "deployed_at": now,
    },
    "active": {
        "commit": os.environ["HEAD_SHA"],
        "branch": os.environ["BRANCH"],
        "dirty": os.environ["LOCAL_DIRTY"] == "true",
        "status": "running",
        "verified_at": now,
    },
    "pending_restarts": [],
})
dest = os.environ["DEST"]
print(f"printf '%s\\n' {shlex.quote(body)} > {dest}/DEPLOYED.json.tmp"
      f" && mv {dest}/DEPLOYED.json.tmp {dest}/DEPLOYED.json")
PY
)"
ssh "$HOST" "$active_stamp"
ssh "$HOST" "PYTHONPATH=${DEST} python3 -m vapula.operator_install finalize \
  \$HOME/.config/agent-fleet/install.env ${ui_managed} ${ui_source} ${ui_sha}"
echo "deploy OK"
