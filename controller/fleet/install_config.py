"""The install configuration: the host, network and service values one installation chooses.

deploy.sh reads the first of these that applies (default_path()):

    $FLEET_INSTALL_CONFIG              when set (every key must then be set)
    controller/install.env             in this checkout, when it exists
    ~/.config/agent-fleet/deploy.env   the operator's own file, outside any checkout

so an operator who deploys from fresh worktrees keeps one file in their home
directory. See install.env.example. deploy.sh validates it here, renders
the values the services read, and ships them to the host as
~/.config/agent-fleet/install.env. Every unit loads that file with
EnvironmentFile=, which overrides the unit's own Environment= defaults.

Nothing here describes any one installation. A key every install must choose
(the host, Gitea, owners, the model endpoint...) has no default and is refused
when missing; only genuinely neutral values (the Docker bridge address, local
exposure, optional services turned off) have one.

FLEET_HOST, FLEET_EYESOL8_REPO and FLEET_SKILLS_REPO set in the deploying
shell override the file; no other variable does. The file is KEY=VALUE lines, # comments and blank lines. Values are never
quoted and never hold whitespace, quotes, $ or backslashes, so systemd and the
shell read every line the same way.

It holds no secrets: tokens and passwords stay in their own 0600 files.

    python3 -m fleet.install_config render [FILE]   validated host env on stdout
    python3 -m fleet.install_config shell [FILE]    the same, shell-quoted, for deploy.sh
    python3 -m fleet.install_config path            the file deploy.sh would read
    python3 -m fleet.install_config check-host      on the host: the rendered values match it
"""

from __future__ import annotations

import ipaddress
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

# Ports are fixed: the firewall scripts and the worker image's probes name them.
# The shared beads server's 3307 is in beads-firewall.sh and beads-dolt.service.
BROKER_PORT = 8790
SEARCH_PORT = 8791
CATALOG_PORT = 8792
VAPULA_PORT = 8800
TEAM_MCP_PORT = 8801
HEADROOM_PORT = 8787

# Each key the operator may set: (default, what it is). None means every
# install must choose it; an empty default means the feature is off unless set.
KEYS = {
    "FLEET_HOST": (None, "ssh destination deploy.sh installs to (user@host)"),
    "GITEA_URL": (None, "Gitea base URL"),
    "FLEET_CATALOG_OWNERS": (None, "comma-separated Gitea owners the worker catalog lists"),
    "FLEET_OPS_REPO": (None, "owner/name the watchdog files fleet incidents in"),
    "FLEET_SKILLS_REPO": ("", "git URL of the shared worker skills; empty for none"),
    # The public upstream of a component, like any other dependency's source.
    "FLEET_EYESOL8_REPO": ("https://github.com/Yalton/Eyesol8.git", "git URL of Eyesol8 for the worker image"),
    "BEADS_BACKUP_GIT_URL": ("", "git URL the shared beads server backs up to; empty for no backup timer"),
    "FLEET_DOCKER_HOST_IP": ("172.17.0.1", "docker0's address: the broker, catalog, search and Vapula's "
                                           "worker listener bind it"),
    "FLEET_BROKER_UPSTREAM": ("", "model proxy the broker forwards to; empty for http://<docker host ip>:8787"),
    "FLEET_OPENCODE_BASE_URL": (None, "OpenAI-compatible endpoint for local agents"),
    "FLEET_OPENCODE_MODEL": (None, "model ID local agents use at that endpoint"),
    "FLEET_SEARXNG_URL": ("", "SearXNG for worker web search; empty for none"),
    "BEADS_SERVER_HOST": ("", "this host's LAN address the shared beads Dolt server binds; empty for no "
                              "shared beads server (the scanner uses only its local queue)"),
    "FLEET_MCP_TUNNEL_HOST": ("", "ssh host of an optional remote MCP tunnel; empty for none"),
    "FLEET_MCP_TUNNEL_FORWARD": ("", "optional ssh -L spec (bind:port:target:port) for the remote MCP tunnel"),
    "FLEET_MCP_TUNNEL_KEY": ("", "optional ssh identity file path for the remote MCP tunnel"),
    "VAPULA_EXPOSURE": ("local", "browser exposure: local or proxy (legacy-lan only for existing installs)"),
    "VAPULA_PUBLIC_ORIGIN": ("", "HTTPS origin, such as https://vapula.example.net, for proxy exposure"),
    "FLEET_ANTIGRAVITY_QUOTA_MODELS": ("", "comma-separated model names whose Antigravity quota gates its work, "
                                           "such as flash; empty for every quota bucket"),
    "FLEET_DOCKER_PRUNE_BUILD_CACHE": ("", "yes to prune the host's whole Docker build cache after each worker "
                                           "image build (only where Docker serves the fleet alone); empty to "
                                           "leave it"),
}

