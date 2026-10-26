"""First-run setup on the fleet host: python3 -m vapula.bootstrap

Creates what Vapula and the scanner need before their first start, and only
what is missing; an existing file is never changed:

- ~/.config/vapula/config.json: one local contact and the owner's password
  hash (vapula.passwd changes the password later).
- ~/.config/agent-fleet/gitea-token: the fleet bot's Gitea token, which the
  scanner, the watchdog and the catalog use.
- ~/.config/vapula/gitea-token: Vapula's Gitea token, the bot's unless
  --vapula-token-file names another.
- The state directories the units write to.

The bot token is checked against GITEA_URL (from the install configuration
deploy.sh ships) unless --offline. With --start, Vapula is enabled and
started, and so are the scanner and watchdog timers, which a first install
leaves off until the token exists; the command waits until Vapula answers. Secrets are read from files
or prompted for, never taken on the command line, and never printed.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from vapula import config

REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.*?-]+")
INSTALL_ENV = Path(".config/agent-fleet/install.env")


def _install_env(home):
    """The install configuration deploy.sh shipped, as a dict; {} before the first deploy."""
    try:
        text = (home / INSTALL_ENV).read_text()
    except OSError:
        return {}
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line and not line.startswith("#"))


def _write_secret(path, text):
    """Create *path* 0600 with *text*; never replaces an existing file.

    Written in full to a temporary name first, then linked into place, so an
    interrupted run never leaves a short file that a later run would keep."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temporary, path)  # fails if path appeared meanwhile
    finally:
        temporary.unlink(missing_ok=True)


def _read_secret(path, prompt):
    if path:
        value = Path(path).read_text().strip()
    elif sys.stdin.isatty():
        value = getpass.getpass(prompt).strip()
    else:
        raise SystemExit(f"bootstrap: {prompt.rstrip(': ')} is needed; pass it in a file or run interactively")
    if not value:
        raise SystemExit(f"bootstrap: {prompt.rstrip(': ')} is empty")
    return value


def _password(path):
    if path:
        password = Path(path).read_text().rstrip("\n")
    elif sys.stdin.isatty():
        password = getpass.getpass("New Vapula password: ")
        if password != getpass.getpass("Repeat: "):
            raise SystemExit("bootstrap: passwords differ; nothing changed")
    else:
        raise SystemExit("bootstrap: the owner password is needed; pass --password-file or run interactively")
    if len(password) < 8:
        raise SystemExit("bootstrap: the password must be at least 8 characters")
    return password


def check_gitea(url, token, *, opener=urllib.request.urlopen):
    """The login the token belongs to; SystemExit naming the problem otherwise."""
    request = urllib.request.Request(f"{url.rstrip('/')}/api/v1/user",
                                     headers={"Authorization": f"token {token}", "Accept": "application/json"})
    try:
        with opener(request, timeout=15) as response:
            login = json.loads(response.read().decode()).get("login")
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"bootstrap: {url} refused the bot token (HTTP {exc.code}); "
                         "check the token, or pass --offline to skip this check") from None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise SystemExit(f"bootstrap: cannot reach {url} ({exc}); check GITEA_URL in the install "
                         "configuration, or pass --offline to skip this check") from None
    if not isinstance(login, str) or not login:
        raise SystemExit(f"bootstrap: {url} did not say whose token this is")
    return login


def plan(home):
    """The files and directories bootstrap manages."""
    vapula_config = Path(os.environ.get("VAPULA_CONFIG") or home / ".config/vapula/config.json")
    return {
        "config": vapula_config,
        "bot_token": home / ".config/agent-fleet/gitea-token",
        "vapula_token": home / ".config/vapula/gitea-token",
        "dirs": [home / ".config/vapula", home / ".config/agent-fleet", home / ".local/state/vapula",
                 home / ".local/state/agent-fleet", home / "agent-fleet/avatars", home / "openhands/projects"],
    }


def new_config(password, repos):
    data = {"contacts": [{"id": "local", "name": "Local", "tier": "local", "modes": ["direct", "tickets"]}],
            "repos": list(repos), "password_scrypt": config.hash_password(password)}
    return json.dumps(data, indent=2) + "\n"


