"""Mirror messenger plans into a messenger-owned bd workspace, separate from the scanner's."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path


class BeadsMirror:
    def __init__(self, db_dir, bd_bin="bd", timeout=60):
        self.db_dir, self.bd_bin, self.timeout = Path(db_dir), bd_bin, timeout

    def _run(self, *args, _cwd=None):
        cmd = [self.bd_bin]
        if _cwd is None:
            cmd += ["-C", str(self.db_dir)]
        done = subprocess.run(cmd + list(args), capture_output=True,
                              text=True, timeout=self.timeout, check=False, cwd=_cwd)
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
                           capture_output=True, text=True, timeout=self.timeout, check=True)
        self._run("init", "--prefix", "msg", "--non-interactive", "--init-if-missing",
                  "--stealth", _cwd=str(self.db_dir))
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
        matches = json.loads(self._run("list", "--all", "--limit", "0", "--json") or "[]")
        for issue in matches:
            if issue.get("external_ref") == ref and issue.get("issue_type") == "epic":
                return issue["id"]
        return self._created(self._run("create", title[:120], "-t", "epic", "--external-ref",
                                       ref, "--json"))

    def create_child(self, title, description, parent_id, after_id):
        new = self._created(self._run("create", title[:120], "-d", description, "--parent", parent_id,
                                      "--json"))
        if after_id:
            self._run("dep", "add", new, after_id)
        return new

    def create_piece(self, title, description, parent_id, depends_on_ids):
        """A child bead for one team piece, blocked by the beads of the pieces it waits for."""
        bead = self.create_child(title, description, parent_id, None)
        for other in depends_on_ids:
            self._run("dep", "add", bead, other)
        return bead

    def close(self, bead_id, reason):
        self._run("close", bead_id, "--reason", reason[:300])