# A syntactically valid FLEET_HOST for validating host-side values, where the
# deploy destination is not known (vapula.operator_install).
PLACEHOLDER_HOST = "fleet@localhost"

# The keys the deploying shell may override (FLEET_HOST=... bash deploy.sh).
ENV_OVERRIDES = ("FLEET_HOST", "FLEET_EYESOL8_REPO", "FLEET_SKILLS_REPO")

# Keys only deploy.sh uses; never shipped to the host, and so never in the
# host's UI-managed values: a UI-managed deploy takes them from the deploying
# machine's file.
DEPLOY_ONLY = {"FLEET_HOST", "FLEET_DOCKER_PRUNE_BUILD_CACHE"}

# Values reach remote shell command lines unquoted, so shell syntax is refused too.
UNSAFE = re.compile(r"[\s'\"$`\\;&|()<>]")
SSH_DEST = re.compile(r"[A-Za-z0-9._-]+@[A-Za-z0-9.-]+")
OWNER = re.compile(r"[A-Za-z0-9_.-]+")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
MODEL = re.compile(r"[A-Za-z0-9_.:/-]+")
HOSTNAME = re.compile(r"[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)*")
SCP_GIT = re.compile(r"[A-Za-z0-9._-]+@[A-Za-z0-9.-]+:[A-Za-z0-9_./-]+")


class InstallConfigError(ValueError):
    pass


def checkout_path() -> Path:
    return Path(__file__).resolve().parents[1] / "install.env"


def operator_path(home=None) -> Path:
    """The operator's own file: found from any checkout, so a fresh worktree needs no copy."""
    return Path(home or Path.home()) / ".config/agent-fleet/deploy.env"


def default_path(environ=None, home=None) -> Path:
    """$FLEET_INSTALL_CONFIG, else controller/install.env when it exists, else the operator's file."""
    environ = os.environ if environ is None else environ
    if environ.get("FLEET_INSTALL_CONFIG"):
        return Path(environ["FLEET_INSTALL_CONFIG"])
    return checkout_path() if checkout_path().exists() else operator_path(home)


def parse(text: str) -> dict:
    """KEY=VALUE lines into a dict; every problem is collected, then raised together."""
    values, errors = {}, []
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep:
            errors.append(f"line {number}: expected KEY=VALUE")
        elif key not in KEYS:
            errors.append(f"line {number}: unknown key {key}; known keys: {', '.join(KEYS)}")
        elif key in values:
            errors.append(f"line {number}: {key} is set twice")
        elif UNSAFE.search(value):
            errors.append(f"line {number}: {key} must not be quoted or contain spaces, $, backslashes "
                          "or shell syntax (;&|()<>)")
        else:
            values[key] = value
    if errors:
        raise InstallConfigError("\n".join(errors))
    return values


def _http_url(value):
    parts = urlsplit(value)
    try:
        parts.port  # noqa: B018 - raises on a bad port
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname) and "@" not in parts.netloc


def _git_url(value):
    if SCP_GIT.fullmatch(value) or value.startswith("/"):  # a local path is a git URL too
        return True
    parts = urlsplit(value)
    # A password in the URL would be shipped, logged and kept in .git/config: use an SSH key.
    return (parts.scheme in ("ssh", "https", "http", "file") and bool(parts.path.strip("/"))
            and parts.password is None and not (parts.scheme.startswith("http") and parts.username))


