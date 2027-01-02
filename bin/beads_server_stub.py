"""A server-mode .beads workspace for one database on the shared beads server.

Used by bin/beads-enroll (workstation clones, through the command line
below), beads-doctor and beads-migrate, so they attach to the server the same
way. bd_env, the environment of one bd call, is also what fleet-handoff and
stale-beads use. It lived in controller/fleet/ until the Go cutover deleted that package
(vap-yj74). Standard library only, and no
package imports: beads-enroll runs this file directly. Only beads-enroll
calls ensure(), the one path that creates or repairs a database; the fleet
attaches with write() and has_database() and never creates one (vap-uusz).

When the database already exists, the workspace is written by hand and the
server is only read. `bd init --server --external` against an existing
database writes a dolt commit and rewrites its metadata, and in a git worktree
of an enrolled clone (or with BEADS_DIR set) it aborts with "Found existing
Dolt database". Only a database that does not exist yet, or holds no beads
schema, is made with `bd init`. An existing database whose init was cut off
before it stored issue_prefix, and that holds no issues yet, is finished with
the issue_prefix and _project_id rows init would have written; one that holds
issues is refused, since they were written under some other prefix.

Every attach copies the database's _project_id into .beads/metadata.json as
project_id, as `bd init` does. bd then refuses to open a different database
under this workspace ("PROJECT IDENTITY MISMATCH"), so a stale port or a wrong
server fails instead of reading or writing another project's issues. Without
a project_id bd skips that check, and `bd doctor` warns that cross-project
leakage cannot be detected.

The password never reaches argv, logs or exceptions. bd 1.3.0 reads the
credentials file for every command except `bd init --server`, which only takes
BEADS_DOLT_PASSWORD, so init alone gets it, through its environment.
"""

from __future__ import annotations

import argparse
import configparser
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

# bd's errors for "no such database" and "a database with no beads schema".
_MISSING = 'database "{database}" not found on Dolt server'
_NO_SCHEMA = "table not found: issues"
# Init writes a schema, migrations and config; each migration is slower the
# more databases the server holds (over 5 minutes with 62), and a cut-off init leaves a database every later call trusts.
# BEADS_INIT_TIMEOUT (whole seconds) overrides it.
INIT_TIMEOUT = 900
# The prefix goes into one SQL literal; nothing that could close it.
_PREFIX = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


def beads_dir(directory):
    """The .beads folder `bd -C directory` opens, or None when there is none.

    As bd looks for it: the directory and its parents, then, in a linked git
    worktree, the main checkout. A .beads/redirect file names another folder.
    """
    start = Path(directory).resolve()
    found = next((d / ".beads" for d in (start, *start.parents) if (d / ".beads").is_dir()), None)
    if found is None:
        try:
            common = subprocess.run(["git", "-C", str(start), "rev-parse", "--git-common-dir"],
                                    capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return None
        if common.returncode:
            return None
        found = (start / common.stdout.strip()).resolve().parent / ".beads"
    try:
        target = (found / "redirect").read_text().strip()
    except OSError:
        target = ""
    if target:
        found = (found.parent / target).resolve()
    return found if found.is_dir() else None


def bd_env(directory, host):
    """The environment for a bd call on the workspace at *directory*.

    bd 1.4 sends no password to a server address that only a folder's
    metadata.json names, so a server-mode folder gets *host* (the configured
    BEADS_SERVER_HOST, never the folder's own) in BEADS_DOLT_SERVER_HOST. No other folder may get it: bd would take a local
    database for a server one. With no host configured the environment is left
    as it is. The same rule as adapters.BDCommand in the Go core.
    """
    env = dict(os.environ)
    if not host:
        return env
    env.pop("BEADS_DOLT_SERVER_HOST", None)
    folder = beads_dir(directory)
    try:
        meta = json.loads((folder / "metadata.json").read_text()) if folder else {}
    except (OSError, ValueError):
        meta = {}
    if isinstance(meta, dict) and meta.get("dolt_mode") == "server":
        env["BEADS_DOLT_SERVER_HOST"] = host
    return env


def run(args, *, cwd, timeout, env=None):
    """subprocess.run(check=True, capture_output=True, text=True), except
    that a timeout kills bd's whole process group.

    Killing only bd left a child of `bd init` running after the first
    GpuScheduler enroll timed out: it held .beads.gate.lock and went on to
    create the database without its issue_prefix row (vap-prjq). Killing the
    group was not enough either: a descendant in a session of its own
    finished `bd init` later and rewrote the restored .beads (vap-fnvb), so
    every descendant is killed and waited for (kill_tree). Output goes
    through files, so a surviving child holding a pipe cannot block the wait.
    """
    with tempfile.TemporaryFile(mode="w+t") as out, tempfile.TemporaryFile(mode="w+t") as err:
        proc = subprocess.Popen(args, cwd=cwd, env=env, stdout=out, stderr=err, text=True,
                                start_new_session=True)
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_tree(proc)
            raise subprocess.TimeoutExpired(args, timeout) from None
        out.seek(0)
        err.seek(0)
        stdout, stderr = out.read(), err.read()
    if proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, args, stdout, stderr)
    return subprocess.CompletedProcess(args, 0, stdout, stderr)


