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

A new bot token is checked against GITEA_URL (from the install
configuration deploy.sh ships) unless --offline: it must have the scopes in
SCOPES, and the bot must be able to push to every --repo and to FLEET_OPS_REPO.
Nothing is written or started when a check fails. With --start, Vapula is enabled and
started, and so are the scanner and watchdog timers, which a first install
leaves off until the token exists; the command waits until Vapula answers. Secrets are read from files
or prompted for, never taken on the command line, and never printed.

python3 -m vapula.bootstrap bot --bot NAME --repo OWNER/R --admin-token-file PATH
creates the bot account, its token (written to the bot token file above) and
its write access, using a site administrator's token; without one it prints
the steps to do the same by hand.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from vapula import config

REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.*?-]+")
INSTALL_ENV = Path(".config/agent-fleet/install.env")

# The Gitea token scopes the fleet bot needs (Gitea 1.20+ scope names), and why:
SCOPES = {
    # GET /user: the scanner, watchdog and Vapula read the bot's own login;
    # the scanner's owner_is_user searches users (GET /users/search).
    "read:user": "reading the bot's login and searching users",
    # Issues, issue comments, labels, issue attachments and dependencies, and
    # GET /repos/issues/search: the scanner's queue, the watchdog's ops issue,
    # risk labels and worker evidence.
    "write:issue": "reading and updating issues, comments and labels",
    # Listing repositories (GET /user/repos), contents, branches, pushes over
    # HTTPS, pull requests, merges and commit statuses.
    "write:repository": "pushing branches and opening, updating and merging pull requests",
}
# Vapula's new-repository form creates repositories in its new_repo_org
# (POST /orgs/{org}/repos) with Vapula's token, which is the bot's unless
# --vapula-token-file names another.
ORG_SCOPE = ("write:organization", "creating repositories in Vapula's organization")
MINTED_SCOPES = (*SCOPES, ORG_SCOPE[0])
# PATCH on an organization name Gitea can never hold ("~" is never valid in a
# name): Gitea checks the token's scope before it looks the organization up,
# so the answer is 403 for a missing scope and 404 otherwise. Nothing changes.
ORG_PROBE = "/orgs/vapula~scope~probe"
TOKEN_NAME = "vapula-fleet"


def _install_env(home):
    """The install configuration deploy.sh shipped, as a dict; {} before the first deploy."""
    try:
        text = (home / INSTALL_ENV).read_text()
    except OSError:
        return {}
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line and not line.startswith("#"))


def _write_secret(path, text, *, replace=False):
    """Create *path* 0600 with *text*; never replaces an existing file unless *replace*.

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
        if replace:
            os.replace(temporary, path)
        else:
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


def _install_value(install, key):
    return os.environ.get(key) or install.get(key, "")


def _api(url, method, path, *, token=None, basic=None, payload=None, opener=urllib.request.urlopen):
    """(HTTP status, decoded body) for one Gitea API call; SystemExit when Gitea cannot be reached.

    *basic* is a (login, password) pair sent as HTTP basic authentication."""
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"token {token}"
    elif basic:
        headers["Authorization"] = "Basic " + base64.b64encode(":".join(basic).encode()).decode()
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(f"{url.rstrip('/')}/api/v1{path}", data=data, method=method, headers=headers)
    try:
        with opener(request, timeout=15) as response:
            status, raw = getattr(response, "status", None) or 200, response.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            raw = exc.read() or b""
        except Exception:  # noqa: BLE001 - the status is enough
            raw = b""
        finally:
            exc.close()
    except (urllib.error.URLError, OSError) as exc:
        raise SystemExit(f"bootstrap: cannot reach {url} ({getattr(exc, 'reason', exc)}); "
                         "check GITEA_URL in the install configuration") from None
    text = raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw or "")
    try:
        return status, json.loads(text) if text else None
    except ValueError:
        return status, text


def _scope_refused(status, body):
    """Gitea's 403 for a token without the scope a route needs (routers/api/v1 tokenRequiresScopes)."""
    return status == 403 and "required scope" in json.dumps(body).lower()


def token_page(url):
    return f"{url.rstrip('/')}/user/settings/applications"


def collaboration_page(url, repo):
    return f"{url.rstrip('/')}/{repo}/settings/collaboration"


def scope_list(scopes):
    return ", ".join(scopes)