def _ipv4(value):
    try:
        return ipaddress.IPv4Address(value)
    except ValueError:
        return None


def _check(key, value):
    """None if *value* suits *key*, else what is wrong with it."""
    if key == "FLEET_HOST":
        return None if SSH_DEST.fullmatch(value) else "must be user@host"
    if key in ("GITEA_URL", "FLEET_OPENCODE_BASE_URL", "FLEET_SEARXNG_URL", "FLEET_BROKER_UPSTREAM"):
        return None if _http_url(value) else "must be an http(s) URL"
    if key == "FLEET_CATALOG_OWNERS":
        owners = value.split(",")
        return None if all(OWNER.fullmatch(o) for o in owners) else "must be Gitea owner names separated by commas"
    if key == "FLEET_OPS_REPO":
        return None if REPO.fullmatch(value) else "must be owner/name"
    if key in ("FLEET_SKILLS_REPO", "FLEET_EYESOL8_REPO", "BEADS_BACKUP_GIT_URL"):
        return None if _git_url(value) else ("must be a git URL (git@host:owner/name.git, https://... or an "
                                             "absolute path) with no credentials in it")
    if key == "FLEET_DOCKER_HOST_IP":
        address = _ipv4(value)
        return None if address and address.is_private and not address.is_loopback else \
            "must be docker0's private IPv4 address (172.17.0.1 by default)"
    if key == "FLEET_OPENCODE_MODEL":
        return None if MODEL.fullmatch(value) else "must be a model ID"
    if key in ("BEADS_SERVER_HOST", "FLEET_MCP_TUNNEL_HOST"):
        return None if _ipv4(value) or HOSTNAME.fullmatch(value) else "must be an IPv4 address or hostname"
    if key == "FLEET_MCP_TUNNEL_FORWARD":
        parts = value.split(":")
        if len(parts) != 4:
            return "must be bind_addr:bind_port:target_host:target_port"
        bind_host, bind_port, target_host, target_port = parts
        ok_hosts = (_ipv4(bind_host) or HOSTNAME.fullmatch(bind_host)) and (_ipv4(target_host) or HOSTNAME.fullmatch(target_host))
        ok_ports = all(p.isdigit() and 1 <= int(p) <= 65535 for p in (bind_port, target_port))
        return None if (ok_hosts and ok_ports) else "must be bind_addr:bind_port:target_host:target_port"
    if key == "FLEET_MCP_TUNNEL_KEY":
        return None if value.startswith(("/", "~/")) else "must be an absolute or ~/ path"
    if key == "FLEET_ANTIGRAVITY_QUOTA_MODELS":
        return None if re.fullmatch(r"[a-z0-9.-]+(,[a-z0-9.-]+)*", value) else \
            "must be comma-separated lowercase model names, such as flash"
    if key == "FLEET_DOCKER_PRUNE_BUILD_CACHE":
        return None if value == "yes" else "must be yes, or empty to leave the build cache"
    if key == "VAPULA_EXPOSURE":
        return None if value in ("local", "proxy", "legacy-lan") else "must be local or proxy"
    if key == "VAPULA_PUBLIC_ORIGIN":
        parts = urlsplit(value)
        try:
            parts.port  # raises for an invalid port
        except ValueError:
            return "must be an HTTPS origin with a valid port"
        return None if (parts.scheme == "https" and parts.hostname and not parts.username and not parts.password
                        and parts.path in ("", "/") and not parts.query and not parts.fragment) else \
            "must be an HTTPS origin with no path"
    return None


# Keys that may be empty to turn their feature off.
OPTIONAL = {key for key, (default, _) in KEYS.items() if default == ""}
# Keys every install must choose.
REQUIRED = tuple(key for key, (default, _) in KEYS.items() if default is None)


