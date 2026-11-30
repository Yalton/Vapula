"""Mirror Vapula plans into a Vapula-owned bd workspace, separate from the scanner's."""

from __future__ import annotations

import json
import signal
import subprocess
import time
from pathlib import Path


class BeadsMirror:
    # Every bd call opens the embedded Dolt store and replays its journal, so it is bound by disk latency, not
    # CPU. a controller host's disk is a virtual HDD that is often busy with worker builds: there a list takes 2-5 s and a
    # create 3-17 s (vap-eext), against about 0.7 s and 1.3 s on tmpfs. The timeouts only catch a bd that is
    # truly stuck. Writes get the most room, because a killed create has often already landed, and a retry
    # then creates a duplicate bead (create_child has no external ref to find the first one by).
    # A first-time bd init builds the store, so it gets init_timeout; a repeat init on an existing store is a read.
    #
    # Finding a bead by external ref needs a full list (bd 1.2 has no list --external-ref), so the issues are
    # cached for a batch of creates (vap-7wp9). A cached miss is trusted, so the cache must hold every bead with
    # a ref: this mirror adds each bead it creates, drops the cache when a create fails (it may have landed
    # anyway), and ensure() and cache_ttl bound how long a write from another process can go unseen.
    def __init__(self, db_dir, bd_bin="bd", timeout=30, write_timeout=60, init_timeout=60, cache_ttl=60,
                 clock=time.monotonic):
        self.db_dir, self.bd_bin = Path(db_dir), bd_bin
        self.timeout, self.write_timeout, self.init_timeout = timeout, write_timeout, init_timeout
        self.cache_ttl, self.clock = cache_ttl, clock
        self._cache, self._cached_at = None, 0.0

    def _write(self, *args, _input=None):
        """Run a bd command that changes the workspace: create, dep add, close, note, label."""
        return self._run(*args, _timeout=self.write_timeout, _input=_input)

    def _run(self, *args, _cwd=None, _timeout=None, _input=None):
        cmd = [self.bd_bin]
        if _cwd is None:
            cmd += ["-C", str(self.db_dir)]
        done = subprocess.run(cmd + list(args), capture_output=True, input=_input,
                              text=True, timeout=_timeout or self.timeout, check=False, cwd=_cwd)
        if done.returncode < 0:
            # Killed from outside, e.g. by earlyoom under memory pressure; a create may have landed anyway.
            try:
                name = signal.Signals(-done.returncode).name
            except ValueError:
                name = f"signal {-done.returncode}"
            raise RuntimeError(f"bd {args[0]} was killed by {name}: "
                               f"{(done.stderr or done.stdout)[-300:]}")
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
        self._cache = None  # A new batch starts from what the workspace holds now.
        self.db_dir.mkdir(parents=True, exist_ok=True)
        # bd discovers workspaces through Git. An ancestor can have a different
        # workspace, so establish a boundary at the Vapula-owned directory.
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
        for issue in self._issues():
            if issue.get("external_ref") == ref and issue.get("issue_type") == "epic":
                return issue["id"]
        return self._create_with_ref(ref, "epic", title[:120], "-t", "epic")

    def _issues(self):
        if self._cache is None or self.clock() - self._cached_at >= self.cache_ttl:
            self._list()
        return self._cache

    def _list(self):
        self._cache, self._cached_at = None, self.clock()
        self._cache = json.loads(self._run("list", "--all", "--limit", "0", "--json") or "[]")
        return self._cache

    def missing_links(self, wanted):
        """Of the wanted links {bead: [bead it depends on, ...]}, those bd lacks, read from one fresh listing.

        bd list --json rows carry each issue's own dependencies (bd 1.3), so this needs no dep list per bead.
        The listing also refreshes the cache for the creates that follow. A link is reported only when both
        beads exist. A row that counts dependencies without listing them cannot be checked, so it is trusted."""
        issues = self._list()
        known = {issue.get("id") for issue in issues}
        have = {issue["id"]: {dep.get("depends_on_id") for dep in issue.get("dependencies") or ()}
                for issue in issues if issue.get("id") and ("dependencies" in issue
                                                             or not issue.get("dependency_count"))}
        missing = {}
        for bead, deps in wanted.items():
            gaps = [d for d in deps if bead in have and d in known and d != bead and d not in have[bead]]
            if gaps:
                missing[bead] = gaps
        return missing

    def _create_with_ref(self, ref, issue_type, *args):
        """bd create with an external ref, recorded in the cache so the batch finds it without a list."""
        try:
            new = self._created(self._write("create", *args, "--external-ref", ref, "--json"))
        except Exception:
            self._cache = None  # The create may have landed; only a fresh list can tell.
            raise
        if self._cache is not None:
            self._cache.append({"id": new, "external_ref": ref, "issue_type": issue_type})
        return new

    def _by_ref(self, ref):
        return next((issue["id"] for issue in self._issues() if issue.get("external_ref") == ref), None)

    def create_epic(self, title, description, parent_id, thread_id, epic_id):
        ref = f"messenger-{thread_id}-{epic_id}"
        found = self._by_ref(ref)
        return found or self._create_with_ref(ref, "epic", title[:120], "-t", "epic", "-d", description,
                                              "--parent", parent_id)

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
                bead = self._create_with_ref(external_ref, "task", title[:120], "-d", description,
                                             "--parent", parent_id)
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

    def _show(self, bead_id):
        data = json.loads(self._run("show", bead_id, "--json") or "[]")
        issue = data[0] if isinstance(data, list) and data else data
        return issue if isinstance(issue, dict) else {}

    def close(self, bead_id, reason):
        if self._show(bead_id).get("status") == "closed":
            return
        self._write("close", bead_id, "--reason", reason[:300])

    def hand_to_owner(self, bead_id, text, label="human"):
        """Note *text* on an open bead and label it for the owner, as the scanner does a server bead.

        The label is added last and marks the hand-off as done, so a replay after a restart adds
        nothing; a crash between the two writes repeats the note once, never loses it. The text goes
        on stdin, so one that starts with "-" is never parsed as a flag."""
        if label in (self._show(bead_id).get("labels") or ()):
            return
        self._write("note", bead_id, "--stdin", _input=text)
        self._write("label", "add", bead_id, label)