def check_scopes(url, token, probe_repo, *, organization=True, opener=urllib.request.urlopen):
    """The scopes the token lacks, as (scope, why) pairs.

    Gitea has no API that lists the scopes of the token in use, so each is
    probed. A GET proves a read scope; a write scope is probed with a PATCH
    on an issue and a pull request numbered 0 in *probe_repo*, which never
    exist (Gitea numbers from 1), so Gitea answers 404 once the scope check
    passes. Nothing is created or changed."""
    probes = [("read:user", "GET", "/user")]
    if probe_repo:
        probes += [("write:issue", "PATCH", f"/repos/{probe_repo}/issues/0"),
                   ("write:repository", "PATCH", f"/repos/{probe_repo}/pulls/0")]
    if organization:
        probes.append((ORG_SCOPE[0], "PATCH", ORG_PROBE))
    missing = []
    for scope, method, path in probes:
        status, body = _api(url, method, path, token=token, payload={} if method != "GET" else None, opener=opener)
        if _scope_refused(status, body):
            missing.append((scope, SCOPES.get(scope) or ORG_SCOPE[1]))
    return missing


def check_repos(url, token, login, repos, *, opener=urllib.request.urlopen):
    """(problems, visible) for the bot's access to *repos*, a list of (repo, role) pairs.

    *visible* are the repositories Gitea showed the token."""
    problems, visible = [], []
    for repo, role in repos:
        status, body = _api(url, "GET", "/repos/" + urllib.parse.quote(repo, safe="/"), token=token, opener=opener)
        if _scope_refused(status, body):  # no repository scope at all: no repository can be checked
            return [f"the bot token lacks the write:repository scope ({SCOPES['write:repository']}): make a "
                    f"new token for {login} at {token_page(url)} with: {scope_list(MINTED_SCOPES)}"], []
        if status == 404:
            problems.append(f"{role} {repo} does not exist on {url}, or {login} cannot see it: create it, "
                            f"then add {login} as a Write collaborator at {collaboration_page(url, repo)}")
            continue
        if status != 200 or not isinstance(body, dict):
            problems.append(f"{role} {repo}: Gitea answered HTTP {status}; check it at {url}/{repo}")
            continue
        visible.append(repo)
        if not (body.get("permissions") or {}).get("push"):
            problems.append(f"{login} cannot push to {role} {repo}: add it as a Write collaborator at "
                            f"{collaboration_page(url, repo)}")
        elif body.get("archived"):
            problems.append(f"{role} {repo} is archived: unarchive it at {url}/{repo}/settings")
    return problems, visible


def check_access(url, token, login, repos, ops_repo, *, organization=True, opener=urllib.request.urlopen):
    """Every reason the bot token is not ready for the fleet; [] when it is.

    *repos* are the --repo names; *ops_repo* is FLEET_OPS_REPO, which the
    watchdog files its incident issue in. *organization* asks for the
    organization scope too (the token is also Vapula's)."""
    problems = []
    targets = [(repo, "repository") for repo in repos if "*" not in repo and "?" not in repo]
    if ops_repo:
        targets.append((ops_repo, "the watchdog's FLEET_OPS_REPO"))
    else:
        problems.append("FLEET_OPS_REPO is not set in the install configuration: set it to the owner/name "
                        "repository the watchdog files incidents in, and deploy again")
    repo_problems, visible = check_repos(url, token, login, targets, opener=opener)
    wanted = MINTED_SCOPES if organization else tuple(SCOPES)
    for scope, why in check_scopes(url, token, visible[-1] if visible else None,
                                   organization=organization, opener=opener):
        problems.append(f"the bot token lacks the {scope} scope ({why}): make a new token for {login} at "
                        f"{token_page(url)} with: {scope_list(wanted)}")
    return problems + repo_problems


def check_gitea(url, token, *, opener=urllib.request.urlopen):
    """The login the token belongs to; SystemExit naming the problem otherwise."""
    request = urllib.request.Request(f"{url.rstrip('/')}/api/v1/user",
                                     headers={"Authorization": f"token {token}", "Accept": "application/json"})
    try:
        with opener(request, timeout=15) as response:
            login = json.loads(response.read().decode()).get("login")
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read() or b""
        except Exception:  # noqa: BLE001 - the status is enough
            body = b""
        if exc.code == 403 and b"required scope" in body.lower():
            raise SystemExit(f"bootstrap: the bot token lacks the read:user scope ({SCOPES['read:user']}): "
                             f"make a new token at {token_page(url)} with: {scope_list(MINTED_SCOPES)}") from None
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