def resolve(values: dict, *, complete=False, first_install=False, source=None) -> dict:
    """The operator's values over the neutral defaults, validated together.

    A key with no default must be set. *complete* (a first install, or an
    explicitly named file) needs every key set, defaulted or not. *source*
    names the file in the messages."""
    merged = {key: values.get(key, "" if default is None else default) for key, (default, _) in KEYS.items()}
    where = f" in {source}" if source else ""
    errors = []
    for key in KEYS:
        if key in values:
            continue
        if key in REQUIRED:
            errors.append(f"{key} is not set{where} ({KEYS[key][1]}); every install must set it")
        elif complete:
            errors.append(f"{key} is not set{where} ({KEYS[key][1]}); set it, or leave it empty to turn it off"
                          if key in OPTIONAL else f"{key} is not set{where} ({KEYS[key][1]})")
    for key, value in merged.items():
        if not value:
            if key not in OPTIONAL and key in values:
                errors.append(f"{key} is empty{where}; every install must set it ({KEYS[key][1]})")
            continue
        problem = _check(key, value)
        if problem:
            errors.append(f"{key}={value}: {problem}")
    ip = merged["FLEET_DOCKER_HOST_IP"]
    # Inconsistent topology: an address the operator gave for another machine
    # that is in fact this host's Docker bridge would loop back into a container.
    for key in ("FLEET_OPENCODE_BASE_URL", "FLEET_SEARXNG_URL"):
        if merged[key] and urlsplit(merged[key]).hostname == ip and urlsplit(merged[key]).port in (
                BROKER_PORT, SEARCH_PORT, CATALOG_PORT, VAPULA_PORT, TEAM_MCP_PORT):
            errors.append(f"{key}={merged[key]} points at a port the fleet itself binds on {ip}")
    if merged["BEADS_SERVER_HOST"] and merged["BEADS_SERVER_HOST"] == ip:
        errors.append(f"BEADS_SERVER_HOST={ip} is docker0's address; workers could reach the beads server. "
                      "Use the host's LAN address")
    if merged["BEADS_BACKUP_GIT_URL"] and not merged["BEADS_SERVER_HOST"]:
        errors.append("BEADS_BACKUP_GIT_URL is set but BEADS_SERVER_HOST is empty: there is no shared beads "
                      "server to back up. Set BEADS_SERVER_HOST, or leave BEADS_BACKUP_GIT_URL empty")
    exposure, origin = merged["VAPULA_EXPOSURE"], merged["VAPULA_PUBLIC_ORIGIN"]
    if exposure == "proxy" and not origin:
        errors.append("VAPULA_PUBLIC_ORIGIN is required for proxy exposure")
    if exposure != "proxy" and origin:
        errors.append("VAPULA_PUBLIC_ORIGIN is only used with proxy exposure")
    if first_install and exposure == "legacy-lan":
        errors.append("VAPULA_EXPOSURE=legacy-lan is for existing installs only; use local or proxy")
    if errors:
        raise InstallConfigError("\n".join(errors))
    return merged


def host_env(merged: dict) -> dict:
    """What the host's services read: the shipped keys plus the addresses derived from them."""
    ip = merged["FLEET_DOCKER_HOST_IP"]
    env = {key: value for key, value in merged.items() if key not in DEPLOY_ONLY}
    env["FLEET_BROKER_UPSTREAM"] = merged["FLEET_BROKER_UPSTREAM"] or f"http://{ip}:{HEADROOM_PORT}"
    env["FLEET_MCP_TUNNEL_FORWARD"] = merged["FLEET_MCP_TUNNEL_FORWARD"] or "172.20.0.1:8793:127.0.0.1:18081"
    env["FLEET_MCP_TUNNEL_KEY"] = merged["FLEET_MCP_TUNNEL_KEY"] or "~/.ssh/fleet-mcp-tunnel"
    env.update({
        "FLEET_BROKER_LISTEN": f"{ip}:{BROKER_PORT}",
        "FLEET_BROKER_URL": f"http://{ip}:{BROKER_PORT}",
        "FLEET_CATALOG_LISTEN": f"{ip}:{CATALOG_PORT}",
        "FLEET_TEAM_MCP_HOST": ip,
        "FLEET_TEAM_MCP_PORT": str(TEAM_MCP_PORT),
        "FLEET_TEAM_MCP_URL": f"http://{ip}:{TEAM_MCP_PORT}/team-mcp",
        "VAPULA_PORT": str(VAPULA_PORT),
        "VAPULA_HOST": "0.0.0.0" if merged["VAPULA_EXPOSURE"] == "legacy-lan" else "127.0.0.1",
    })
    return env


