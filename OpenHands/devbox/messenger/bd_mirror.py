"""Mirror messenger plans into a messenger-owned bd workspace, separate from the scanner's."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path


class BeadsMirror:
    # Every bd call opens the embedded Dolt store and replays its journal, so it is bound by disk latency, not
    # CPU. devhost's disk is a virtual HDD that is often busy with worker builds: there a list takes 2-5 s and a
    # create 3-17 s (vap-eext), against about 0.7 s and 1.3 s on tmpfs. The timeouts only catch a bd that is
    # truly stuck. Writes get the most room, because a killed create has often already landed, and a retry
    # then creates a duplicate bead (create_child has no external ref to find the first one by).
    # A first-time bd init builds the store, so it gets init_timeout; a repeat init on an existing store is a read.
    def __init__(self, db_dir, bd_bin="bd", timeout=30, write_timeout=60, init_timeout=60):
        self.db_dir, self.bd_bin = Path(db_dir), bd_bin
        self.timeout, self.write_timeout, self.init_timeout = timeout, write_timeout, init_timeout

    def _write(self, *args):
        """Run a bd command that changes the workspace: create, dep add, close."""
        return self._run(*args, _timeout=self.write_timeout)

    def _run(self, *args, _cwd=None, _timeout=None):
        cmd = [self.bd_bin]
        if _cwd is None:
            cmd += ["-C", str(self.db_dir)]
        done = subprocess.run(cmd + list(args), capture_output=True,
                              text=True, timeout=_timeout or self.timeout, check=False, cwd=_cwd)
        if done.returncode:
            raise RuntimeError(f"bd {args[0]} failed: {(done.stderr or done.stdout)[-300:]}")
        return done.stdout

    def _created(self, out):
        data = json.loads(out.strip() or "{}")
        data = data[0] if isinstance(data, list) and data else data
        if not isinstance(data, dict) or not data.get("id"):
            raise RuntimeError("bd create returned no id")
        return data["id"]

    def ensure(self):
        self.db_dir.mkdir(parents=True, exist_ok=True)
        # bd discovers workspaces through Git. An ancestor can have a different
        # workspace, so establish a boundary at the Messenger-owned directory.
        if not (self.db_dir / ".git").exists():
            subprocess.run(["git", "init", "-q", str(self.db_dir)],
                           capture_output=True, text=True, timeout=self.init_timeout, check=True)
        self._run("init", "--prefix", "msg", "--non-interactive", "--init-if-missing",
                  "--stealth", _cwd=str(self.db_dir),
                  _timeout=self.timeout if (self.db_dir / ".beads").exists() else self.init_timeout)
        location = json.loads(self._run("where", "--json"))["path"]
        expected = (self.db_dir / ".beads").resolve()
        if Path(location).resolve() != expected:
            raise RuntimeError(f"bd workspace resolved to {location}, expected {expected}")

    def create_parent(self, title, thread_id):
        ref = f"messenger-{thread_id}"
        # The external ref survives a controller crash between bd create and
        # recording the plan. Follow-up series reuse the same parent.
        # bd 1.2 does not support list --external-ref. Fetch all, then require
        # an exact match so similarly named threads never share an epic.
        matches = self._issues()
        for issue in matches:
            if issue.get("external_ref") == ref and issue.get("issue_type") == "epic":
                return issue["id"]
        return self._created(self._write("create", title[:120], "-t", "epic", "--external-ref",
                                       ref, "--json"))

    def _issues(self):
        return json.loads(self._run("list", "--all", "--limit", "0", "--json") or "[]")

    def _by_ref(self, ref):
        return next((issue["id"] for issue in self._issues() if issue.get("external_ref") == ref), None)

    def create_epic(self, title, description, parent_id, thread_id, epic_id):
        ref = f"messenger-{thread_id}-{epic_id}"
        found = self._by_ref(ref)
        return found or self._created(self._write("create", title[:120], "-t", "epic", "-d", description,
                                          "--parent", parent_id, "--external-ref", ref, "--json"))

    def create_child(self, title, description, parent_id, after_id):
        new = self._created(self._write("create", title[:120], "-d", description, "--parent", parent_id,
                                      "--json"))
        if after_id:
            self._write("dep", "add", new, after_id)
        return new

    def create_piece(self, title, description, parent_id, depends_on_ids, external_ref=None):
        """A child bead for one team piece, blocked by the beads of the pieces it waits for."""
        bead = self._by_ref(external_ref) if external_ref else None
        if bead is None:
            if external_ref:
                bead = self._created(self._write("create", title[:120], "-d", description, "--parent", parent_id,
                                               "--external-ref", external_ref, "--json"))
            else:
                bead = self.create_child(title, description, parent_id, None)
        self.depend(bead, depends_on_ids)
        return bead

    def depend(self, bead, depends_on_ids):
        for other in depends_on_ids:
            if bead != other:
                try:
                    self._write("dep", "add", bead, other)
                except RuntimeError:
                    existing = json.loads(self._run("dep", "list", bead, "--json") or "[]")
                    if not any(item.get("id") == other for item in existing):
                        raise

    def close(self, bead_id, reason):
        data = json.loads(self._run("show", bead_id, "--json") or "[]")
        issue = data[0] if isinstance(data, list) and data else data
        if isinstance(issue, dict) and issue.get("status") == "closed":
            return
        self._write("close", bead_id, "--reason", reason[:300])