def wait_ready(port, *, seconds=60, opener=urllib.request.urlopen):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            with opener(f"http://127.0.0.1:{port}/", timeout=3):
                return True
        except urllib.error.HTTPError:
            return True  # it answered
        except (urllib.error.URLError, OSError):
            time.sleep(2)
    return False


def main(argv=None, *, home=None, opener=urllib.request.urlopen, run=subprocess.run):
    parser = argparse.ArgumentParser(prog="python3 -m vapula.bootstrap",
                                     description="First-run setup on the fleet host.")
    parser.add_argument("--bot-token-file", help="file holding the fleet bot's Gitea token (else prompted)")
    parser.add_argument("--vapula-token-file", help="file holding Vapula's own Gitea token (default: the bot's)")
    parser.add_argument("--password-file", help="file holding the owner's Vapula password (else prompted)")
    parser.add_argument("--repo", action="append", default=[], help="owner/name Vapula offers for jobs (repeatable)")
    parser.add_argument("--offline", action="store_true", help="skip checking the bot token against Gitea")
    parser.add_argument("--start", action="store_true", help="start Vapula and the scanner and watchdog timers, then wait for Vapula")
    args = parser.parse_args(argv)
    for repo in args.repo:
        if not REPO.fullmatch(repo):
            parser.error(f"--repo {repo}: must be owner/name")

    home = Path(home or Path.home())
    install = _install_env(home)
    paths = plan(home)
    for directory in paths["dirs"]:
        directory.mkdir(parents=True, exist_ok=True)
    for private in (home / ".config/vapula", home / ".config/agent-fleet", home / ".local/state/vapula"):
        private.chmod(0o700)

    report = []
    bot_token = None
    if paths["bot_token"].exists():
        report.append(f"kept    {paths['bot_token']}")
    else:
        bot_token = _read_secret(args.bot_token_file, "Fleet bot Gitea token: ")
    if not args.offline and bot_token is not None:
        url = os.environ.get("GITEA_URL") or install.get("GITEA_URL")
        if not url:
            raise SystemExit("bootstrap: no GITEA_URL: deploy first (it ships the install configuration), "
                             "or pass --offline")
        login = check_gitea(url, bot_token, opener=opener)
        print(f"bootstrap: the bot token belongs to {login} on {url}")
    if bot_token is not None:
        _write_secret(paths["bot_token"], bot_token + "\n")
        report.append(f"created {paths['bot_token']}")

    if paths["vapula_token"].exists():
        report.append(f"kept    {paths['vapula_token']}")
    else:
        token = (_read_secret(args.vapula_token_file, "Vapula Gitea token: ") if args.vapula_token_file
                 else bot_token or paths["bot_token"].read_text().strip())
        _write_secret(paths["vapula_token"], token + "\n")
        report.append(f"created {paths['vapula_token']}")

    if paths["config"].exists():
        report.append(f"kept    {paths['config']}")
    else:
        _write_secret(paths["config"], new_config(_password(args.password_file), args.repo))
        report.append(f"created {paths['config']}")
    try:
        config.load(paths["config"])
    except config.ConfigError as exc:
        raise SystemExit(f"bootstrap: {paths['config']} is not a valid Vapula configuration: {exc}") from None

    for line in report:
        print(f"bootstrap: {line}")
    port = install.get("VAPULA_PORT", "8800")
    if args.start:
        started = run(["systemctl", "--user", "enable", "--now", "vapula.service"])
        if not started.returncode:
            # A first install leaves these off until the bot token exists (deploy.sh).
            started = run(["systemctl", "--user", "enable", "--now",
                           "agent-fleet-scan.timer", "agent-fleet-watchdog.timer"])
        if started.returncode:
            raise SystemExit("bootstrap: Vapula or the fleet timers did not start; run deploy.sh first, "
                             "then see journalctl --user -u vapula.service")
        if not wait_ready(port, opener=opener):
            raise SystemExit(f"bootstrap: Vapula did not answer on port {port} within a minute; "
                             "see journalctl --user -u vapula.service")
        print(f"bootstrap: Vapula is up on port {port}; log in with the password you set")
    else:
        print("bootstrap: done; start Vapula with --start, or run deploy.sh again")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