def load(path: Path | None = None, *, required=False, first_install=False, environ=None) -> dict:
    """The resolved configuration from *path* (default_path() when None).

    A missing file is refused when *required*; otherwise it is empty, which
    is refused too unless the environment supplies every key without a
    default. Only ENV_OVERRIDES may come from *environ* (the deploying
    shell), the keys deploy.sh honoured before this file existed: a variable
    a workstation exports for other work must never reach the host."""
    environ = os.environ if environ is None else environ
    path = Path(path or default_path(environ))
    missing = f"{path} does not exist; copy install.env.example there and fill it in"
    try:
        text = path.read_text()
    except FileNotFoundError:
        if required:
            raise InstallConfigError(missing) from None
        text = ""
    except OSError as exc:
        raise InstallConfigError(f"cannot read {path}: {exc}") from exc
    values = parse(text)
    errors = []
    for key in ENV_OVERRIDES:
        if key in environ:
            if UNSAFE.search(environ[key]):
                errors.append(f"{key} in the environment must not be quoted or contain spaces, $, "
                              "backslashes or shell syntax (;&|()<>)")
            values[key] = environ[key]
    if errors:
        raise InstallConfigError("\n".join(errors))
    try:
        return resolve(values, complete=required or first_install, first_install=first_install, source=path)
    except InstallConfigError as exc:
        if not path.exists():
            raise InstallConfigError(f"{missing}\n{exc}") from None
        raise


def render(env: dict) -> str:
    return "".join(f"{key}={value}\n" for key, value in env.items())


def _addresses():
    out = subprocess.run(["ip", "-4", "-o", "addr", "show"], capture_output=True, text=True, check=True).stdout
    found = {}
    for line in out.splitlines():
        fields = line.split()
        if len(fields) >= 4 and fields[2] == "inet":
            found.setdefault(fields[1], set()).add(fields[3].split("/")[0])
    return found


def check_host(env: dict, *, addresses=None, home=None) -> list:
    """What on this host contradicts *env*: each item says what to change."""
    addresses = _addresses() if addresses is None else addresses
    home = Path(home or Path.home())
    problems = []
    ip = env["FLEET_DOCKER_HOST_IP"]
    docker0 = addresses.get("docker0", set())
    if ip not in docker0:
        problems.append(f"FLEET_DOCKER_HOST_IP={ip} but docker0 has {', '.join(sorted(docker0)) or 'no address'}; "
                        "set it to docker0's address")
    if (home / "beads-server").is_dir():
        local = set().union(*addresses.values()) if addresses else set()
        host = env.get("BEADS_SERVER_HOST", "")
        if _ipv4(host) and host not in local:
            problems.append(f"BEADS_SERVER_HOST={host} is not an address of this host "
                            f"({', '.join(sorted(local))}); the beads server could not bind it")
    return problems


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    command = argv.pop(0) if argv else ""
    required = "--required" in argv
    first_install = "--first-install" in argv
    argv = [a for a in argv if a not in ("--required", "--first-install")]
    try:
        if command == "path":
            print(default_path())
            return 0
        if command in ("render", "shell"):
            merged = load(Path(argv[0]) if argv else None, required=required, first_install=first_install)
            if command == "render":
                sys.stdout.write(render(host_env(merged)))
            else:
                deploy_only = {key: merged[key] for key in KEYS if key in DEPLOY_ONLY}
                for key, value in {**host_env(merged), **deploy_only}.items():
                    print(f"{key}={shlex.quote(value)}")
            return 0
        if command == "check-host":
            env = (dict(line.split("=", 1) for line in Path(argv[0]).read_text().splitlines() if "=" in line)
                   if argv else dict(os.environ))
            problems = check_host(env)
            for problem in problems:
                print(f"install config: {problem}", file=sys.stderr)
            return 1 if problems else 0
    except InstallConfigError as exc:
        for line in str(exc).splitlines():
            print(f"install config: {line}", file=sys.stderr)
        return 1
    print(__doc__.split("\n\n")[-1], file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
