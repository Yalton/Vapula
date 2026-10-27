"""The install configuration: the host, network and service values one installation chooses.

The operator keeps it in controller/install.env (see install.env.example),
or the file FLEET_INSTALL_CONFIG names. deploy.sh validates it here, renders
the values the services read, and ships them to the host as
~/.config/agent-fleet/install.env. Every unit loads that file with
EnvironmentFile=, which overrides the unit's own Environment= defaults, so
the code's and units' defaults only describe the original devhost installation.

FLEET_HOST, FLEET_EYESOL8_REPO and FLEET_SKILLS_REPO set in the deploying
shell override the file; no other variable does. The file is KEY=VALUE lines, # comments and blank lines. Values are never
quoted and never hold whitespace, quotes, $ or backslashes, so systemd and the
shell read every line the same way.

It holds no secrets: tokens and passwords stay in their own 0600 files.

    python3 -m fleet.install_config render [FILE]   validated host env on stdout
    python3 -m fleet.install_config shell [FILE]    the same, shell-quoted, for deploy.sh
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

# Each key the operator may set: (default, what it is). An empty default means
# the feature is off unless the operator sets it. The defaults are devhost's.
KEYS = {
    "FLEET_HOST": ("yalt@192.168.1.154", "ssh destination deploy.sh installs to (user@host)"),
    "GITEA_URL": ("https://gitea.example", "Gitea base URL"),
    "FLEET_CATALOG_OWNERS": ("yalt", "comma-separated Gitea owners the worker catalog lists"),
    "FLEET_OPS_REPO": ("vapula-bot/agent-fleet-ops", "owner/name the watchdog files fleet incidents in"),
    "FLEET_SKILLS_REPO": ("git@gitea.example:yalt/fleet-skills.git",
                          "git URL of the shared worker skills; empty for none"),
    "FLEET_EYESOL8_REPO": ("https://github.com/Yalton/Eyesol8.git", "git URL of Eyesol8 for the worker image"),
    "BEADS_BACKUP_GIT_URL": ("git@gitea.example:yalt/beads-backup.git",
                             "git URL the shared beads server backs up to"),
    "FLEET_DOCKER_HOST_IP": ("172.17.0.1", "docker0's address: the broker, catalog, search and Vapula's "
                                           "worker listener bind it"),
    "FLEET_BROKER_UPSTREAM": ("", "model proxy the broker forwards to; empty for http://<docker host ip>:8787"),
    "FLEET_OPENCODE_BASE_URL": ("http://192.168.1.174:8080/v1", "OpenAI-compatible endpoint for local agents"),
    "FLEET_OPENCODE_MODEL": ("ornith-1.5-q4", "model ID local agents use at that endpoint"),
    "FLEET_SEARXNG_URL": ("http://192.168.1.112:7070", "SearXNG for worker web search; empty for none"),
    "BEADS_SERVER_HOST": ("192.168.1.154", "address the shared beads Dolt server binds, on this host"),
    "FLEET_BEELZE_TUNNEL_HOST": ("192.168.1.212", "ssh host of the Beelze MCP tunnel; empty for none"),
    "VAPULA_EXPOSURE": ("legacy-lan", "browser exposure: local or proxy (legacy-lan only for existing installs)"),
    "VAPULA_PUBLIC_ORIGIN": ("", "HTTPS origin, such as https://vapula.example.net, for proxy exposure"),
}

# The keys the deploying shell may override (FLEET_HOST=... bash deploy.sh).
ENV_OVERRIDES = ("FLEET_HOST", "FLEET_EYESOL8_REPO", "FLEET_SKILLS_REPO")

# Keys only deploy.sh uses; never shipped to the host.
DEPLOY_ONLY = {"FLEET_HOST"}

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


def default_path() -> Path:
    return Path(os.environ.get("FLEET_INSTALL_CONFIG") or Path(__file__).resolve().parents[1] / "install.env")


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
    if key in ("BEADS_SERVER_HOST", "FLEET_BEELZE_TUNNEL_HOST"):
        return None if _ipv4(value) or HOSTNAME.fullmatch(value) else "must be an IPv4 address or hostname"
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
OPTIONAL = {key for key, (default, _) in KEYS.items() if not default} | {
    "FLEET_SKILLS_REPO", "FLEET_SEARXNG_URL", "FLEET_BEELZE_TUNNEL_HOST"}


def resolve(values: dict, *, complete=False, first_install=False) -> dict:
    """The operator's values over the defaults, validated together.

    *complete* (a first install, or an explicitly named file) needs every key
    set: a new host must never run on devhost's addresses by omission."""
    merged = {key: values.get(key, default) for key, (default, _) in KEYS.items()}
    errors = []
    if complete:
        errors += [f"{key} is not set ({KEYS[key][1]}); set it, or leave it empty to turn it off"
                   if key in OPTIONAL else f"{key} is not set ({KEYS[key][1]})"
                   for key in KEYS if key not in values]
    for key, value in merged.items():
        if not value:
            if key not in OPTIONAL:
                errors.append(f"{key} is required ({KEYS[key][1]})")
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
    if merged["BEADS_SERVER_HOST"] == ip:
        errors.append(f"BEADS_SERVER_HOST={ip} is docker0's address; workers could reach the beads server. "
                      "Use the host's LAN address")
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
    """The resolved configuration from *path*; the defaults when it is missing and not *required*.

    Only ENV_OVERRIDES may come from *environ* (the deploying shell), the
    keys deploy.sh honoured before this file existed: a variable a
    workstation exports for other work must never reach the host."""
    path = Path(path or default_path())
    try:
        text = path.read_text()
    except FileNotFoundError:
        if required:
            raise InstallConfigError(f"{path} does not exist; copy install.env.example there and fill it in") \
                from None
        text = ""
    except OSError as exc:
        raise InstallConfigError(f"cannot read {path}: {exc}") from exc
    values = parse(text)
    environ = os.environ if environ is None else environ
    errors = []
    for key in ENV_OVERRIDES:
        if key in environ:
            if UNSAFE.search(environ[key]):
                errors.append(f"{key} in the environment must not be quoted or contain spaces, $, "
                              "backslashes or shell syntax (;&|()<>)")
            values[key] = environ[key]
    if errors:
        raise InstallConfigError("\n".join(errors))
    return resolve(values, complete=required or first_install, first_install=first_install)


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
        host = env["BEADS_SERVER_HOST"]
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
        if command in ("render", "shell"):
            merged = load(Path(argv[0]) if argv else None, required=required, first_install=first_install)
            if command == "render":
                sys.stdout.write(render(host_env(merged)))
            else:
                for key, value in {**host_env(merged), "FLEET_HOST": merged["FLEET_HOST"]}.items():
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
