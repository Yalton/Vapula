#!/usr/bin/env bash
# Install or remove the Vapula compute runner on a pool host. Experimental.
# What it does and why: runner/README.md ("Installing on a pool host") and
# docs/runbook.md ("Compute pool"). The design is docs/compute-offload.md.
#
# Two kinds of step, kept apart. The runner's own account does everything that
# needs no root (install, uninstall). The steps that need root (the fence for
# run containers, the data port in the host firewall, lingering) are separate
# commands the owner runs with sudo (root-install, root-uninstall, root-check).
#
# Secrets (ticket secret, runner token) are read from a file or from standard
# input by the Python helper below. They are never on a command line, in the
# environment or in a shell variable, and nothing here prints them.

set -euo pipefail

PROGRAM=install.sh
SRC=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

# The runner's account. The user unit (systemd/vapula-runner.service) names the
# first two with %h, so they are not options. A system unit (the fence) runs
# this script with no HOME at all; the root steps use none of these paths.
HOME=${HOME:-/nonexistent}
CODE_DIR="$HOME/vapula-runner"
CONFIG_DIR="$HOME/.config/vapula-runner"
CONFIG="$CONFIG_DIR/config.json"
STATE_DIR="$HOME/.local/share/vapula-runner"
WORK_ROOT="$STATE_DIR/work"
UNIT_DIR="$HOME/.config/systemd/user"
UNIT=vapula-runner.service

# The run network and its fence. Both halves of the install must agree on
# these, so they are not options either.
NETWORK=vapula-run
BRIDGE=vaprun0
LABEL=vapula.runner=1
CHAIN_FWD=VAPULA-RUN-FWD
CHAIN_IN=VAPULA-RUN-IN
NFT_TABLE=vapula_run_fence
# What a run container may not reach: private, carrier-shared and link-local
# addresses. Everything else (the internet) stays open.
BLOCKED="10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10 169.254.0.0/16"

# Root's side.
ROOT_LIB=/usr/local/lib/vapula-runner
ROOT_ETC=/etc/vapula-runner
FENCE_CONF="$ROOT_ETC/fence.conf"
FENCE_UNIT=vapula-runner-fence.service
FENCE_UNIT_PATH="/etc/systemd/system/$FENCE_UNIT"
FENCE_TIMER=vapula-runner-fence.timer
FENCE_TIMER_PATH="/etc/systemd/system/$FENCE_TIMER"
MARKER_DIR=/run/vapula-runner
MARKER="$MARKER_DIR/fence-$BRIDGE"

PYTHON_NEEDS="the runner needs tarfile extraction filters: Python 3.12 or later, or 3.11.4, 3.10.12, 3.9.17 and later patch releases"

DRY=0