def manual_steps(url, bot, repos, token_file, reason):
    """The steps a person takes in Gitea's web pages instead of `bootstrap bot`."""
    base = url.rstrip("/")
    lines = [f"bootstrap: {reason}", "", "Set up the bot by hand in Gitea:",
             f"1. Signed in as a site administrator, create the user {bot} at {base}/-/admin/users/new",
             "   (or register it at " + f"{base}/user/sign_up). Do not make it an administrator.",
             f"2. Signed in as {bot}, generate a token at {token_page(base)} with these permissions:"]
    lines += [f"     {scope.split(':')[1]}: {'Read and write' if scope.startswith('write') else 'Read'}"
              for scope in MINTED_SCOPES]
    lines += [f"   ({scope_list(MINTED_SCOPES)}), and save it to a private file:",
              "     (umask 077; cat > ~/fleet-bot-token)   # paste, then Ctrl-D",
              f"3. Add {bot} as a collaborator with Write on each repository:"]
    lines += [f"     {collaboration_page(base, repo)}" for repo in repos]
    lines += [f"4. Run bootstrap with that file; it checks the scopes and access before it writes {token_file}:",
              "     python3 -m vapula.bootstrap --bot-token-file ~/fleet-bot-token "
              + "".join(f"--repo {repo} " for repo in repos[:-1]) + "--start",
              "   then delete ~/fleet-bot-token.",
              "",
              "Later repositories: the scanner can add the bot to the owner's new repositories itself",
              "when an owner token is at ~/.config/agent-fleet/owner-gitea-token (docs/runbook.md,",
              "'Creating the owner token')."]
    return "\n".join(lines)


def _password_for_bot():
    # Satisfies any PASSWORD_COMPLEXITY setting (lower, upper, digit, special).
    return secrets.token_urlsafe(32) + "aA1!"


def _secret_file(path):
    """The secret in *path*, refused unless only its owner can read it."""
    try:
        mode = os.stat(path).st_mode
    except OSError as exc:
        raise SystemExit(f"bootstrap: cannot read {path} ({exc.strerror})") from None
    if stat.S_IMODE(mode) & 0o077:
        raise SystemExit(f"bootstrap: {path} is readable by others; chmod 600 {path} first")
    value = Path(path).read_text().strip()
    if not value:
        raise SystemExit(f"bootstrap: {path} is empty")
    return value


def _message(body, *secrets_):
    """Gitea's error message, without any secret, for one line of output."""
    text = body.get("message") if isinstance(body, dict) else body
    text = " ".join(str(text or "").split())[:200]
    for secret in secrets_:
        if secret:
            text = text.replace(secret, "[redacted]")
    return text


def token_status(url, token, bot, probe_repo, *, opener=urllib.request.urlopen):
    """None when *token* is *bot*'s and has every scope bootstrap mints; otherwise why not.

    *probe_repo* is a repository *bot* can see, for the write-scope probes."""
    status, body = _api(url, "GET", "/user", token=token, opener=opener)
    if _scope_refused(status, body):
        return "it lacks the read:user scope"
    if status != 200 or not isinstance(body, dict):
        return f"Gitea refused it (HTTP {status})"
    if str(body.get("login", "")).casefold() != bot.casefold():
        return f"it belongs to {body.get('login')!r}, not {bot}"
    missing = check_scopes(url, token, probe_repo, opener=opener)
    if missing:
        return "it lacks " + scope_list(scope for scope, _ in missing)
    return None


