"""The fleet's only route to repo beads on the shared beads server (vap-y6j.6).

One Dolt SQL server on devhost holds every enrolled repository's beads, one
database per repository prefix. Workstations and this scanner all talk to it
in bd's external-server mode, so a claim is atomic everywhere and nothing is
ever synced. The scanner reaches each database through a small server-mode
.beads stub on the host; workers never see a stub or the password, which bd
reads from the host's credentials file (BEADS_CREDENTIALS_FILE overrides it).

Every call checks the server is accepting connections first. bd itself would
otherwise try to auto-start a private Dolt server next to the stub -- on
devhost, where dolt is installed, that would silently fork the database.
"""

from __future__ import annotations

import configparser
import json
import os
import shutil
import socket
import subprocess
from pathlib import Path

from . import beads

HOST = os.environ.get("BEADS_SERVER_HOST", "192.168.1.154")
PORT = int(os.environ.get("BEADS_SERVER_PORT", "3307"))
USER = os.environ.get("BEADS_SERVER_USER", "beads")
STUB_ROOT = Path(os.environ.get("BEADS_ROOT", "/home/openhands/.openhands/beads"))

ACTOR = "fleet"
FAILED_LABEL = "fleet:failed"
HUMAN_LABEL = "human"
EXCLUDED_LABELS = (FAILED_LABEL, HUMAN_LABEL)


class Unreachable(RuntimeError):
    """The beads server is not accepting connections."""


def reachable(timeout=3.0):
    try:
        with socket.create_connection((HOST, PORT), timeout=timeout):
            return True
    except OSError:
        return False


def stub_path(database):
    # Not BEADS_ROOT/<owner>-<repo>: those paths hold the pre-server embedded
    # memory databases, which stay put until migrated by hand.
    return STUB_ROOT / f"server-{database}"


def _credentials_path():
    return Path(os.environ.get("BEADS_CREDENTIALS_FILE")
                or Path.home() / ".config" / "beads" / "credentials")


def _password():
    """The server password for init, or None to connect without one.

    bd 1.3.0 reads the credentials file for every command except `bd init
    --server`, which only honours BEADS_DOLT_PASSWORD. A password already in
    the environment wins. Errors never carry the file's contents.
    """
    if "BEADS_DOLT_PASSWORD" in os.environ:
        return os.environ["BEADS_DOLT_PASSWORD"]
    path = _credentials_path()
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read(path)
    except configparser.Error:
        raise RuntimeError(f"cannot parse the beads credentials file {path}") from None
    return parser.get(f"{HOST}:{PORT}", "password", fallback=None)


def _move_port_to_port_file(beads_dir):
    """bd warns on every call while dolt_server_port sits in metadata.json;
    .beads/dolt-server.port is where it now looks first."""
    meta_path = beads_dir / "metadata.json"
    meta = json.loads(meta_path.read_text())
    if "dolt_server_port" not in meta:
        return
    port = meta.pop("dolt_server_port")
    # Port file first: a crash in between leaves a warning, never no port.
    (beads_dir / "dolt-server.port").write_text(f"{port}\n")
    staged = meta_path.with_name(meta_path.name + ".tmp")
    staged.write_text(json.dumps(meta, indent=2) + "\n")
    shutil.copymode(meta_path, staged)
    os.replace(staged, meta_path)


def stub(database):
    """The server-mode workspace for *database*, created on first use."""
    path = stub_path(database)
    if (path / ".beads" / "metadata.json").is_file():
        _move_port_to_port_file(path / ".beads")
        return path
    password = _password()
    env = None if password is None else {**os.environ, "BEADS_DOLT_PASSWORD": password}
    path.mkdir(parents=True, exist_ok=True)
    # A failed init leaves a half-made .beads that later calls would trust.
    shutil.rmtree(path / ".beads", ignore_errors=True)
    try:
        subprocess.run(
            [beads.BD_BIN, "init", "--server", "--external", "--server-host", HOST,
             "--server-port", str(PORT), "--server-user", USER, "--prefix", database,
             "--database", database, "--non-interactive", "--skip-hooks", "--skip-agents",
             "--quiet"],
            cwd=path, env=env, capture_output=True, text=True, check=True,
            timeout=beads.TIMEOUT_SECONDS)
        _move_port_to_port_file(path / ".beads")
        subprocess.run([beads.BD_BIN, "-C", str(path), "config", "set", "dolt.auto-start", "false"],
                       capture_output=True, text=True, check=True, timeout=beads.TIMEOUT_SECONDS)
    except BaseException:
        shutil.rmtree(path / ".beads", ignore_errors=True)
        raise
    return path


def run(database, args, *, actor=None, stdin=None):
    """Invoke bd against *database* on the server and return stdout."""
    if not reachable():
        raise Unreachable(f"beads server {HOST}:{PORT} is unreachable")
    command = [beads.BD_BIN, "-C", str(stub(database))]
    if actor:
        command += ["--actor", actor]
    command += args
    return subprocess.run(command, capture_output=True, text=True, check=True,
                          timeout=beads.TIMEOUT_SECONDS, input=stdin).stdout


def run_json(database, args, *, actor=None):
    out = run(database, args + ["--json"], actor=actor).strip()
    return json.loads(out) if out else []


def claim(database):
    """Atomically claim the first ready bead for the fleet, or None.

    `--claim` refuses `--assignee`; the claimant is the actor. Epics are
    containers, never a unit of work, so they are never claimed.
    """
    return beads._first(run_json(
        database, ["ready", "--claim", "--exclude-label", ",".join(EXCLUDED_LABELS),
                   "--exclude-type", "epic"],
        actor=ACTOR))


def status(database, bead_id):
    return (beads._first(run_json(database, ["show", bead_id])) or {}).get("status")


def note(database, bead_id, text):
    # stdin, so text that starts with "-" is never parsed as a flag.
    run(database, ["note", bead_id, "--stdin"], actor=ACTOR, stdin=text)


def close(database, bead_id, reason):
    """Close *bead_id*; a bead someone already closed counts as closed."""
    try:
        run(database, ["close", bead_id, "--reason", reason], actor=ACTOR)
    except subprocess.CalledProcessError:
        if status(database, bead_id) != "closed":
            raise


def release(database, bead_id, reason):
    """Hand the fleet's claim back. False when the fleet no longer holds it:
    a compare-and-swap, so another worker's live claim is never cleared."""
    try:
        run(database, ["unclaim", bead_id, "--if-assignee", ACTOR, "--reason", reason], actor=ACTOR)
    except subprocess.CalledProcessError:
        return False
    return True


def heartbeat(database, bead_id):
    """Refresh the fleet's lease on *bead_id*. False when the fleet no longer
    holds it (handed back, reclaimed or closed) or bd refused.

    bd 1.3.0 leases last a fixed 5 minutes and nothing renews them but this.
    An expired lease alone changes nothing; it only lets `bd reclaim` revert
    the claim, and a heartbeat before that revives it (vap-ek2).
    """
    try:
        run(database, ["heartbeat", bead_id], actor=ACTOR)
    except subprocess.CalledProcessError:
        return False
    return True


def add_labels(database, bead_id, labels):
    run(database, ["label", "add", bead_id, ",".join(labels)], actor=ACTOR)


def remove_labels(database, bead_id, labels):
    args = ["update", bead_id]
    for label in labels:
        args += ["--remove-label", label]
    run(database, args, actor=ACTOR)


def remember(database, key, text):
    run(database, ["remember", "--key", key, "--", text], actor=ACTOR)


def memories(database):
    return run(database, ["memories"]).strip()