def _children():
    """Each live process's children: from /proc on Linux (a slim container
    may have no ps), else from `ps` (macOS)."""
    proc = Path("/proc")
    if (proc / "self" / "stat").exists():
        children = {}
        for entry in proc.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                stat = (entry / "stat").read_text()
            except OSError:
                continue
            # pid (comm) state ppid ...: comm may hold spaces and parentheses.
            fields = stat[stat.rfind(")") + 2:].split()
            if len(fields) > 1 and fields[1].isdigit():
                children.setdefault(int(fields[1]), []).append(int(entry.name))
        return children
    try:
        listing = subprocess.run(["ps", "-A", "-o", "pid=", "-o", "ppid="], capture_output=True,
                                 text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    children = {}
    for line in listing.splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0].isdigit() and fields[1].isdigit():
            children.setdefault(int(fields[1]), []).append(int(fields[0]))
    return children


def _signal(pid, sig):
    try:
        os.kill(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _running(pid):
    """Whether pid still runs. A zombie does not: it can write nothing, and
    in a container with no init reaping orphans it never goes away."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return True
    return stat[stat.rfind(")") + 2:][:1] != "Z"


def kill_tree(proc, *, settle=10.0):
    """Kill proc, its process group and every descendant, wherever its
    session, and wait until they are gone (or *settle* seconds pass).

    The tree is frozen with SIGSTOP while it is walked, so nothing forks a
    new child in between; then each process gets SIGKILL."""
    found = {proc.pid}
    for _ in range(5):
        for pid in found:
            _signal(pid, signal.SIGSTOP)
        children = _children()
        grown = set(found)
        todo = list(found)
        while todo:
            for child in children.get(todo.pop(), []):
                if child not in grown:
                    grown.add(child)
                    todo.append(child)
        if grown == found:
            break
        found = grown
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    for pid in found:
        _signal(pid, signal.SIGKILL)
    proc.wait()
    deadline = time.monotonic() + settle
    alive = found - {proc.pid}
    while alive and time.monotonic() < deadline:
        alive = {pid for pid in alive if _running(pid)}
        if alive:
            time.sleep(0.05)


def init_timeout(timeout):
    """Seconds `bd init` may take: BEADS_INIT_TIMEOUT when set, else the
    longer of *timeout* and INIT_TIMEOUT. Raises ValueError for a value that
    is not a whole number of seconds above 0."""
    value = os.environ.get("BEADS_INIT_TIMEOUT", "").strip()
    if not value:
        return max(timeout, INIT_TIMEOUT)
    if not re.fullmatch(r"[0-9]+", value) or int(value) <= 0:
        raise ValueError(f"BEADS_INIT_TIMEOUT must be a whole number of seconds above 0, not {value!r}")
    return int(value)


def credentials_path():
    return Path(os.environ.get("BEADS_CREDENTIALS_FILE")
                or Path.home() / ".config" / "beads" / "credentials")


def password(host, port):
    """The server password for init, or None to connect without one.

    A password already in the environment wins. Errors never carry the
    file's contents.
    """
    if "BEADS_DOLT_PASSWORD" in os.environ:
        return os.environ["BEADS_DOLT_PASSWORD"]
    path = credentials_path()
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read(path)
    except (configparser.Error, UnicodeDecodeError):  # both can quote the file
        raise RuntimeError(f"cannot parse the beads credentials file {path}") from None
    return parser.get(f"{host}:{port}", "password", fallback=None)


def write(root, *, host, port, user, database, prefix=None):
    """Write root/.beads for *database* by hand. Touches no server.

    *prefix* is the issue prefix (default: the database name). The two differ
    for a repo whose issue IDs carry capitals or hyphens, such as prefix
    Example-App in database Example_App. For a database that exists, bd
    takes the prefix from the database, so this only matters to `bd init`.

    Built beside the target and renamed into place, so a concurrent reader
    never sees half a workspace. Raises FileExistsError if root/.beads exists.
    """
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    staged = Path(tempfile.mkdtemp(prefix=".beads.staged-", dir=root))  # mode 0700
    try:
        (staged / "metadata.json").write_text(json.dumps({
            "database": "dolt", "backend": "dolt", "dolt_mode": "server",
            "dolt_server_host": host, "dolt_server_user": user, "dolt_database": database},
            indent=2) + "\n")
        # The port lives in the port file: in metadata bd warns on every call.
        (staged / "dolt-server.port").write_text(f"{port}\n")
        # Never fork the database: a down server must fail, not start a private one.
        # bd 1.4 no longer reads the port file for a server on another machine;
        # it takes dolt.port from the config, which bd 1.3 accepts too.
        (staged / "config.yaml").write_text(
            f"dolt.auto-start: false\nissue-prefix: {prefix or database}\ndolt.port: {port}\n")
        try:
            os.rename(staged, root / ".beads")
        except OSError:
            if (root / ".beads").exists():
                raise FileExistsError(f"{root / '.beads'} already exists") from None
            raise
    finally:
        shutil.rmtree(staged, ignore_errors=True)
    return root


def set_config_port(beads_dir, port):
    """Put `dolt.port` in .beads/config.yaml, where bd 1.4 looks for the port of
    a server on another machine. Every other line stays as it is."""
    path = Path(beads_dir) / "config.yaml"
    text = path.read_text() if path.exists() else ""
    line = f"dolt.port: {port}"
    text, found = re.subn(r"(?m)^dolt\.port[ \t]*:.*$", line, text)
    if not found:
        text += ("\n" if text and not text.endswith("\n") else "") + line + "\n"
    path.write_text(text)


def move_port_to_port_file(beads_dir):
    """bd warns on every call while dolt_server_port sits in metadata.json.
    bd 1.3 looks in .beads/dolt-server.port first, bd 1.4 at dolt.port in the
    config, so the port goes to both."""
    beads_dir = Path(beads_dir)
    meta_path = beads_dir / "metadata.json"
    meta = json.loads(meta_path.read_text())
    if "dolt_server_port" not in meta:
        return
    port = meta.pop("dolt_server_port")
    # Port file first: a crash in between leaves a warning, never no port.
    (beads_dir / "dolt-server.port").write_text(f"{port}\n")
    set_config_port(beads_dir, port)
    staged = meta_path.with_name(meta_path.name + ".tmp")
    staged.write_text(json.dumps(meta, indent=2) + "\n")
    shutil.copymode(meta_path, staged)
    os.replace(staged, meta_path)


def has_database(bd, root, database, *, timeout, host):
    """Whether *database* exists on the server with a beads schema, asked
    through the hand-written workspace at root. A read: nothing is written.

    True when bd can count its issues; False when bd reports the database
    missing or without a beads schema. Any other failure (auth, network)
    raises CalledProcessError: neither attaching nor init would work.
    """
    try:
        run([bd, "-C", str(root), "count", "--json"], cwd=root, timeout=timeout,
            env=bd_env(root, host))
    except subprocess.CalledProcessError as error:
        said = f"{error.stdout or ''}\n{error.stderr or ''}"
        if _MISSING.format(database=database) in said or _NO_SCHEMA in said:
            return False
        raise
    return True


def issue_prefix(bd, root, *, timeout, host):
    """The database's issue_prefix config row, or "" when it is missing.

    bd counts and lists a database without one but refuses every write and
    import ("issue_prefix config is missing").
    """
    shown = run([bd, "-C", str(root), "config", "get", "issue_prefix", "--json"], cwd=root,
                timeout=timeout, env=bd_env(root, host)).stdout
    return json.loads(shown).get("value") or ""


def rows(bd, root, query, *, timeout, host):
    """The rows a read-only query returns, as `bd sql --json` gives them: a
    list of objects, such as [{"n": 32}]."""
    out = run([bd, "-C", str(root), "sql", "--json", query], cwd=root, timeout=timeout,
              env=bd_env(root, host)).stdout.strip()
    found = json.loads(out) if out else []
    if not isinstance(found, list) or not all(isinstance(row, dict) for row in found):
        raise ValueError(f"bd sql --json gave {out[:200]!r}, not a list of rows")
    return found


def project_id(bd, root, *, timeout, host):
    """The database's metadata _project_id, or None when it has none."""
    found = rows(bd, root, "SELECT value FROM metadata WHERE `key` = '_project_id'", timeout=timeout,
                 host=host)
    value = found[0].get("value") if len(found) == 1 else None
    return value if isinstance(value, str) and value else None


def issue_count(bd, root, *, timeout, host):
    """How many rows the database's issues table holds."""
    found = rows(bd, root, "SELECT COUNT(*) AS n FROM issues", timeout=timeout, host=host)
    count = found[0].get("n") if len(found) == 1 else None
    if isinstance(count, str) and count.isdigit():
        count = int(count)
    if not isinstance(count, int) or isinstance(count, bool):
        raise ValueError(f"cannot read an issue count from {found!r}")
    return count


def finish_init(bd, root, prefix, *, timeout, host):
    """Store the issue_prefix and _project_id rows a cut-off `bd init` never
    wrote, or refuse, changing nothing, if the database already holds issues:
    those were written under some other prefix, and only a person can say
    which.

    `bd config set` refuses issue_prefix and `bd rename-prefix` needs an old
    one, and re-running init against the existing database does not add it,
    so the rows are written with SQL: *prefix*, as init and the hand-written
    config.yaml would have stored it, and a fresh uuid4 as init makes. Each is
    an INSERT that only adds a missing row (and none once issues exist), never
    a REPLACE, so a concurrent enroll's row is never overwritten.
    """
    if not _PREFIX.fullmatch(prefix):
        raise ValueError(f"issue prefix {prefix!r} cannot be stored")
    count = issue_count(bd, root, timeout=timeout, host=host)
    if count:
        raise RuntimeError(
            f"the database has no issue_prefix but already holds {count} issues, written under some "
            "other prefix; changed nothing. Look at their ids (bd sql \"SELECT id FROM issues LIMIT 5\") "
            "and store that prefix by hand: bd sql \"INSERT INTO config (`key`, value) VALUES "
            "('issue_prefix', '<prefix>')\"")
    run([bd, "-C", str(root), "sql",
         "INSERT INTO config (`key`, value) "
         f"SELECT 'issue_prefix', '{prefix}' FROM DUAL WHERE NOT EXISTS (SELECT 1 FROM issues) "
         "AND NOT EXISTS (SELECT 1 FROM config WHERE `key` = 'issue_prefix')"],
        cwd=root, timeout=timeout, env=bd_env(root, host))
    stored = issue_prefix(bd, root, timeout=timeout, host=host)
    if stored != prefix:
        # Issues arrived since the count, or another enroll stored its own prefix.
        raise RuntimeError(f"the database's issue_prefix reads {stored!r} after storing {prefix!r}; "
                           "another writer got there first. Rerun to attach to it as it is now.")
    run([bd, "-C", str(root), "sql",
         "INSERT INTO metadata (`key`, value) "
         f"SELECT '_project_id', '{uuid.uuid4()}' FROM DUAL "
         "WHERE NOT EXISTS (SELECT 1 FROM metadata WHERE `key` = '_project_id')"],
        cwd=root, timeout=timeout, env=bd_env(root, host))


def set_project_id(beads_dir, value):
    """Write *value* into beads_dir/metadata.json as project_id, atomically."""
    meta_path = Path(beads_dir) / "metadata.json"
    meta = json.loads(meta_path.read_text())
    if meta.get("project_id") == value:
        return
    meta["project_id"] = value
    staged = meta_path.with_name(meta_path.name + ".tmp")
    staged.write_text(json.dumps(meta, indent=2) + "\n")
    shutil.copymode(meta_path, staged)
    os.replace(staged, meta_path)


def ensure(root, *, bd, host, port, user, database, timeout, init_args=(), steps=None, prefix=None):
    """Make root/.beads a server-mode workspace for *database*.

    Returns "attached" when the database already existed (hand-written, the
    server only read), "repaired" when it existed but its init had been cut
    off before storing issue_prefix (finish_init adds the rows; a database
    that holds issues is refused instead), or "created" when `bd init` made
    it. An attached or repaired stub gets the database's _project_id as its
    project_id; a database without one is attached without it. root/.beads
    must not exist yet. On any failure root/.beads is removed again. *prefix*
    is the issue prefix a new or repaired database gets (default: the
    database name).

    *steps*, if a list, gets each step's name appended as it starts, so the
    caller can say where a failure happened.
    """
    def step(name):
        if steps is not None:
            steps.append(name)

    root = Path(root)
    beads_dir = root / ".beads"
    step("reading BEADS_INIT_TIMEOUT")
    init_limit = init_timeout(timeout)  # a bad value fails before anything is written
    step("reading the credentials file")
    secret = password(host, port)  # a bad credentials file fails before any bd call
    step("writing the server-mode .beads")
    write(root, host=host, port=port, user=user, database=database, prefix=prefix)
    try:
        step("asking the server whether the database exists (bd count)")
        if has_database(bd, root, database, timeout=timeout, host=host):
            step("checking the database's issue_prefix (bd config get)")
            if issue_prefix(bd, root, timeout=timeout, host=host):
                outcome = "attached"
            else:
                step("finishing an interrupted init: storing issue_prefix and _project_id (bd sql)")
                finish_init(bd, root, prefix or database, timeout=timeout, host=host)
                outcome = "repaired"
            step("copying the database's _project_id into .beads/metadata.json (bd sql)")
            found = project_id(bd, root, timeout=timeout, host=host)
            if found is not None:
                set_project_id(beads_dir, found)
            return outcome
        shutil.rmtree(beads_dir)
        # A server init: the address is this caller's, so bd may send to it.
        env = {**os.environ, "BEADS_DOLT_SERVER_HOST": host}
        if secret is not None:
            env["BEADS_DOLT_PASSWORD"] = secret
        step("creating the database (bd init)")
        run([bd, "init", "--server", "--external", "--server-host", host, "--server-port", str(port),
             "--server-user", user, "--prefix", prefix or database, "--database", database,
             "--non-interactive", *init_args],
            cwd=root, env=env, timeout=init_limit)
        step("moving the port into .beads/dolt-server.port")
        move_port_to_port_file(beads_dir)
        step("turning off dolt auto-start (bd config set)")
        run([bd, "-C", str(root), "config", "set", "dolt.auto-start", "false"], cwd=root,
            timeout=timeout, env=bd_env(root, host))
    except BaseException:
        # A half-made .beads is one later calls would trust.
        shutil.rmtree(beads_dir, ignore_errors=True)
        raise
    return "created"


def describe(error):
    """What went wrong, for a person. bd's output is shown in full: it never
    carries the password, which only travels in init's environment. The
    command is shown, never the environment."""
    if isinstance(error, subprocess.CalledProcessError):
        lines = [f"bd failed (exit {error.returncode}): {' '.join(map(str, error.cmd))}"]
        for name, text in (("stdout", error.stdout), ("stderr", error.stderr)):
            text = (text or "").strip() or "(empty)"
            lines.append(f"bd {name}:\n{text}" if "\n" in text else f"bd {name}: {text}")
        return "\n".join(lines)
    if isinstance(error, subprocess.TimeoutExpired):
        return f"bd timed out after {error.timeout}s: {' '.join(map(str, error.cmd))}"
    return f"{type(error).__name__}: {error}"


def main(argv=None):
    """beads-enroll's entry point: prints "attached", "repaired" or "created".

    Any failure prints the step that failed and its cause to stderr and
    returns 1; nothing fails silently or as a bare traceback.
    """
    parser = argparse.ArgumentParser(description="Point root/.beads at the shared beads server.")
    parser.add_argument("command", choices=("ensure", "move-port"))
    parser.add_argument("--root", default=".")
    parser.add_argument("--bd", default="bd")
    parser.add_argument("--host")
    parser.add_argument("--port")
    parser.add_argument("--user")
    parser.add_argument("--database")
    parser.add_argument("--prefix", help="issue prefix (default: the database name)")
    parser.add_argument("--timeout", type=int, default=60)
    parser.add_argument("--init-arg", action="append", default=[], dest="init_args")
    args = parser.parse_args(argv)
    steps = []
    try:
        if args.command == "move-port":
            steps.append("moving the port into .beads/dolt-server.port")
            move_port_to_port_file(Path(args.root) / ".beads")
            return 0
        print(ensure(args.root, bd=args.bd, host=args.host, port=args.port, user=args.user,
                     database=args.database, timeout=args.timeout, init_args=args.init_args,
                     steps=steps, prefix=args.prefix))
    except Exception as error:  # every cause is reported, never a bare traceback
        where = steps[-1] if steps else "starting"
        print(f"server_stub {args.command} failed while {where}:\n{describe(error)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