def bot_main(argv, *, home=None, opener=urllib.request.urlopen):
    parser = argparse.ArgumentParser(
        prog="python3 -m vapula.bootstrap bot",
        description="Create the fleet's Gitea bot account, its token and its write access. "
                    "Without a site administrator's token, print the steps to do it by hand.")
    parser.add_argument("--bot", required=True, help="the bot's Gitea login, for example fleet-bot")
    parser.add_argument("--repo", action="append", default=[],
                        help="owner/name the bot gets Write on (repeatable); FLEET_OPS_REPO is always included")
    parser.add_argument("--admin-token-file",
                        help="private (0600) file holding a site administrator's Gitea token with the "
                             "write:admin, write:repository and read:user scopes")
    parser.add_argument("--email", help="the bot's email address (default: BOT@noreply.GITEA-HOST)")
    parser.add_argument("--replace", action="store_true",
                        help="replace a bot token file that is not this bot's or lacks a scope")
    parser.add_argument("--reset-password", action="store_true",
                        help="when the bot account already exists and needs a new token, set its password "
                             "to a new random one first (Gitea creates tokens only with the user's password)")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", args.bot):
        parser.error(f"--bot {args.bot}: not a Gitea login")
    for repo in args.repo:
        if not REPO.fullmatch(repo) or "*" in repo or "?" in repo:
            parser.error(f"--repo {repo}: must be owner/name")

    home = Path(home or Path.home())
    install = _install_env(home)
    url = _install_value(install, "GITEA_URL").rstrip("/")
    if not url:
        raise SystemExit("bootstrap: no GITEA_URL: deploy first (it ships the install configuration)")
    ops_repo = _install_value(install, "FLEET_OPS_REPO")
    if not ops_repo:
        raise SystemExit("bootstrap: FLEET_OPS_REPO is not set in the install configuration: set it to the "
                         "owner/name repository the watchdog files incidents in, and deploy again")
    repos = list(dict.fromkeys([*args.repo, ops_repo]))
    token_file = plan(home)["bot_token"]

    def steps(reason):
        print(manual_steps(url, args.bot, repos, token_file, reason))
        return 1

    if not args.admin_token_file:
        return steps("no --admin-token-file, so nothing was changed")
    admin_token = _secret_file(args.admin_token_file)

    def admin(method, path, payload=None):
        return _api(url, method, path, token=admin_token, payload=payload, opener=opener)

    status, me = admin("GET", "/user")
    if status != 200 or not isinstance(me, dict):
        return steps(f"Gitea refused the administrator token (HTTP {status}), so nothing was changed")
    if not me.get("is_admin"):
        return steps(f"the administrator token belongs to {me.get('login')}, who is not a site administrator, "
                     "so nothing was changed")
    if str(me.get("login", "")).casefold() == args.bot.casefold():
        raise SystemExit("bootstrap: --bot names the administrator itself; choose a separate bot account")

    existing = token_file.read_text().strip() if token_file.exists() else None
    if existing and not args.replace:
        status, owner = _api(url, "GET", "/user", token=existing, opener=opener)
        if status != 200 or not isinstance(owner, dict) or str(owner.get("login", "")).casefold() != args.bot.casefold():
            who = (f"belongs to {owner.get('login')!r}" if status == 200 and isinstance(owner, dict)
                   else f"is refused (HTTP {status})")
            raise SystemExit(f"bootstrap: {token_file} holds a token that {who}, not {args.bot}'s; "
                             "nothing was changed; pass --replace to replace it with a new one")

    changes = []
    user_path = "/users/" + urllib.parse.quote(args.bot, safe="")
    status, user = admin("GET", user_path)
    password = None
    if status == 404:
        host = urllib.parse.urlsplit(url).hostname or "localhost"
        password = _password_for_bot()
        status, user = admin("POST", "/admin/users", {
            "username": args.bot, "email": args.email or f"{args.bot}@noreply.{host}", "password": password,
            "must_change_password": False, "send_notify": False, "login_name": args.bot, "source_id": 0})
        if status != 201:
            raise SystemExit(f"bootstrap: Gitea did not create the user {args.bot} (HTTP {status}: "
                             f"{_message(user, password, admin_token)}); pass --email if it refused the address")
        changes.append(f"created the Gitea user {args.bot}")
    elif status != 200 or not isinstance(user, dict):
        raise SystemExit(f"bootstrap: cannot look up the user {args.bot} (HTTP {status})")
    elif user.get("is_admin"):
        raise SystemExit(f"bootstrap: {args.bot} is a site administrator; the fleet bot must be an ordinary account")

    for repo in repos:
        repo_path = "/repos/" + urllib.parse.quote(repo, safe="/")
        status, _ = admin("GET", repo_path)
        if status == 404:
            raise SystemExit(f"bootstrap: {repo} does not exist on {url}; create it, then run this again")
        if status != 200:
            raise SystemExit(f"bootstrap: cannot read {repo} with the administrator token (HTTP {status})")
        collaborator = f"{repo_path}/collaborators/{urllib.parse.quote(args.bot, safe='')}"
        status, found = admin("GET", f"{collaborator}/permission")
        if status == 200 and isinstance(found, dict) and found.get("permission") in ("write", "admin", "owner"):
            continue
        status, body = admin("PUT", collaborator, {"permission": "write"})
        if status not in (200, 204):
            raise SystemExit(f"bootstrap: Gitea did not give {args.bot} Write on {repo} "
                             f"(HTTP {status}: {_message(body, admin_token)})")
        changes.append(f"gave {args.bot} Write on {repo}")

    token = None
    if existing:
        problem = token_status(url, existing, args.bot, ops_repo, opener=opener)
        if problem is None:
            token = existing
        elif not args.replace:
            raise SystemExit(f"bootstrap: {token_file} holds a token that will not do ({problem}); "
                             "pass --replace to replace it with a new one")
    if token is None:
        if password is None:
            if (user or {}).get("source_id") not in (None, 0):
                return steps(f"{args.bot} signs in through an external source, so bootstrap cannot make its token")
            if not args.reset_password:
                return steps(f"{args.bot} already exists and Gitea makes a token only with its password: "
                             "pass --reset-password to let bootstrap set a new random one")
            password = _password_for_bot()
            status, body = admin("PATCH", f"/admin/users/{urllib.parse.quote(args.bot, safe='')}", {
                "password": password, "must_change_password": False,
                "login_name": (user or {}).get("login_name") or args.bot, "source_id": 0})
            if status != 200:
                raise SystemExit(f"bootstrap: Gitea did not reset {args.bot}'s password (HTTP {status}: "
                                 f"{_message(body, password, admin_token)})")
            changes.append(f"set a new random password for {args.bot} (never stored or shown)")
        name = f"{TOKEN_NAME}-{time.strftime('%Y%m%d%H%M%S', time.gmtime())}"
        status, body = _api(url, "POST", f"{user_path}/tokens", basic=(args.bot, password),
                            payload={"name": name, "scopes": list(MINTED_SCOPES)}, opener=opener)
        token = body.get("sha1") if isinstance(body, dict) else None
        if status != 201 or not isinstance(token, str) or not token:
            hint = (" Gitea may have basic authentication turned off ([service] ENABLE_BASIC_AUTHENTICATION)."
                    if status == 401 else "")
            return steps(f"Gitea did not create a token for {args.bot} (HTTP {status}: "
                         f"{_message(body, password, admin_token)}).{hint}")
        _write_secret(token_file, token + "\n", replace=token_file.exists())
        changes.append(f"created the token {name} ({scope_list(MINTED_SCOPES)}) in {token_file}")

    problems = check_access(url, token, args.bot, args.repo, ops_repo, opener=opener)
    for change in changes:
        print(f"bootstrap: {change}")
    if not changes:
        print(f"bootstrap: {args.bot}, its token and its access were already set up; nothing changed")
    if problems:
        for problem in problems:
            print(f"bootstrap: {problem}", file=sys.stderr)
        raise SystemExit("bootstrap: the bot is still not ready")
    print(f"bootstrap: {args.bot} is ready; next: python3 -m vapula.bootstrap "
          + " ".join(f"--repo {repo}" for repo in args.repo) + (" " if args.repo else "") + "--start")
    print("bootstrap: the scanner can also give the bot Write on the owner's new repositories, with an owner "
          "token at ~/.config/agent-fleet/owner-gitea-token (docs/runbook.md, 'Creating the owner token')")
    return 0


def main(argv=None, *, home=None, opener=urllib.request.urlopen, run=subprocess.run):
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["bot"]:
        return bot_main(argv[1:], home=home, opener=opener)
    parser = argparse.ArgumentParser(prog="python3 -m vapula.bootstrap",
                                     description="First-run setup on the fleet host. "
                                     "'python3 -m vapula.bootstrap bot --help' sets up the Gitea bot account.")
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
        url = _install_value(install, "GITEA_URL")
        if not url:
            raise SystemExit("bootstrap: no GITEA_URL: deploy first (it ships the install configuration), "
                             "or pass --offline")
        login = check_gitea(url, bot_token, opener=opener)
        print(f"bootstrap: the bot token belongs to {login} on {url}")
        shared = not args.vapula_token_file and not paths["vapula_token"].exists()
        problems = check_access(url, bot_token, login, args.repo, _install_value(install, "FLEET_OPS_REPO"),
                                organization=shared, opener=opener)
        if problems:
            for problem in problems:
                print(f"bootstrap: {problem}", file=sys.stderr)
            raise SystemExit("bootstrap: the bot is not ready; nothing was written or started")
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