usage() {
    cat <<EOF
usage: $PROGRAM COMMAND [options]

As the account that runs the runner (in the docker group; never root):
  install         copy the code to ~/vapula-runner, write the configuration
                  (mode 600), make the work root and the run network, check
                  the interpreter, then enable and start the user unit
  uninstall       stop and remove the unit, the runner's containers, volumes,
                  run network and images, the work root, the configuration
                  and the code
  check-python    say whether an interpreter can run the runner
  check-clean     list what is left of the runner on this host; exit 1 if
                  anything is

As root (the owner runs these; nothing else here uses root):
  root-install    the fence that keeps run containers off private addresses,
                  the data port in ufw when ufw is active, and lingering
  root-uninstall  remove what root-install added
  root-check      show whether the fence is in place

Every command takes --dry-run: print what would be done and change nothing.

install options:
  --host ADDRESS         the address the data port listens on (required with
                         a new configuration)
  --port N               the data port (default 8787)
  --image NAME           an image runs may use; repeat (required with a new
                         configuration)
  --default-image NAME   the image of a run that names none
  --label NAME           what this host offers; repeat
  --controller-url URL   join the pool of the controller at http://HOST:PORT
  --set KEY=VALUE        any other configuration key (runner/README.md), the
                         value as JSON; repeat. Not the two secrets.
  --secrets-file FILE    read ticket_secret=... and runner_token=... lines
                         from FILE (mode 600), or the output of
                         'python3 -m vapula.apitoken --runner NAME' as it is
  --secrets-stdin        the same, from standard input
  --secrets-from-config  keep the secrets of the configuration that is there
  --python PATH          the interpreter for the unit (default: python3 if it
                         can run the runner, else 'uv python find 3.12')
  --build-images         build each --image named NAME:local from images/NAME
  --no-fence             leave runs on Docker's default bridge, with no fence
                         (run containers can then reach the home network)
  --no-start             install the unit but do not enable or start it
  With none of the three --secrets options the configuration that is there is
  left as it is and only the code and the unit are replaced.

uninstall options:
  --keep-images          leave the images the configuration allows

check-python options:
  --python PATH          the interpreter to check (default: as install)

root-install options:
  --user NAME            the account that runs the runner (default: the one
                         that called sudo)
  --port N               the data port (default 8787)
  --allow-from RANGE     with ufw active, let this source range reach the
                         data port, such as 192.0.2.0/24; repeat
  --no-data-port-rule    do not touch ufw
  --allow ADDRESS:PORT   let run containers reach this one private address
                         and TCP port (a package cache or registry); repeat
  --allow-dns WHAT       auto (default): let run containers ask the private
                         name servers of this host, port 53 only, so that
                         names resolve; none; or addresses joined by commas
  --resolv-conf FILE     where 'auto' reads name servers from (default: as
                         Docker does, /etc/resolv.conf or systemd-resolved's)
  --no-fence             only the data port and lingering

root-uninstall options:
  --force                also when the runner's user unit is still installed
EOF
}

say() { printf '%s\n' "$*"; }
warn() { printf '%s: %s\n' "$PROGRAM" "$*" >&2; }
die() { warn "$*"; exit 2; }

# Run a command that changes something, or print it under --dry-run.
run() {
    if [ "$DRY" = 1 ]; then
        printf '+'
        printf ' %q' "$@"
        printf '\n'
    else
        "$@"
    fi
}

# write_file PATH MODE: the content comes on standard input.
write_file() {
    local path=$1 mode=$2
    if [ "$DRY" = 1 ]; then
        say "+ write $path (mode $mode):"
        sed 's/^/    /'
    else
        local tmp="$path.new.$$"
        (umask 077 && cat >"$tmp")
        chmod "$mode" "$tmp"
        mv -f "$tmp" "$path"
    fi
}

have() { command -v "$1" >/dev/null 2>&1; }

need_value() { [ $# -ge 2 ] || die "$1 needs a value"; }

# --- addresses ----------------------------------------------------------------

is_ipv4() {
    local address=$1 part
    [[ $address =~ ^([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})$ ]] || return 1
    for part in "${BASH_REMATCH[@]:1}"; do
        [ "$((10#$part))" -le 255 ] || return 1
    done
}

is_range() {    # an IPv4 address, or one with a prefix length
    local address=${1%%/*}
    is_ipv4 "$address" || return 1
    [ "$1" = "$address" ] && return 0
    [[ ${1#*/} =~ ^[0-9]{1,2}$ ]] && [ "$((10#${1#*/}))" -le 32 ]
}

is_port() { [[ $1 =~ ^[0-9]{1,5}$ ]] && [ "$((10#$1))" -ge 1 ] && [ "$((10#$1))" -le 65535 ]; }

is_allow() { [[ $1 == *:* ]] && is_range "${1%:*}" && is_port "${1##*:}"; }

# Whether an IPv4 address is in one of the BLOCKED ranges.
is_private() {
    local a b
    IFS=. read -r a b _ <<<"$1"
    a=$((10#$a)) b=$((10#$b))
    [ "$a" -eq 10 ] || { [ "$a" -eq 172 ] && [ "$b" -ge 16 ] && [ "$b" -le 31 ]; } \
        || { [ "$a" -eq 192 ] && [ "$b" -eq 168 ]; } || { [ "$a" -eq 100 ] && [ "$b" -ge 64 ] && [ "$b" -le 127 ]; } \
        || { [ "$a" -eq 169 ] && [ "$b" -eq 254 ]; }
}

# --- the interpreter ----------------------------------------------------------

python_ok() {
    "$1" -c 'import sys, tarfile; sys.exit(0 if hasattr(tarfile, "data_filter") else 3)' >/dev/null 2>&1
}

python_version() {
    "$1" -c 'import sys; print(".".join(map(str, sys.version_info[:3])))' 2>/dev/null || say unknown
}

find_uv() {
    if have uv; then
        command -v uv
    elif [ -x "$HOME/.local/bin/uv" ]; then
        say "$HOME/.local/bin/uv"
    else
        return 1
    fi
}

python_help() {
    cat >&2 <<EOF
$PROGRAM: $PYTHON_NEEDS.
  A host whose system Python is older (Debian 12 has 3.11.2) needs another
  interpreter, and nothing else of the system changes:
      uv python install 3.12
  Then run this again: it finds that interpreter with 'uv python find 3.12'.
  Or name one with --python PATH.
EOF
}

# Print the absolute path of an interpreter that can run the runner, or explain and fail.
# $1: the interpreter the caller named, or empty.
pick_python() {
    local asked=$1 found uv
    if [ -n "$asked" ]; then
        found=$(command -v "$asked" 2>/dev/null) || die "--python $asked: no such program"
        if ! python_ok "$found"; then
            warn "$found is Python $(python_version "$found"), which cannot run the runner"
            python_help
            return 2
        fi
    else
        found=$(command -v python3 2>/dev/null) || found=
        if [ -z "$found" ] || ! python_ok "$found"; then
            local system=$found
            found=
            if uv=$(find_uv); then
                found=$("$uv" python find 3.12 2>/dev/null) || found=
                if [ -n "$found" ] && ! python_ok "$found"; then
                    found=
                fi
            fi
            if [ -z "$found" ]; then
                if [ -n "$system" ]; then
                    warn "$system is Python $(python_version "$system"), which cannot run the runner"
                else
                    warn "no python3 on PATH"
                fi
                python_help
                return 2
            fi
        fi
    fi
    case $found in
        /*) ;;
        *) found="$PWD/$found" ;;
    esac
    # The path goes into the unit's ExecStart as it is.
    [[ $found =~ ^/[A-Za-z0-9._/+@-]+$ ]] || die "the interpreter's path has characters a unit file cannot hold: $found"
    say "$found"
}

# --- the configuration file ---------------------------------------------------

# Runs under the interpreter chosen for the unit. It is the only code that sees
# the secrets: it reads them itself, from the file or standard input, checks
# the whole configuration with the runner's own rules, and writes it mode 600.
read -r -d '' CONFIG_HELPER <<'PYTHON' || true
import argparse
import json
import os
import stat
import sys

SECRET_KEYS = ("ticket_secret", "runner_token")


def fail(message):
    print("install.sh: " + message, file=sys.stderr)
    sys.exit(2)


def parse_secrets(text):
    """ticket_secret=... and runner_token=... lines, or the two values each on the line after
    the one that announces it, as `python3 -m vapula.apitoken --runner NAME` prints them."""
    found, previous = {}, ""
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, equals, value = line.partition("=")
        if equals and key.strip() in SECRET_KEYS:
            found[key.strip()] = value.strip()
        elif previous.startswith("ticket secret"):
            found["ticket_secret"] = line
        elif previous.startswith("runner token"):
            found["runner_token"] = line
        previous = line
    return found


def read_private(path, what):
    try:
        with open(path, "rb") as handle:
            mode = os.fstat(handle.fileno()).st_mode
            if not stat.S_ISREG(mode):
                fail(f"{what} {path} is not a regular file")
            if mode & 0o077:
                fail(f"{what} {path} holds secrets and must be readable by its owner only (chmod 600)")
            return handle.read().decode("utf-8", "replace")
    except OSError as error:
        fail(f"cannot read {what} {path}: {error.strerror}")


def load_secrets(source, config_path):
    if source == "config":
        try:
            old = json.loads(read_private(config_path, "the configuration"))
        except ValueError:
            fail(f"{config_path} is not JSON; give the secrets with --secrets-file or --secrets-stdin")
        if not isinstance(old, dict):
            fail(f"{config_path} is not a JSON object")
        found = {key: old[key] for key in SECRET_KEYS if isinstance(old.get(key), str) and old[key]}
    elif source == "-":
        found = parse_secrets(sys.stdin.read())
    else:
        found = parse_secrets(read_private(source, "the secrets file"))
    if not found.get("ticket_secret"):
        fail("no ticket secret given: a line ticket_secret=..., or the output of "
             "'python3 -m vapula.apitoken --runner NAME'")
    return found


def write(args):
    sys.path.insert(0, args.source)
    try:
        from vapula_runner.server import Config, ConfigError
    except ImportError as error:
        fail(f"this interpreter cannot run the runner: {error}")
    secrets = load_secrets(args.secrets, args.config)
    raw = {"host": args.host, "port": args.port, "work_root": args.work_root,
           "ticket_secret": secrets["ticket_secret"], "images": args.image}
    if args.default_image:
        raw["default_image"] = args.default_image
    if args.network:
        raw["docker_network"] = args.network
    if args.label:
        raw["labels"] = args.label
    if args.controller_url:
        raw["controller_url"] = args.controller_url
    if secrets.get("runner_token"):
        raw["runner_token"] = secrets["runner_token"]
    for item in args.set:
        key, equals, value = item.partition("=")
        if not equals or not key:
            fail(f"--set takes KEY=VALUE, not {item}")
        if key in SECRET_KEYS:
            fail(f"--set {key}: a secret is never given on the command line; use --secrets-file or --secrets-stdin")
        try:
            raw[key] = json.loads(value)
        except ValueError:
            raw[key] = value
    if raw.get("controller_url") and not raw.get("runner_token"):
        fail("--controller-url needs the runner token too: a line runner_token=vaprun_... with the ticket secret")
    if raw.get("runner_token") and not raw.get("controller_url"):
        fail("a runner token was given without --controller-url; give both, or the ticket secret alone")
    try:
        Config(**raw)
    except ConfigError as error:
        fail(f"the configuration would be refused by the runner: {error}")
    except TypeError:
        fail("the configuration has a key the runner does not know; see runner/README.md, \"Configuration file\"")
    if args.dry_run:
        shown = {key: "<hidden>" if key in SECRET_KEYS else value for key, value in raw.items()}
        print(f"+ write {args.config} (mode 600):")
        for line in json.dumps(shown, indent=2).splitlines():
            print("    " + line)
        return
    temporary = args.config + ".new"
    handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(handle, 0o600)
        os.write(handle, (json.dumps(raw, indent=2) + "\n").encode())
    finally:
        os.close(handle)
    os.replace(temporary, args.config)


def read(args):
    """One value that is not a secret, a list as one item per line. Nothing when it is not there."""
    if args.key in SECRET_KEYS:
        fail("a secret is never printed")
    try:
        with open(args.config, "rb") as handle:
            raw = json.loads(handle.read().decode("utf-8"))
    except (OSError, ValueError):
        sys.exit(1)
    value = raw.get(args.key) if isinstance(raw, dict) else None
    if isinstance(value, list):
        for item in value:
            if isinstance(item, str) and "\n" not in item:
                print(item)
    elif isinstance(value, (str, int, float)) and not isinstance(value, bool):
        print(value)


def main():
    parser = argparse.ArgumentParser(prog="install.sh configuration helper")
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("write")
    one.add_argument("--config", required=True)
    one.add_argument("--source", required=True)
    one.add_argument("--secrets", required=True)
    one.add_argument("--host", required=True)
    one.add_argument("--port", type=int, required=True)
    one.add_argument("--work-root", required=True)
    one.add_argument("--network", default="")
    one.add_argument("--controller-url", default="")
    one.add_argument("--default-image", default="")
    one.add_argument("--image", action="append", default=[])
    one.add_argument("--label", action="append", default=[])
    one.add_argument("--set", action="append", default=[])
    one.add_argument("--dry-run", action="store_true")
    two = commands.add_parser("read")
    two.add_argument("config")
    two.add_argument("key")
    args = parser.parse_args()
    write(args) if args.command == "write" else read(args)


main()
PYTHON

# config_value PYTHON KEY: a value of the installed configuration that is not a secret.
config_value() {
    [ -e "$CONFIG" ] || return 0
    "$1" -c "$CONFIG_HELPER" read "$CONFIG" "$2" 2>/dev/null || true
}

# --- install (the runner's account) -------------------------------------------

not_root() {
    [ "$(id -u)" -ne 0 ] || die "$1 runs as the account that runs the runner, not as root; the root steps are root-install and root-uninstall"
}

docker_usable() { have docker && docker version >/dev/null 2>&1; }

# Make the run network, or check that the one there is ours.
ensure_network() {
    local bridge
    if bridge=$(docker network inspect "$NETWORK" --format '{{index .Options "com.docker.network.bridge.name"}}' 2>/dev/null); then
        [ "$bridge" = "$BRIDGE" ] || die "a Docker network named $NETWORK exists and is not on the bridge $BRIDGE, so the fence would not hold it; remove it (docker network rm $NETWORK) and run this again"
        say "the run network $NETWORK is there (bridge $BRIDGE)"
        return
    fi
    # A fixed bridge name, so that the fence can name the interface; no traffic between two
    # runs; no IPv6, which the fence does not cover.
    run docker network create --driver bridge --ipv6=false \
        --opt "com.docker.network.bridge.name=$BRIDGE" \
        --opt com.docker.network.bridge.enable_icc=false \
        --label "$LABEL" "$NETWORK"
}

copy_code() {
    if [ "$SRC" = "$CODE_DIR" ]; then
        say "running from $CODE_DIR: the code is not copied"
        return
    fi
    run mkdir -p "$CODE_DIR"
    run rm -rf "$CODE_DIR/vapula_runner" "$CODE_DIR/images" "$CODE_DIR/systemd"
    run cp -R "$SRC/vapula_runner" "$SRC/images" "$SRC/systemd" "$CODE_DIR/"
    run cp "$SRC/install.sh" "$CODE_DIR/"; [ ! -e "$SRC/README.md" ] || run cp "$SRC/README.md" "$CODE_DIR/"  # a bundle has none
    run find "$CODE_DIR" -depth -name __pycache__ -exec rm -rf '{}' ';'
}

render_unit() {    # $1: the interpreter, $2: 1 with the fence
    if [ "$2" = 1 ]; then
        sed -e "s|@PYTHON@|$1|" "$SRC/systemd/$UNIT"
    else
        sed -e "s|@PYTHON@|$1|" -e '/^# The fence keeps/,/^ExecStartPre=/d' "$SRC/systemd/$UNIT"
    fi
}

cmd_install() {
    local host="" port=8787 default_image="" controller="" secrets="" python="" build=0 fence=1 start=1
    local -a images=() labels=() sets=()
    while [ $# -gt 0 ]; do
        case $1 in
            --host) need_value "$@"; host=$2; shift 2 ;;
            --port) need_value "$@"; port=$2; shift 2 ;;
            --image) need_value "$@"; images+=("$2"); shift 2 ;;
            --default-image) need_value "$@"; default_image=$2; shift 2 ;;
            --label) need_value "$@"; labels+=("$2"); shift 2 ;;
            --controller-url) need_value "$@"; controller=$2; shift 2 ;;
            --set) need_value "$@"; sets+=("$2"); shift 2 ;;
            --secrets-file) need_value "$@"; [ -z "$secrets" ] || die "give one --secrets option"; secrets=$2; shift 2
                [ "$secrets" != - ] && [ "$secrets" != config ] || secrets="./$secrets" ;;
            --secrets-stdin) [ -z "$secrets" ] || die "give one --secrets option"; secrets=-; shift ;;
            --secrets-from-config) [ -z "$secrets" ] || die "give one --secrets option"; secrets=config; shift ;;
            --python) need_value "$@"; python=$2; shift 2 ;;
            --build-images) build=1; shift ;;
            --no-fence) fence=0; shift ;;
            --no-start) start=0; shift ;;
            --dry-run) DRY=1; shift ;;
            --ticket-secret|--runner-token|--token|--secret)
                die "$1: a secret is never given on the command line; use --secrets-file FILE or --secrets-stdin" ;;
            *) die "install: unknown option $1 (see --help)" ;;
        esac
    done
    not_root install
    is_port "$port" || die "--port must be a port number, not $port"
    [ -f "$SRC/systemd/$UNIT" ] && [ -d "$SRC/vapula_runner" ] || die "$SRC is not the runner's directory: no vapula_runner or systemd/$UNIT in it"
    if [ -n "$secrets" ]; then
        [ -n "$host" ] || die "a new configuration needs --host, the address the data port listens on"
        is_ipv4 "$host" || [[ $host == *:* ]] || die "--host must be an IP address of this machine, not $host"
        [ ${#images[@]} -gt 0 ] || die "a new configuration needs at least one --image"
        [ "$secrets" != config ] || [ -e "$CONFIG" ] || die "--secrets-from-config: there is no $CONFIG yet"
    else
        [ -e "$CONFIG" ] || die "there is no $CONFIG yet: give the secrets with --secrets-file FILE or --secrets-stdin"
        [ -z "$host$default_image$controller" ] && [ ${#images[@]} -eq 0 ] && [ ${#labels[@]} -eq 0 ] && [ ${#sets[@]} -eq 0 ] \
            || die "configuration options change nothing without the secrets: add --secrets-from-config to rewrite $CONFIG with the secrets it has"
    fi
    if ! docker_usable; then
        if [ "$DRY" = 1 ]; then
            warn "docker is not usable by $(id -un) here; an install would stop at this point"
        else
            die "docker is not usable by $(id -un): install Docker and add the account to the docker group"
        fi
    fi
    have systemctl || [ "$DRY" = 1 ] || die "no systemctl: the runner is installed as a systemd user unit"

    # The interpreter, before anything is written.
    python=$(pick_python "$python") || exit 2
    say "interpreter: $python (Python $(python_version "$python"))"

    copy_code

    run mkdir -p "$CONFIG_DIR" "$WORK_ROOT" "$UNIT_DIR"
    run chmod 700 "$CONFIG_DIR" "$STATE_DIR" "$WORK_ROOT"
    if [ -n "$secrets" ]; then
        local -a helper=(write --config "$CONFIG" --source "$SRC" --secrets "$secrets" --host "$host" --port "$port"
                         --work-root "$WORK_ROOT" --controller-url "$controller" --default-image "$default_image")
        local item
        [ "$fence" = 0 ] || helper+=(--network "$NETWORK")
        for item in "${images[@]}"; do helper+=(--image "$item"); done
        for item in ${labels[@]+"${labels[@]}"}; do helper+=(--label "$item"); done
        for item in ${sets[@]+"${sets[@]}"}; do helper+=(--set "$item"); done
        [ "$DRY" = 0 ] || helper+=(--dry-run)
        # Standard input goes to the helper as it is: with --secrets-stdin the secrets pass
        # through this shell unread.
        "$python" -c "$CONFIG_HELPER" "${helper[@]}"
    else
        local network
        network=$(config_value "$python" docker_network)
        if [ "$fence" = 1 ] && [ "$network" != "$NETWORK" ]; then
            die "$CONFIG puts runs on the Docker network '${network:-bridge}', which the fence does not cover: run this again with --secrets-from-config and the configuration options, or with --no-fence"
        fi
        say "the configuration $CONFIG is kept as it is"
        # The runner's own check of the file, with the interpreter the unit will use.
        if [ "$DRY" = 0 ]; then
            (cd "$SRC" && "$python" -c 'import sys; from vapula_runner.server import ConfigError, load_config
try:
    load_config(sys.argv[1])
except ConfigError as error:
    sys.exit(f"install.sh: the runner would refuse the configuration: {error}")' "$CONFIG") || exit 2
        fi
    fi

    if [ "$fence" = 1 ]; then
        if docker_usable; then ensure_network; else say "+ docker network create ... $NETWORK (bridge $BRIDGE), if it is not there"; fi
    else
        warn "no fence: run containers will be on Docker's default bridge and can reach private addresses"
    fi

    if [ "$build" = 1 ]; then  # with no --image, the images of the configuration kept (a self-update)
        local image name; [ ${#images[@]} -gt 0 ] || [ ! -e "$CONFIG" ] || mapfile -t images < <("$python" -c 'import json, sys; print(*json.load(open(sys.argv[1])).get("images", []), sep="\n")' "$CONFIG")
        for image in ${images[@]+"${images[@]}"}; do
            name=${image%:local}
            if [ "$name" != "$image" ] && [ -d "$SRC/images/$name" ]; then run docker build -t "$image" "$SRC/images/$name"
            else say "not built: $image (only NAME:local with a directory images/NAME is built here)"; fi
        done
        # Record what was built, so the controller can tell a host with older images (bundle.py, vap-mqap).
        [ "$DRY" = 1 ] || (cd "$SRC" && "$python" -m vapula_runner.bundle images-hash .) > "$CODE_DIR/images.sha256"
    fi
    if docker_usable; then
        local image
        for image in ${images[@]+"${images[@]}"}; do
            if ! docker image inspect "$image" >/dev/null 2>&1 && { [ "$build" = 0 ] || [ "$DRY" = 0 ]; }; then
                warn "the image $image is not on this host yet: build or pull it before a run asks for it"
            fi
        done
    fi

    render_unit "$python" "$fence" | write_file "$UNIT_DIR/$UNIT" 644
    run systemctl --user daemon-reload
    if [ "$start" = 1 ]; then
        run systemctl --user enable "$UNIT"
        # With the fence not yet in place the unit's first start fails, as it is meant to;
        # systemd keeps trying, and the root step below is what it waits for.
        if ! run systemctl --user restart "$UNIT"; then
            if [ "$fence" = 1 ] && [ ! -e "$MARKER" ]; then
                say "the runner is installed and waits for the fence (the root step below)"
            else
                warn "the runner did not start: journalctl --user -u $UNIT -n 20"
            fi
        fi
    else
        say "the unit is installed and not started (--no-start)"
    fi

    local linger=""
    if have loginctl; then
        linger=$(loginctl show-user "$(id -un)" --property=Linger --value 2>/dev/null) || linger=
    fi
    say ""
    say "Installed for $(id -un). The steps that need root are the owner's to run:"
    if [ "$fence" = 1 ]; then
        say "    sudo $SRC/install.sh root-install --user $(id -un) --port $port --allow-from <RANGE THAT MAY RUN CODE, such as 192.0.2.0/24>"
        say "  (add --allow ADDRESS:PORT for a package cache or registry on the home network)"
        say "The runner does not start until that has put the fence in place; it tries every 5 seconds."
    else
        say "    sudo $SRC/install.sh root-install --no-fence --user $(id -un) --port $port --allow-from <RANGE THAT MAY RUN CODE>"
    fi
    [ "$linger" = yes ] || say "Lingering is not on for $(id -un): until root-install turns it on, the runner stops when the last session of $(id -un) ends."
    say "Then: systemctl --user status $UNIT; journalctl --user -u $UNIT -n 20"
}

# --- uninstall and check-clean (the runner's account) ---------------------------

runner_instance() {
    local resolved
    resolved=$(readlink -f "$WORK_ROOT" 2>/dev/null) || resolved=$WORK_ROOT
    if have python3; then
        python3 -c 'import hashlib, os, sys; print(hashlib.sha256(os.fsencode(sys.argv[1])).hexdigest()[:16])' "$resolved"
    elif have sha256sum; then
        printf '%s' "$resolved" | sha256sum | cut -c1-16
    fi
}

other_runners_present() {
    local inst=$1 home
    if [ -n "$inst" ] && docker_usable; then
        local all_ids my_ids
        all_ids=$(docker ps --all --quiet --filter "label=$LABEL" 2>/dev/null) || all_ids=
        my_ids=$(docker ps --all --quiet --filter "label=$LABEL" --filter "label=vapula.runner.instance=$inst" 2>/dev/null) || my_ids=
        if [ -n "$all_ids" ] && [ -n "$(grep -vxFf <(printf '%s\n' "$my_ids") <(printf '%s\n' "$all_ids") || true)" ]; then
            return 0
        fi
        all_ids=$(docker volume ls --quiet --filter "label=$LABEL" --filter "label=vapula.runner.kind=warm" 2>/dev/null) || all_ids=
        my_ids=$(docker volume ls --quiet --filter "label=$LABEL" --filter "label=vapula.runner.kind=warm" --filter "label=vapula.runner.instance=$inst" 2>/dev/null) || my_ids=
        if [ -n "$all_ids" ] && [ -n "$(grep -vxFf <(printf '%s\n' "$my_ids") <(printf '%s\n' "$all_ids") || true)" ]; then
            return 0
        fi
    fi
    for home in "$(dirname "$HOME")"/*; do
        [ -d "$home" ] || continue
        [ "$home" != "$HOME" ] || continue
        if [ -e "$home/.config/systemd/user/$UNIT" ] || [ -d "$home/.local/share/vapula-runner/work" ]; then
            return 0
        fi
    done
    return 1
}

# Print what is left of the runner, one item per line.
leftovers() {
    local path found inst
    inst=$(runner_instance)
    for path in "$UNIT_DIR/$UNIT" "$CODE_DIR" "$CONFIG_DIR" "$STATE_DIR" "$FENCE_UNIT_PATH" "$FENCE_TIMER_PATH" "$ROOT_LIB" "$ROOT_ETC" "$MARKER_DIR"; do
        if [ -e "$path" ] || [ -L "$path" ]; then say "file: $path"; fi
    done
    if [ -L "$UNIT_DIR/default.target.wants/$UNIT" ]; then say "file: $UNIT_DIR/default.target.wants/$UNIT"; fi
    if docker_usable; then
        if [ -n "$inst" ]; then
            while IFS= read -r found; do [ -z "$found" ] || say "container: $found"; done \
                < <(docker ps --all --filter "label=$LABEL" --filter "label=vapula.runner.instance=$inst" --format '{{.Names}}' 2>/dev/null)
            while IFS= read -r found; do [ -z "$found" ] || say "volume: $found"; done \
                < <(docker volume ls --filter "label=$LABEL" --filter "label=vapula.runner.instance=$inst" --format '{{.Name}}' 2>/dev/null)
        else
            while IFS= read -r found; do [ -z "$found" ] || say "container: $found"; done \
                < <(docker ps --all --filter "label=$LABEL" --format '{{.Names}}' 2>/dev/null)
            while IFS= read -r found; do [ -z "$found" ] || say "volume: $found"; done \
                < <(docker volume ls --filter "label=$LABEL" --format '{{.Name}}' 2>/dev/null)
        fi
        if ! other_runners_present "$inst"; then
            while IFS= read -r found; do [ -z "$found" ] || say "volume: $found"; done \
                < <(docker volume ls --filter "label=$LABEL" --filter "label=vapula.runner.kind=cache" --format '{{.Name}}' 2>/dev/null)
            while IFS= read -r found; do [ -z "$found" ] || say "network: $found"; done \
                < <(docker network ls --filter "name=^${NETWORK}\$" --format '{{.Name}}' 2>/dev/null)
        fi
    else
        say "unknown: docker is not usable here, so containers, volumes and the run network were not looked for"
    fi
    if [ "$(id -u)" -eq 0 ] && have iptables; then
        local chain
        for chain in "$CHAIN_FWD" "$CHAIN_IN"; do
            if iptables -w -S "$chain" >/dev/null 2>&1; then say "firewall chain: $chain"; fi
        done
    fi
}

cmd_check_clean() {
    while [ $# -gt 0 ]; do
        case $1 in
            --dry-run) DRY=1; shift ;;      # it changes nothing either way
            *) die "check-clean: unknown option $1" ;;
        esac
    done
    local left
    left=$(leftovers)
    if [ -n "$left" ]; then
        say "$left"
        say "The runner has left the above on this host."
        say "(Firewall rules are visible to root only: root-uninstall reports on them. Images carry no label: see 'docker image ls'.)"
        return 1
    fi
    say "Nothing of the runner is left: no unit, code, configuration, work root, labelled container or volume, run network, or root-side file."
    say "(Firewall rules are visible to root only: root-uninstall reports on them. Images carry no label: see 'docker image ls'.)"
}

cmd_uninstall() {
    local keep_images=0 remove_caches=0
    while [ $# -gt 0 ]; do
        case $1 in
            --keep-images) keep_images=1; shift ;;
            --remove-caches) remove_caches=1; shift ;;
            --dry-run) DRY=1; shift ;;
            *) die "uninstall: unknown option $1 (see --help)" ;;
        esac
    done
    not_root uninstall
    if ! docker_usable; then
        [ "$DRY" = 1 ] || die "docker is not usable by $(id -un), so the runner's containers and volumes cannot be removed; nothing was changed"
        warn "docker is not usable by $(id -un) here; an uninstall would stop at this point"
    fi
    # The images the configuration allows, read before the file goes. Any python3 can.
    local -a images=()
    local found reader
    reader=$(command -v python3 2>/dev/null) || reader=
    if [ "$keep_images" = 0 ] && [ -n "$reader" ]; then
        while IFS= read -r found; do [ -z "$found" ] || images+=("$found"); done < <(config_value "$reader" images)
    fi

    # The daemon first: a clean stop cancels its runs and removes their containers and directories.
    if have systemctl; then
        run systemctl --user disable --now "$UNIT" || warn "the unit could not be stopped by systemctl; going on"
    fi
    run rm -f "$UNIT_DIR/$UNIT"
    if have systemctl; then
        run systemctl --user daemon-reload || true
    fi

    if docker_usable; then
        local inst others=0
        inst=$(runner_instance)
        if other_runners_present "$inst"; then others=1; fi
        local -a ids=()
        if [ -n "$inst" ]; then
            while IFS= read -r found; do [ -z "$found" ] || ids+=("$found"); done \
                < <(docker ps --all --quiet --filter "label=$LABEL" --filter "label=vapula.runner.instance=$inst" 2>/dev/null)
        else
            while IFS= read -r found; do [ -z "$found" ] || ids+=("$found"); done \
                < <(docker ps --all --quiet --filter "label=$LABEL" 2>/dev/null)
        fi
        [ ${#ids[@]} -eq 0 ] || run docker rm --force --volumes "${ids[@]}"
        ids=()
        if [ -n "$inst" ]; then
            while IFS= read -r found; do [ -z "$found" ] || ids+=("$found"); done \
                < <(docker volume ls --quiet --filter "label=$LABEL" --filter "label=vapula.runner.instance=$inst" 2>/dev/null)
        else
            while IFS= read -r found; do [ -z "$found" ] || ids+=("$found"); done \
                < <(docker volume ls --quiet --filter "label=$LABEL" 2>/dev/null)
        fi
        [ ${#ids[@]} -eq 0 ] || run docker volume rm --force "${ids[@]}"
        if [ "$others" = 0 ] || [ "$remove_caches" = 1 ]; then
            ids=()
            while IFS= read -r found; do [ -z "$found" ] || ids+=("$found"); done \
                < <(docker volume ls --quiet --filter "label=$LABEL" --filter "label=vapula.runner.kind=cache" 2>/dev/null)
            [ ${#ids[@]} -eq 0 ] || run docker volume rm --force "${ids[@]}"
        else
            say "leaving shared cache volumes (another runner is on this host; pass --remove-caches to remove them)"
        fi
        if [ "$others" = 0 ] && docker network inspect "$NETWORK" >/dev/null 2>&1; then
            run docker network rm "$NETWORK"
        fi
    fi

    # The work root. A file left by a run belongs to the run user, so what this account cannot
    # delete is deleted from a container, as the runner itself does.
    if [ -d "$STATE_DIR" ]; then
        if [ "$DRY" = 1 ]; then
            run rm -rf "$STATE_DIR"
        elif ! rm -rf "$STATE_DIR" 2>/dev/null; then
            local helper=""
            for found in ${images[@]+"${images[@]}"}; do
                if docker image inspect "$found" >/dev/null 2>&1; then helper=$found; break; fi
            done
            if [ -n "$helper" ]; then
                docker run --rm --network none --user 0:0 --label "$LABEL" --volume "$STATE_DIR:/gone" \
                    --entrypoint /bin/sh "$helper" -c 'find /gone -mindepth 1 -delete' || true
            fi
            rm -rf "$STATE_DIR" || warn "could not delete all of $STATE_DIR: what is left belongs to another user; remove it with sudo rm -rf $STATE_DIR"
        fi
    fi

    if [ "$keep_images" = 1 ]; then
        say "the images are kept (--keep-images)"
    elif [ ${#images[@]} -eq 0 ]; then
        say "no image removed: the configuration was not there to say which the runner used (see 'docker image ls')"
    else
        for found in "${images[@]}"; do
            if docker image inspect "$found" >/dev/null 2>&1; then
                run docker image rm "$found" || warn "the image $found is still used by something else and was left"
            fi
        done
    fi

    run rm -rf "$CONFIG_DIR"
    case $SRC in
        "$CODE_DIR") say "this script is running from $CODE_DIR, which is removed now" ;;
    esac
    run rm -rf "$CODE_DIR"

    say ""
    if [ -e "$FENCE_UNIT_PATH" ] || [ -e "$ROOT_ETC" ] || [ -e "$ROOT_LIB" ]; then
        say "The root steps are the owner's to run (root's own copy of this script does it):"
        say "    sudo $ROOT_LIB/install.sh root-uninstall"
    fi
    if [ "$DRY" = 0 ]; then
        cmd_check_clean || true
    fi
}

cmd_check_python() {
    local python=""
    while [ $# -gt 0 ]; do
        case $1 in
            --python) need_value "$@"; python=$2; shift 2 ;;
            --dry-run) DRY=1; shift ;;
            *) die "check-python: unknown option $1" ;;
        esac
    done
    python=$(pick_python "$python") || exit 1
    say "$python is Python $(python_version "$python") and can run the runner"
}

# --- the fence (root) ---------------------------------------------------------

need_root() {
    [ "$(id -u)" -eq 0 ] || [ "$DRY" = 1 ] || die "$1 needs root: run it with sudo (or with --dry-run to see what it would do)"
}

# The name servers Docker would hand a container's resolver, one per line.
name_servers() {
    local file=$1
    if [ -z "$file" ]; then
        file=/etc/resolv.conf
        # As Docker does: a resolv.conf that only names this host itself is systemd-resolved's
        # stub, and the real servers are in its own file.
        if [ -r /run/systemd/resolve/resolv.conf ] && ! awk '$1 == "nameserver" && $2 !~ /^127\./ && $2 != "::1" { found = 1 } END { exit !found }' "$file" 2>/dev/null; then
            file=/run/systemd/resolve/resolv.conf
        fi
    fi
    [ -r "$file" ] || return 0
    awk '$1 == "nameserver" { print $2 }' "$file"
}

# Read the fence's settings. Sets the conf_* variables. Every value is checked
# again here: the file is read by a unit that runs as root.
load_fence_conf() {
    local file=$1 key value
    conf_user="" conf_port="" conf_fence=1
    conf_allow=() conf_dns=() conf_ufw=()
    [ -r "$file" ] || die "cannot read $file: run root-install first"
    while IFS='=' read -r key value; do
        case $key in
            ''|'#'*) ;;
            user) [[ $value =~ ^[a-z_][a-z0-9_-]*$ ]] || die "$file: bad user"; conf_user=$value ;;
            port) is_port "$value" || die "$file: bad port"; conf_port=$value ;;
            fence) [ "$value" = 0 ] || [ "$value" = 1 ] || die "$file: bad fence"; conf_fence=$value ;;
            allow) is_allow "$value" || die "$file: bad allow $value"; conf_allow+=("$value") ;;
            dns) is_ipv4 "$value" || die "$file: bad dns $value"; conf_dns+=("$value") ;;
            ufw_from) is_range "$value" || die "$file: bad ufw_from $value"; conf_ufw+=("$value") ;;
            *) die "$file: unknown key $key" ;;
        esac
    done <"$file"
}

# The two chains, as iptables-restore reads them. With --noflush it replaces exactly the
# chains named here, in one step, and touches no other rule.
fence_rules() {
    local item range chain
    say "*filter"
    say ":$CHAIN_FWD - [0:0]"
    say ":$CHAIN_IN - [0:0]"
    for chain in "$CHAIN_FWD" "$CHAIN_IN"; do
        for item in ${conf_allow[@]+"${conf_allow[@]}"}; do
            say "-A $chain -d ${item%:*} -p tcp -m tcp --dport ${item##*:} -j RETURN"
        done
        for item in ${conf_dns[@]+"${conf_dns[@]}"}; do
            say "-A $chain -d $item -p udp -m udp --dport 53 -j RETURN"
            say "-A $chain -d $item -p tcp -m tcp --dport 53 -j RETURN"
        done
    done
    # Forwarded: to another machine. Private ranges are refused; the rest is the internet.
    for range in $BLOCKED; do
        say "-A $CHAIN_FWD -d $range -j REJECT --reject-with icmp-port-unreachable"
    done
    # To this host itself, whatever address of it: refused.
    say "-A $CHAIN_IN -j REJECT --reject-with icmp-port-unreachable"
    say "COMMIT"
}

# Equivalent fence as an atomic nftables ruleset, used when Docker runs with the nftables
# backend (or iptables/DOCKER-USER is absent). IPv6 stays disabled on the run network and
# is rejected here as well.
nft_fence_rules() {
    local item range
    say "table inet $NFT_TABLE"
    say "delete table inet $NFT_TABLE"
    say "table inet $NFT_TABLE {"
    say "    chain forward {"
    say "        type filter hook forward priority -1; policy accept;"
    for item in ${conf_allow[@]+"${conf_allow[@]}"}; do
        say "        iifname \"$BRIDGE\" ip daddr ${item%:*} tcp dport ${item##*:} accept"
    done
    for item in ${conf_dns[@]+"${conf_dns[@]}"}; do
        say "        iifname \"$BRIDGE\" ip daddr $item udp dport 53 accept"
        say "        iifname \"$BRIDGE\" ip daddr $item tcp dport 53 accept"
    done
    for range in $BLOCKED; do
        say "        iifname \"$BRIDGE\" ip daddr $range reject with icmpx type port-unreachable"
    done
    say "        iifname \"$BRIDGE\" meta nfproto ipv6 reject with icmpx type port-unreachable"
    say "    }"
    say "    chain input {"
    say "        type filter hook input priority -1; policy accept;"
    for item in ${conf_allow[@]+"${conf_allow[@]}"}; do
        say "        iifname \"$BRIDGE\" ip daddr ${item%:*} tcp dport ${item##*:} accept"
    done
    for item in ${conf_dns[@]+"${conf_dns[@]}"}; do
        say "        iifname \"$BRIDGE\" ip daddr $item udp dport 53 accept"
        say "        iifname \"$BRIDGE\" ip daddr $item tcp dport 53 accept"
    done
    say "        iifname \"$BRIDGE\" reject with icmpx type port-unreachable"
    say "    }"
    say "}"
}

# Put a jump to CHAIN at the top of PARENT for packets that come from the run network.
ensure_jump() {
    local parent=$1 chain=$2
    if [ "$DRY" = 1 ]; then
        say "+ iptables -w -C $parent -i $BRIDGE -j $chain || iptables -w -I $parent 1 -i $BRIDGE -j $chain"
    elif ! iptables -w -C "$parent" -i "$BRIDGE" -j "$chain" 2>/dev/null; then
        iptables -w -I "$parent" 1 -i "$BRIDGE" -j "$chain"
    fi
}

cmd_fence_apply() {
    local conf=$FENCE_CONF backend=iptables
    while [ $# -gt 0 ]; do
        case $1 in
            --conf) need_value "$@"; conf=$2; shift 2 ;;
            --dry-run) DRY=1; shift ;;
            *) die "fence-apply: unknown option $1" ;;
        esac
    done
    need_root fence-apply
    load_fence_conf "$conf"
    [ "$conf_fence" = 1 ] || { say "no fence configured in $conf"; return 0; }
    if [ "$DRY" = 1 ]; then
        if ! { have iptables && have iptables-restore; } && have nft; then
            backend=nftables
        fi
        if [ "$backend" = nftables ]; then
            say "+ nft -f -, with:"
            nft_fence_rules | sed 's/^/    /'
        else
            say "+ iptables-restore -w --noflush, with:"
            fence_rules | sed 's/^/    /'
            ensure_jump DOCKER-USER "$CHAIN_FWD"
            ensure_jump INPUT "$CHAIN_IN"
        fi
    else
        if have iptables && have iptables-restore && iptables -w -S DOCKER-USER >/dev/null 2>&1; then
            backend=iptables
            fence_rules | iptables-restore -w --noflush || { rm -f "$MARKER"; die "failed to apply fence rules"; }
            ensure_jump DOCKER-USER "$CHAIN_FWD"
            ensure_jump INPUT "$CHAIN_IN"
        elif have nft; then
            backend=nftables
            nft_fence_rules | nft -f - || { rm -f "$MARKER"; die "failed to apply nftables fence rules"; }
        else
            rm -f "$MARKER"
            die "neither iptables (with DOCKER-USER) nor nft is available on this host: the fence is not in place and the runner will not start."
        fi
    fi
    # What the runner's unit waits for. /run is emptied at boot, as the rules are.
    run mkdir -p "$MARKER_DIR"
    run touch "$MARKER"
    say "the fence is in place for the run network ($BRIDGE, $backend)"
}

cmd_fence_remove() {
    while [ $# -gt 0 ]; do
        case $1 in
            --dry-run) DRY=1; shift ;;
            *) die "fence-remove: unknown option $1" ;;
        esac
    done
    need_root fence-remove
    run rm -f "$MARKER"
    if [ "$DRY" = 1 ]; then
        say "+ iptables -w -D DOCKER-USER -i $BRIDGE -j $CHAIN_FWD   (until none is left)"
        say "+ iptables -w -D INPUT -i $BRIDGE -j $CHAIN_IN   (until none is left)"
        say "+ iptables -w -F $CHAIN_FWD; iptables -w -X $CHAIN_FWD; iptables -w -F $CHAIN_IN; iptables -w -X $CHAIN_IN"
        say "+ nft delete table inet $NFT_TABLE   (if present)"
    else
        if have iptables; then
            while iptables -w -D DOCKER-USER -i "$BRIDGE" -j "$CHAIN_FWD" 2>/dev/null; do :; done
            while iptables -w -D INPUT -i "$BRIDGE" -j "$CHAIN_IN" 2>/dev/null; do :; done
            local chain
            for chain in "$CHAIN_FWD" "$CHAIN_IN"; do
                if iptables -w -S "$chain" >/dev/null 2>&1; then
                    iptables -w -F "$chain"
                    iptables -w -X "$chain"
                fi
            done
        fi
        if have nft && nft list table inet "$NFT_TABLE" >/dev/null 2>&1; then
            nft delete table inet "$NFT_TABLE"
        fi
    fi
    run rmdir "$MARKER_DIR" 2>/dev/null || true
}

ufw_state() {      # active, inactive, absent or unknown (ufw answers root only)
    local first
    have ufw || { say absent; return; }
    first=$(ufw status 2>/dev/null | head -n 1) || first=
    case $first in
        "Status: active") say active ;;
        "Status: inactive") say inactive ;;
        *) say unknown ;;
    esac
}

fence_unit() {
    cat <<EOF
# Written by $ROOT_LIB/install.sh root-install. Puts the fence for the Vapula
# compute runner's run containers in place at boot and whenever Docker starts.
[Unit]
Description=Vapula compute runner: keep run containers off private networks
After=docker.service
PartOf=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=$ROOT_LIB/install.sh fence-apply

[Install]
WantedBy=multi-user.target docker.service
EOF
}

fence_timer() {
    cat <<EOF
# Written by $ROOT_LIB/install.sh root-install. Re-applies the Vapula compute
# runner fence periodically in case the host firewall is flushed after boot.
[Unit]
Description=Vapula compute runner: re-check firewall fence

[Timer]
OnBootSec=1min
OnUnitActiveSec=1min
AccuracySec=15s
Unit=$FENCE_UNIT

[Install]
WantedBy=timers.target
EOF
}

cmd_root_install() {
    local user=${SUDO_USER:-} port=8787 dns=auto resolv="" fence=1 data_port=1
    local -a allow=() from=()
    while [ $# -gt 0 ]; do
        case $1 in
            --user) need_value "$@"; user=$2; shift 2 ;;
            --port) need_value "$@"; port=$2; shift 2 ;;
            --allow-from) need_value "$@"; from+=("$2"); shift 2 ;;
            --no-data-port-rule) data_port=0; shift ;;
            --allow) need_value "$@"; allow+=("$2"); shift 2 ;;
            --allow-dns) need_value "$@"; dns=$2; shift 2 ;;
            --resolv-conf) need_value "$@"; resolv=$2; shift 2 ;;
            --no-fence) fence=0; shift ;;
            --dry-run) DRY=1; shift ;;
            *) die "root-install: unknown option $1 (see --help)" ;;
        esac
    done
    need_root root-install
    [ -n "$user" ] || die "root-install needs --user NAME, the account that runs the runner"
    [[ $user =~ ^[a-z_][a-z0-9_-]*$ ]] && [ "$user" != root ] || die "--user must name the runner's account, not $user"
    id -u "$user" >/dev/null 2>&1 || die "there is no user $user on this host"
    is_port "$port" || die "--port must be a port number, not $port"
    local item
    for item in ${from[@]+"${from[@]}"}; do is_range "$item" || die "--allow-from takes an IPv4 address or range such as 192.0.2.0/24, not $item"; done
    for item in ${allow[@]+"${allow[@]}"}; do is_allow "$item" || die "--allow takes ADDRESS:PORT, such as 192.0.2.10:3142, not $item"; done

    # Name servers the run containers must still reach, or names stop resolving in a run.
    local -a servers=()
    case $dns in
        none) ;;
        auto)
            while IFS= read -r item; do
                if is_ipv4 "$item" && is_private "$item"; then servers+=("$item"); fi
            done < <(name_servers "$resolv")
            ;;
        *)
            local -a given=()
            IFS=, read -r -a given <<<"$dns"
            for item in ${given[@]+"${given[@]}"}; do
                is_ipv4 "$item" || die "--allow-dns takes auto, none or IPv4 addresses joined by commas, not $dns"
                servers+=("$item")
            done
            ;;
    esac

    # The data port, decided before anything is changed.
    local ufw
    ufw=$(ufw_state)
    if [ "$data_port" = 1 ] && [ "$ufw" = active ] && [ ${#from[@]} -eq 0 ]; then
        die "ufw is active on this host and drops the data port: give --allow-from RANGE (the machines that may run code on the pool, such as 192.0.2.0/24), or --no-data-port-rule"
    fi
    if [ "$fence" = 1 ] && [ "$DRY" = 0 ]; then
        have iptables && have iptables-restore || die "no iptables on this host: the fence cannot be put in place (or give --no-fence)"
    fi

    run mkdir -p "$ROOT_ETC" "$ROOT_LIB"
    {
        say "# Written by install.sh root-install; read by fence-apply and root-uninstall."
        say "user=$user"
        say "port=$port"
        say "fence=$fence"
        for item in ${allow[@]+"${allow[@]}"}; do say "allow=$item"; done
        for item in ${servers[@]+"${servers[@]}"}; do say "dns=$item"; done
        if [ "$data_port" = 1 ] && [ "$ufw" != inactive ] && [ "$ufw" != absent ]; then
            for item in ${from[@]+"${from[@]}"}; do say "ufw_from=$item"; done
        fi
    } | write_file "$FENCE_CONF" 644
    # Root's own copy: the fence unit must not run a file the runner's account can write.
    if [ "$SRC/install.sh" != "$ROOT_LIB/install.sh" ]; then
        run install -m 755 -o root -g root "$SRC/install.sh" "$ROOT_LIB/install.sh"
    fi

    if [ "$fence" = 1 ]; then
        if [ ${#servers[@]} -gt 0 ]; then
            say "run containers may ask these name servers (port 53 only): ${servers[*]}"
        else
            say "no private name server is allowed for run containers"
        fi
        fence_unit | write_file "$FENCE_UNIT_PATH" 644
        fence_timer | write_file "$FENCE_TIMER_PATH" 644
        run systemctl daemon-reload
        run systemctl enable "$FENCE_UNIT" "$FENCE_TIMER"
        run systemctl restart "$FENCE_UNIT" "$FENCE_TIMER"
        if [ "$DRY" = 1 ]; then
            say "That unit runs '$ROOT_LIB/install.sh fence-apply', which would do:"
            conf_allow=(${allow[@]+"${allow[@]}"}) conf_dns=(${servers[@]+"${servers[@]}"})
            say "+ iptables-restore -w --noflush, with:"
            fence_rules | sed 's/^/    /'
            ensure_jump DOCKER-USER "$CHAIN_FWD"
            ensure_jump INPUT "$CHAIN_IN"
            say "+ mkdir -p $MARKER_DIR; touch $MARKER"
        fi
    fi

    if [ "$data_port" = 0 ]; then
        say "the data port is left to you (--no-data-port-rule)"
    else
        case $ufw in
            active|unknown)
                [ "$ufw" = active ] || say "ufw answers root only; if it is active, an install would run:"
                for item in ${from[@]+"${from[@]}"}; do
                    run ufw allow from "$item" to any port "$port" proto tcp comment "vapula-runner data port"
                done
                ;;
            *)
                say "ufw is $ufw here, so no rule was added for the data port $port/tcp."
                say "If another firewall filters this host's input, let the machines that may run code reach it, for example:"
                say "    firewalld: firewall-cmd --permanent --add-rich-rule='rule family=ipv4 source address=<RANGE> port port=$port protocol=tcp accept' && firewall-cmd --reload"
                say "    nftables:  nft add rule inet filter input ip saddr <RANGE> tcp dport $port accept"
                say "    iptables:  iptables -I INPUT -p tcp -s <RANGE> --dport $port -j ACCEPT"
                ;;
        esac
    fi

    run loginctl enable-linger "$user"
    say ""
    say "Check: sudo $ROOT_LIB/install.sh root-check"
}

cmd_root_uninstall() {
    local force=0
    while [ $# -gt 0 ]; do
        case $1 in
            --force) force=1; shift ;;
            --dry-run) DRY=1; shift ;;
            *) die "root-uninstall: unknown option $1 (see --help)" ;;
        esac
    done
    need_root root-uninstall
    conf_user="" conf_port="" conf_fence=1
    conf_allow=() conf_dns=() conf_ufw=()
    if [ -r "$FENCE_CONF" ]; then
        load_fence_conf "$FENCE_CONF"
    else
        warn "there is no $FENCE_CONF: removing what can be found without it"
    fi
    # The fence must outlive the runner: without it a running runner's containers reach the home network.
    if [ -n "$conf_user" ] && [ "$force" = 0 ]; then
        local home
        home=$(getent passwd "$conf_user" | cut -d: -f6) || home=
        if [ -n "$home" ] && [ -e "$home/.config/systemd/user/$UNIT" ]; then
            die "the runner is still installed for $conf_user: run '$PROGRAM uninstall' as $conf_user first, or give --force"
        fi
    fi
    if [ -e "$FENCE_TIMER_PATH" ] || [ "$DRY" = 1 ]; then
        run systemctl disable --now "$FENCE_TIMER" || true
    fi
    if [ -e "$FENCE_UNIT_PATH" ] || [ "$DRY" = 1 ]; then
        run systemctl disable --now "$FENCE_UNIT" || true
    fi
    cmd_fence_remove
    local item
    if [ ${#conf_ufw[@]} -gt 0 ] && have ufw; then
        for item in "${conf_ufw[@]}"; do
            run ufw delete allow from "$item" to any port "$conf_port" proto tcp || warn "ufw did not remove the rule for $item; see 'ufw status numbered'"
        done
    fi
    run rm -f "$FENCE_UNIT_PATH" "$FENCE_TIMER_PATH"
    run systemctl daemon-reload || true
    run rm -rf "$ROOT_ETC" "$ROOT_LIB"
    if [ "$DRY" = 0 ] && have iptables; then
        for item in "$CHAIN_FWD" "$CHAIN_IN"; do
            if iptables -w -S "$item" >/dev/null 2>&1; then warn "the firewall chain $item is still there"; fi
        done
        if iptables -w -S 2>/dev/null | grep -q -e "$CHAIN_FWD" -e "$CHAIN_IN"; then
            warn "a firewall rule still names the runner's chains: iptables -S | grep VAPULA-RUN"
        else
            say "No firewall rule or chain of the runner is left."
        fi
    fi
    say "Removed. Lingering for the runner's account is left as it is (loginctl disable-linger NAME turns it off)."
}

cmd_root_check() {
    while [ $# -gt 0 ]; do
        case $1 in
            --dry-run) DRY=1; shift ;;
            *) die "root-check: unknown option $1" ;;
        esac
    done
    [ "$(id -u)" -eq 0 ] || die "root-check needs root: run it with sudo"
    local bad=0
    load_fence_conf "$FENCE_CONF"
    if [ "$conf_fence" = 1 ]; then
        if have iptables && iptables -w -C DOCKER-USER -i "$BRIDGE" -j "$CHAIN_FWD" 2>/dev/null && iptables -w -C INPUT -i "$BRIDGE" -j "$CHAIN_IN" 2>/dev/null; then
            say "fence: in place for $BRIDGE (iptables)"
            iptables -w -S "$CHAIN_FWD"
            iptables -w -S "$CHAIN_IN"
        elif have nft && nft list table inet "$NFT_TABLE" >/dev/null 2>&1; then
            say "fence: in place for $BRIDGE (nftables)"
            nft list table inet "$NFT_TABLE"
        else
            say "fence: NOT in place (sudo systemctl restart $FENCE_UNIT; journalctl -u $FENCE_UNIT)"
            bad=1
        fi
        if [ -e "$MARKER" ]; then say "marker: $MARKER is there"; else say "marker: $MARKER is missing, so the runner does not start"; bad=1; fi
    else
        say "fence: not configured (--no-fence)"
    fi
    case $(ufw_state) in
        active) say "ufw is active; its rules for port $conf_port:"; ufw status | grep -E "(^|[^0-9])$conf_port(/tcp)?([^0-9]|\$)" || { say "  none: the data port is dropped"; bad=1; } ;;
        *) say "ufw is not active" ;;
    esac
    say "lingering for $conf_user: $(loginctl show-user "$conf_user" --property=Linger --value 2>/dev/null || say unknown)"
    return "$bad"
}

# --- main ---------------------------------------------------------------------

[ $# -gt 0 ] || { usage >&2; exit 2; }
command=$1
shift
case $command in
    install) cmd_install "$@" ;;
    uninstall) cmd_uninstall "$@" ;;
    check-python) cmd_check_python "$@" ;;
    check-clean) cmd_check_clean "$@" ;;
    root-install) cmd_root_install "$@" ;;
    root-uninstall) cmd_root_uninstall "$@" ;;
    root-check) cmd_root_check "$@" ;;
    fence-apply) cmd_fence_apply "$@" ;;
    fence-remove) cmd_fence_remove "$@" ;;
    -h|--help|help) usage ;;
    *) warn "unknown command $command"; usage >&2; exit 2 ;;
esac
