"""Local, supervised write runner for strict OpenCode Beads handoff."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

from fleet import isolation, server_beads


# PID 1 in a private Docker PID namespace adopts orphaned grandchildren. A
# shell returning is not completion: wait until every adopted process exits.
SUPERVISOR = """import os,subprocess,sys
p=subprocess.Popen(sys.argv[1:])
code=p.wait()
while True:
 try:
  _,status=os.waitpid(-1,0)
 except InterruptedError:
  continue
 except ChildProcessError:
  break
 if (not os.WIFEXITED(status) or os.WEXITSTATUS(status)!=0) and code==0:
  code=1
sys.exit(code)
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS handoff_gates (
  id TEXT PRIMARY KEY, database_name TEXT NOT NULL, bead_id TEXT NOT NULL,
  sender TEXT NOT NULL, receiver TEXT NOT NULL, workspace TEXT NOT NULL UNIQUE,
  image_id TEXT NOT NULL, state TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS handoff_writes (
  gate_id TEXT NOT NULL REFERENCES handoff_gates(id), client_ref TEXT NOT NULL,
  container_name TEXT NOT NULL UNIQUE, container_id TEXT NOT NULL DEFAULT '',
  command_json TEXT NOT NULL, state TEXT NOT NULL, created_at REAL NOT NULL,
  PRIMARY KEY (gate_id, client_ref));
CREATE TABLE IF NOT EXISTS handoff_sessions (
  gate_id TEXT PRIMARY KEY REFERENCES handoff_gates(id),
  session_id TEXT NOT NULL UNIQUE);
"""


class RunnerError(RuntimeError):
    """The runner cannot establish a safe checkpoint."""


def _docker(*args, check=True):
    result = subprocess.run([isolation.DOCKER, *args], capture_output=True, text=True,
                            timeout=30, check=False)
    if check and result.returncode:
        raise RunnerError(f"Docker {args[0]} failed: {result.stderr.strip()[:200]}")
    return result


class HandoffRunner:
    # Seconds a ledger connection waits for another writer's lock. Nothing slow
    # (bd, Docker) runs while the lock is held, so this is never reached in
    # normal operation; the broker answers 503 if it is.
    BUSY_TIMEOUT = 30

    def __init__(self, ledger: str | Path):
        self.path = Path(ledger).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._db()) as db:
            db.executescript(SCHEMA)

    def _db(self):
        db = sqlite3.connect(self.path, timeout=self.BUSY_TIMEOUT)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        if db.execute("PRAGMA synchronous").fetchone()[0] != 2:
            raise RunnerError("durable runner ledger unavailable")
        return db

    def register(self, gate_id, database, bead_id, sender, receiver, workspace, image, *, held=False):
        root = Path(workspace).resolve(strict=True)
        if not root.is_dir() or self.path.is_relative_to(root) or sender == receiver:
            raise RunnerError("invalid isolated runner workspace or actors")
        rows = server_beads.run_existing_json(database, ["show", bead_id])
        row = rows[0] if isinstance(rows, list) and len(rows) == 1 else None
        if not isinstance(row, dict) or row.get("id") != bead_id or row.get("status") != "in_progress" or row.get("assignee") != sender:
            raise RunnerError("sender does not hold the origin Bead")
        image_id = _docker("image", "inspect", "--format", "{{.Id}}", image).stdout.strip()
        if not image_id.startswith("sha256:"):
            raise RunnerError("Docker image has no immutable ID")
        with closing(self._db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for (existing,) in db.execute("SELECT workspace FROM handoff_gates"):
                old = Path(existing)
                if root == old or root.is_relative_to(old) or old.is_relative_to(root):
                    raise RunnerError("runner workspace overlaps an existing gate")
            state = "held" if held else "open"
            db.execute("INSERT INTO handoff_gates VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (gate_id, database, bead_id, sender, receiver, str(root), image_id, state, time.time()))
        return {"gateId": gate_id, "state": state}

    def activate(self, gate_id):
        """Release a prepared recipient only after the host verifies current ownership."""
        with closing(self._db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            gate = self._gate(db, gate_id)
            if gate["state"] not in ("held", "open"):
                raise RunnerError("recipient gate cannot be opened")
            if not db.execute("SELECT 1 FROM handoff_sessions WHERE gate_id = ?", (gate_id,)).fetchone():
                raise RunnerError("recipient OpenCode session is not bound")
            db.execute("UPDATE handoff_gates SET state = 'open' WHERE id = ? AND state = 'held'", (gate_id,))

    def hold(self, gate_id):
        """Temporarily deny new writes while verification is unavailable."""
        with closing(self._db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            gate = self._gate(db, gate_id)
            if gate["state"] not in ("open", "held"):
                raise RunnerError("fenced gate cannot be held")
            db.execute("UPDATE handoff_gates SET state = 'held' WHERE id = ? AND state = 'open'",
                       (gate_id,))

    def _gate(self, db, gate_id):
        row = db.execute("SELECT * FROM handoff_gates WHERE id = ?", (gate_id,)).fetchone()
        if row is None:
            raise RunnerError("runner gate not found")
        return dict(row)

    def gate(self, gate_id):
        """Read the host-owned gate identity without accepting client metadata."""
        with closing(self._db()) as db:
            return self._gate(db, gate_id)

    def session(self, gate_id):
        with closing(self._db()) as db:
            row = db.execute("SELECT session_id FROM handoff_sessions WHERE gate_id = ?", (gate_id,)).fetchone()
        return row[0] if row else None

    def bind_session(self, gate_id, session_id):
        """Bind a host-verified OpenCode session to this durable gate once."""
        if not isinstance(session_id, str) or not session_id.startswith("ses_") or len(session_id) > 128:
            raise RunnerError("invalid OpenCode session")
        with closing(self._db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if self._gate(db, gate_id)["state"] not in ("open", "held"):
                raise RunnerError("cannot bind OpenCode session after fence")
            old = db.execute("SELECT session_id FROM handoff_sessions WHERE gate_id = ?", (gate_id,)).fetchone()
            if old:
                if old[0] != session_id:
                    raise RunnerError("gate is bound to another OpenCode session")
            else:
                db.execute("INSERT INTO handoff_sessions VALUES (?, ?)", (gate_id, session_id))
        return {"gateId": gate_id, "sessionId": session_id}

    def require_session(self, gate_id, session_id):
        with closing(self._db()) as db:
            row = db.execute("SELECT session_id FROM handoff_sessions WHERE gate_id = ?", (gate_id,)).fetchone()
        if row is None or row[0] != session_id:
            raise RunnerError("OpenCode session is not bound to this gate")

    def require_open_workspace(self, gate_id, workspace):
        root = Path(workspace).resolve(strict=True)
        with closing(self._db()) as db:
            gate = self._gate(db, gate_id)
            if gate["state"] not in ("open", "held") or gate["workspace"] != str(root):
                raise RunnerError("OpenCode workspace does not match an available runner gate")
            if db.execute("SELECT 1 FROM handoff_sessions WHERE gate_id = ?", (gate_id,)).fetchone():
                raise RunnerError("gate already has an OpenCode session")

    @staticmethod
    def _existing_write(db, gate_id, client_ref, command):
        old = db.execute("SELECT * FROM handoff_writes WHERE gate_id = ? AND client_ref = ?",
                         (gate_id, client_ref)).fetchone()
        if old is None:
            return None
        if json.loads(old["command_json"]) != command:
            raise RunnerError("clientRef already used for another command")
        return {"clientRef": client_ref, "state": old["state"], "created": False}

    @staticmethod
    def _verify_origin(gate):
        try:
            rows = server_beads.run_existing_json(gate["database_name"], ["show", gate["bead_id"]])
        except Exception as exc:
            raise RunnerError("origin Bead cannot be verified for write") from exc
        bead = rows[0] if isinstance(rows, list) and len(rows) == 1 else None
        dependencies = bead.get("dependencies", []) if isinstance(bead, dict) else None
        if (not isinstance(bead, dict) or bead.get("id") != gate["bead_id"] or
                bead.get("status") != "in_progress" or bead.get("assignee") != gate["sender"] or
                not isinstance(dependencies, list) or any(
                    not isinstance(dep, dict) or
                    (dep.get("dependency_type") == "blocks" and dep.get("status") != "closed")
                    for dep in dependencies)):
            raise RunnerError("origin Bead is not ready for this writer")

    def admit(self, gate_id, client_ref, command):
        if (not isinstance(command, list) or not command or
                any(not isinstance(part, str) or not part for part in command)):
            raise RunnerError("command must be a nonempty argv list")
        if not client_ref or len(client_ref) > 128:
            raise RunnerError("invalid clientRef")
        # bd may take FLEET_BD_TIMEOUT (60 s), longer than another writer's
        # 30 s wait for the ledger lock, so the Bead is verified before the
        # lock is taken. Only the ledger state is rechecked under it: the gate
        # identity (database, Bead, sender) never changes after register, and
        # holding the SQLite lock never fenced the Bead in Dolt anyway.
        with closing(self._db()) as db:
            gate = self._gate(db, gate_id)
            existing = self._existing_write(db, gate_id, client_ref, command)
        if existing:
            return existing
        if gate["state"] != "open":
            raise RunnerError("runner is fenced; new writes refused")
        self._verify_origin(gate)
        with closing(self._db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            # A retry with this clientRef may have reserved while bd ran, and
            # checkpoint or hold may have closed the gate: decide again here,
            # atomically with the insert.
            gate = self._gate(db, gate_id)
            existing = self._existing_write(db, gate_id, client_ref, command)
            if existing:
                return existing
            if gate["state"] != "open":
                raise RunnerError("runner is fenced; new writes refused")
            name = "vapula-handoff-" + secrets.token_hex(16)
            db.execute("INSERT INTO handoff_writes (gate_id, client_ref, container_name, command_json, "
                       "state, created_at) VALUES (?, ?, ?, ?, 'reserved', ?)",
                       (gate_id, client_ref, name, json.dumps(command), time.time()))
        # The reservation is durable first. A crash before start leaves a
        # blocker, never an untracked writer. No automatic start retry exists.
        created = _docker(
            "create", "--name", name, "--network", "none", "--read-only",
            "--user", f"{os.getuid()}:{os.getgid()}", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--pids-limit", "128",
            "--memory", "512m", "--tmpfs", "/tmp:rw,nosuid,nodev,mode=1777",
            "--mount", f"type=bind,src={gate['workspace']},dst=/workspace,bind-recursive=disabled",
            "--workdir", "/workspace", "--label", f"vapula.gate={gate_id}",
            "--label", f"vapula.client_ref={client_ref}", "--entrypoint", "python3",
            gate["image_id"], "-c", SUPERVISOR, *command).stdout.strip()
        info = self._inspect(created)
        self._verify_identity(info, gate_id, client_ref, created)
        with closing(self._db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute("UPDATE handoff_writes SET container_id = ?, state = 'created' "
                                 "WHERE gate_id = ? AND client_ref = ? AND state = 'reserved'",
                                 (created, gate_id, client_ref))
            if changed.rowcount != 1:
                raise RunnerError("write reservation changed during Docker create")
        with closing(self._db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute("UPDATE handoff_writes SET state = 'start_issued' "
                                 "WHERE gate_id = ? AND client_ref = ? AND state = 'created'",
                                 (gate_id, client_ref))
            if changed.rowcount != 1:
                raise RunnerError("write start reservation changed")
        _docker("start", created)
        return {"clientRef": client_ref, "state": "start_issued", "created": True}

    def result(self, gate_id, client_ref):
        """Inspect one command without fencing the gate or mistaking an outage for completion."""
        with closing(self._db()) as db:
            self._gate(db, gate_id)
            row = db.execute("SELECT * FROM handoff_writes WHERE gate_id = ? AND client_ref = ?",
                             (gate_id, client_ref)).fetchone()
        if row is None:
            raise RunnerError("runner command not found")
        if not row["container_id"] or row["state"] in ("reserved", "created"):
            return {"clientRef": client_ref, "state": "uncertain"}
        if row["state"] == "removed":
            return {"clientRef": client_ref, "state": "removed"}
        info = self._inspect(row["container_id"])
        self._verify_identity(info, gate_id, client_ref, row["container_id"])
        state = info["State"]
        if state.get("Status") != "exited":
            return {"clientRef": client_ref, "state": "running"}
        logs = _docker("logs", "--tail", "200", row["container_id"])
        return {"clientRef": client_ref, "state": "exited", "exitCode": state["ExitCode"],
                "output": (logs.stdout + logs.stderr)[-65536:]}

    @staticmethod
    def _inspect(container_id):
        result = _docker("inspect", "--type", "container", container_id, check=False)
        if result.returncode:
            if result.stderr.strip() == f"Error response from daemon: No such container: {container_id}":
                return None
            raise RunnerError(f"Docker inspect failed: {result.stderr.strip()[:200]}")
        rows = json.loads(result.stdout)
        if not isinstance(rows, list) or len(rows) != 1:
            raise RunnerError("invalid Docker inspect result")
        return rows[0]

    @staticmethod
    def _verify_identity(info, gate_id, client_ref, container_id):
        if not isinstance(info, dict):
            raise RunnerError("supervised container is missing")
        if (info.get("Id") != container_id or
                info.get("Config", {}).get("Labels", {}).get("vapula.gate") != gate_id or
                info.get("Config", {}).get("Labels", {}).get("vapula.client_ref") != client_ref or
                info.get("HostConfig", {}).get("RestartPolicy", {}).get("Name") not in ("", "no")):
            raise RunnerError("Docker container identity or restart policy changed")

    def _drain_one(self, gate, row):
        state = row["state"]
        if state in ("reserved", "created") or not row["container_id"]:
            return False
        info = self._inspect(row["container_id"])
        if state == "removed":
            return info is None
        if state == "start_issued":
            self._verify_identity(info, gate["id"], row["client_ref"], row["container_id"])
            observed = info["State"]
            if (observed.get("Status") != "exited" or
                    observed.get("OOMKilled") or info.get("RestartCount") != 0):
                return False
            with closing(self._db()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE handoff_writes SET state = 'verified' WHERE gate_id = ? "
                           "AND client_ref = ? AND state = 'start_issued'",
                           (gate["id"], row["client_ref"]))
        elif state != "verified":
            raise RunnerError("unknown write state")
        if info is not None:
            self._verify_identity(info, gate["id"], row["client_ref"], row["container_id"])
            if info["State"].get("Status") != "exited":
                return False
            _docker("rm", row["container_id"])
        if self._inspect(row["container_id"]) is not None:
            return False
        with closing(self._db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE handoff_writes SET state = 'removed' WHERE gate_id = ? "
                       "AND client_ref = ? AND state = 'verified'",
                       (gate["id"], row["client_ref"]))
        return True

    def checkpoint(self, gate_id):
        with closing(self._db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            gate = self._gate(db, gate_id)
            if gate["state"] in ("open", "held"):
                db.execute("UPDATE handoff_gates SET state = 'fencing' WHERE id = ?", (gate_id,))
                gate["state"] = "fencing"
        if gate["state"] == "drained":
            return {"gateId": gate_id, "state": "drained"}
        with closing(self._db()) as db:
            writes = [dict(row) for row in db.execute("SELECT * FROM handoff_writes WHERE gate_id = ?",
                                                      (gate_id,))]
        if not all(self._drain_one(gate, row) for row in writes):
            return {"gateId": gate_id, "state": "draining"}
        with closing(self._db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            gate = self._gate(db, gate_id)
            unfinished = db.execute("SELECT 1 FROM handoff_writes WHERE gate_id = ? AND state != 'removed'",
                                    (gate_id,)).fetchone()
            if gate["state"] != "fencing" or unfinished:
                raise RunnerError("runner drain changed before checkpoint")
            db.execute("UPDATE handoff_gates SET state = 'drained' WHERE id = ?", (gate_id,))
        return {"gateId": gate_id, "state": "drained"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True, help="durable ledger outside the writable workspace")
    commands = parser.add_subparsers(dest="action", required=True)
    register = commands.add_parser("register")
    for flag in ("id", "database", "bead", "sender", "receiver", "workspace", "image"):
        register.add_argument("--" + flag, required=True)
    admit = commands.add_parser("admit")
    admit.add_argument("--id", required=True)
    admit.add_argument("--client-ref", required=True)
    admit.add_argument("--command-json", required=True)
    bind = commands.add_parser("bind-session")
    bind.add_argument("--id", required=True)
    bind.add_argument("--session", required=True)
    result = commands.add_parser("result")
    result.add_argument("--id", required=True)
    result.add_argument("--client-ref", required=True)
    checkpoint = commands.add_parser("checkpoint")
    checkpoint.add_argument("--id", required=True)
    args = parser.parse_args(argv)
    try:
        runner = HandoffRunner(args.db)
        if args.action == "register":
            result = runner.register(args.id, args.database, args.bead, args.sender, args.receiver,
                                     args.workspace, args.image)
        elif args.action == "admit":
            result = runner.admit(args.id, args.client_ref, json.loads(args.command_json))
        elif args.action == "bind-session":
            result = runner.bind_session(args.id, args.session)
        elif args.action == "result":
            result = runner.result(args.id, args.client_ref)
        else:
            result = runner.checkpoint(args.id)
        print(json.dumps(result, sort_keys=True))
    except (RunnerError, ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        parser.exit(1, f"handoff runner: {exc}\n")


if __name__ == "__main__":
    main()
