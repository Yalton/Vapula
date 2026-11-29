"""Host-owned local OpenCode handoff. External sessions cannot create bindings."""

from __future__ import annotations

import asyncio
import fcntl
import httpx
import json
import os
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote

from fleet.opencode_docker import OpenCodeDockerWorker
from fleet import beads, recovery, server_beads
from vapula import handoff_opencode
from vapula.handoff_runner import HandoffRunner, RunnerError, _docker


class HandoffFailure(RuntimeError):
    pass


# sun_path holds 108 bytes on Linux, one of them the terminating NUL.
MAX_SOCKET_PATH = 107


class LocalHandoff:
    """One host coordinator. Its file lock excludes another process during side effects."""

    def __init__(self, store, runner: HandoffRunner, state_root, *, image, writer_image,
                 plugin_dir, model_config, network="bridge", clock=time.time):
        self.store, self.runner = store, runner
        self.root = Path(state_root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self._sync_dir(self.root)
        self._sync_dir(self.root.parent)
        self.image, self.writer_image = image, writer_image
        self.plugin = Path(plugin_dir).resolve(strict=True)
        self.model_config, self.network, self.clock = model_config, network, clock
        self.app = None
        self._brokers = {}  # runner gate id -> the broker process this controller started

    def close(self):
        for gate_id in list(self._brokers):
            self._stop_broker(gate_id)

    def _stop_broker(self, gate_id):
        broker = self._brokers.pop(gate_id, None)
        if broker is not None and broker.poll() is None:
            broker.terminate()
            broker.wait(timeout=10)

    def bind_sender(self, session_id, gate_id, opencode_session, *, source_branch="", starting_sha=""):
        """Called by the trusted host after start_sender, never by a public API."""
        if self.app is None:
            raise HandoffFailure("handoff service is not attached to the API")
        session = next((row for row in self.store.coordination_live(at=self.clock())
                        if row["id"] == session_id), None)
        if session is None:
            raise HandoffFailure("sender coordination session is not live")
        principal = self.app.cfg.coordination.principal(session["principal_id"])
        if (principal is None or not principal.allows("delegate:offer") or not principal.beads_actor
                or not principal.may_use_repo(session["repo"]) or
                principal.token_sha256 != session["credential_hash"]):
            raise HandoffFailure("sender principal is not authorized")
        gate = self.runner.gate(gate_id)
        self.runner.require_session(gate_id, opencode_session)
        database, row, error = self.app._coord_delegation_source(session["repo"], gate["bead_id"])
        if (error or gate["state"] != "open" or gate["sender"] != principal.beads_actor or
                gate["database_name"] != database or row.get("assignee") != principal.beads_actor or
                row.get("status") != "in_progress"):
            raise HandoffFailure("sender gate does not match the live origin claim")
        self.store.coordination_handoff_bind(
            session, bead_id=gate["bead_id"], database=database, gate_id=gate_id,
            opencode_session=opencode_session, workspace=gate["workspace"],
            source_branch=source_branch, starting_sha=starting_sha, clock=self.clock)

    def request_publication(self, row):
        """Fence a finished receiver on the next tick, then publish from the origin repo."""
        binding = self.store.coordination_handoff_sender(row["sender_session"])
        if not binding or not binding["source_branch"] or not binding["starting_sha"]:
            raise HandoffFailure("sender has no trusted origin branch and starting commit")
        if not self._recipient_session_live(row) or not self.app.can_write(row["repo"]):
            raise HandoffFailure("recipient or origin repository is unavailable")
        if not self.store.coordination_handoff_receiver(row["id"]):
            raise HandoffFailure("recipient worker is unavailable")
        return self.store.coordination_handoff_publication_request(
            row["id"], source_branch=binding["source_branch"],
            starting_sha=binding["starting_sha"], clock=self.clock)

    def supports(self, row):
        binding = self.store.coordination_handoff_sender(row["sender_session"])
        if not binding or any((binding["repo"] != row["repo"], binding["bead_id"] != row["bead_id"],
                               binding["principal_id"] != row["sender_principal"])):
            return False
        try:
            gate = self.runner.gate(binding["gate_id"])
            self.runner.require_session(binding["gate_id"], binding["opencode_session"])
        except (RunnerError, OSError):
            return False
        return (gate["database_name"] == binding["database_name"] and
                gate["workspace"] == binding["workspace"] and gate["sender"] == row["sender_actor"] and
                gate["receiver"] == row["receiver_actor"] and gate["bead_id"] == row["bead_id"])

    def _source(self, row):
        database, bead, error = self.app._coord_delegation_source(row["repo"], row["bead_id"])
        if error:
            raise HandoffFailure("origin Beads cannot be verified")
        binding = self.store.coordination_handoff_sender(row["sender_session"])
        if not binding or binding["database_name"] != database or not self.supports(row):
            raise HandoffFailure("trusted sender binding changed")
        return database, bead, binding

    @staticmethod
    def _ready(bead, owner):
        if bead.get("status") != "in_progress" or bead.get("assignee") != owner:
            return False
        dependencies = bead.get("dependencies", [])
        return isinstance(dependencies, list) and all(
            isinstance(dep, dict) and (dep.get("dependency_type") != "blocks" or
                                       dep.get("status") == "closed") for dep in dependencies)

    def _workspace(self, row, binding):
        target = self.root / row["id"] / "origin"
        source = Path(binding["workspace"]).resolve(strict=True)
        if target.is_relative_to(source) or source.is_relative_to(self.root):
            raise HandoffFailure("handoff state overlaps the sender workspace")
        if target.exists():
            if not target.is_dir() or not (target / ".git").exists():
                raise HandoffFailure("prepared origin checkout is invalid")
            # A previous process may have died after rename but before fsync.
            self._sync_dir(target.parent)
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
        self._sync_dir(self.root)
        temp = target.parent / "origin.partial"
        if temp.exists():
            shutil.rmtree(temp)
        if not (source / ".git").is_dir():
            raise HandoffFailure("sender workspace is not an isolated Git checkout")
        shutil.copytree(source, temp, symlinks=True)
        self._sync_tree(temp)
        temp.rename(target)
        self._sync_dir(target.parent)
        return target

    @staticmethod
    def _sync_dir(path):
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _sync_tree(self, root):
        for directory, _, files in os.walk(root, followlinks=False):
            for name in files:
                path = Path(directory) / name
                if not stat.S_ISREG(path.lstat().st_mode):
                    continue
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            self._sync_dir(directory)

    def _recipient_session_live(self, row):
        session = next((item for item in self.store.coordination_live(at=self.clock())
                        if item["id"] == row["receiver_session"]), None)
        principal = self.app.cfg.coordination.principal(row["receiver_principal"])
        return bool(session and principal and session["principal_id"] == row["receiver_principal"]
                and session["credential_hash"] == principal.token_sha256
                and principal.allows("delegate:accept") and principal.beads_actor == row["receiver_actor"]
                and principal.may_use_repo(row["repo"]))

    def _recipient_live(self, row):
        return self._recipient_session_live(row) and bool(self.app.can_write(row["repo"]))

    def _advance(self, row):
        database, bead, binding = self._source(row)
        if row["state"] == "accepted":
            checkpoint = self.runner.checkpoint(binding["gate_id"])
            if checkpoint["state"] != "drained":
                return
            workspace = self._workspace(row, binding)
            self.store.coordination_delegation_stage(row["id"], "accepted", "preparing",
                                                     workspace=str(workspace), clock=self.clock)
            row = self.store.coordination_delegation(row["id"])
        if row["state"] == "preparing":
            if self.runner.checkpoint(binding["gate_id"])["state"] != "drained":
                return
            workspace = self._workspace(row, binding)
            if str(workspace) != row["workspace"] or not self._recipient_live(row):
                raise HandoffFailure("recipient or prepared origin workspace unavailable")
            # An uncertain CAS result is resolved from the origin Bead before retry.
            if self._ready(bead, row["sender_actor"]):
                try:
                    changed = server_beads.guarded_transfer_existing(
                        database, row["bead_id"], row["sender_actor"], row["receiver_actor"])
                except Exception:
                    changed = None
                if changed is False:
                    raise HandoffFailure("origin claim changed before guarded transfer")
                database, bead, _ = self._source(row)
            if not self._ready(bead, row["receiver_actor"]):
                raise HandoffFailure("origin owner or blockers cannot be verified after transfer")
            self.store.coordination_delegation_stage(row["id"], "preparing", "committed", clock=self.clock)
            row = self.store.coordination_delegation(row["id"])
        if row["state"] == "committed":
            if not self._recipient_live(row):
                receipt = self.store.coordination_handoff_receiver(row["id"])
                if receipt and not self._recipient_session_live(row):
                    self.runner.checkpoint(receipt["gate_id"])
                raise HandoffFailure("recipient unavailable before release")
            if not self._ready(bead, row["receiver_actor"]):
                raise HandoffFailure("origin owner or blockers unavailable before release")
            self._launch_recipient(row, database)
            database, current, _ = self._source(row)
            if not self._recipient_live(row):
                receipt = self.store.coordination_handoff_receiver(row["id"])
                if receipt and not self._recipient_session_live(row):
                    self.runner.checkpoint(receipt["gate_id"])
                raise HandoffFailure("recipient changed during worker startup")
            if not self._ready(current, row["receiver_actor"]):
                raise HandoffFailure("origin owner or blockers changed during worker startup")
            self.runner.activate("recipient-" + row["id"])
            self.store.coordination_delegation_stage(row["id"], "committed", "released", clock=self.clock)

    def tick(self):
        """Advance recoverable handoffs once; unresolved evidence keeps both writers fenced."""
        with (self.root / "coordinator.lock").open("a+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            for row in self.store.coordination_delegations_pending():
                try:
                    self._advance(row)
                except Exception as exc:
                    # Keep accepted/preparing/committed active for later evidence-based recovery.
                    current = self.store.coordination_delegation(row["id"])
                    if current["state"] not in ("accepted", "preparing", "committed"):
                        continue
                    self.store.coordination_delegation_stage(
                        row["id"], current["state"], current["state"], error_code="HANDOFF_UNCERTAIN",
                        error_detail=f"{type(exc).__name__}: {exc}", clock=self.clock)
            for row in self.store.coordination_delegations_released():
                try:
                    self._recover_released_broker(row)
                except Exception:
                    # A missing broker denies writes; another tick can recover it.
                    pass
            for receipt in self.store.coordination_handoff_receivers_finished():
                try:
                    self._retire_recipient(receipt)
                except Exception:
                    # Docker may be briefly unavailable; the next tick tries again.
                    pass
            for publication in self.store.coordination_handoff_publications_pending():
                try:
                    self._publish(publication)
                except Exception as exc:
                    # A failed network call or interrupted verification retains
                    # its durable stage and is safe to replay on the next tick.
                    current = self.store.coordination_handoff_publication(publication["delegation_id"])
                    if current is None or current["stage"] in ("passed", "failed"):
                        continue
                    self.store.coordination_handoff_publication_stage(
                        publication["delegation_id"], current["stage"], current["stage"],
                        error_code="PUBLICATION_RETRY", error_detail=f"{type(exc).__name__}: {exc}",
                        clock=self.clock)

    def _publish(self, publication):
        delegation_id = publication["delegation_id"]
        row = self.store.coordination_delegation(delegation_id)
        if row is None or row["state"] != "released":
            raise HandoffFailure("released delegation is unavailable")
        repo, branch, stage = row["repo"], publication["branch"], publication["stage"]
        git = self.app.engine.git
        token = self.app.engine.token
        if not isinstance(token, str) or not token:
            raise HandoffFailure("origin publication credentials are unavailable")
        trusted = self.root / delegation_id / "publication"
        if stage == "requested":
            receipt = self.store.coordination_handoff_receiver(delegation_id)
            if not receipt:
                raise HandoffFailure("recipient worker record is missing")
            checkpoint = self.runner.checkpoint(receipt["gate_id"])
            if checkpoint["state"] != "drained":
                return
            _, bead, _ = self._source(row)
            if not self._ready(bead, row["receiver_actor"]):
                raise HandoffFailure("origin Bead owner or blockers changed before publication")
            remote = git.request(f"/repos/{repo}/branches/" + quote(publication["source_branch"], safe=""))
            remote_sha = (remote.get("commit") or {}).get("id") or (remote.get("commit") or {}).get("sha")
            if remote_sha != publication["base_sha"]:
                raise HandoffFailure("origin branch changed after sender checkout")
            candidate = recovery.import_candidate(
                row["workspace"], trusted, git.clone_url(repo), branch, token=token,
                starting_sha=publication["base_sha"])
            if candidate is None or not candidate.changed:
                self.store.coordination_handoff_publication_stage(
                    delegation_id, stage, "failed", error_code="NO_CHANGE",
                    error_detail="recipient made no publishable changes", clock=self.clock)
                return
            if recovery.publication_rejected(candidate):
                self.store.coordination_handoff_publication_stage(
                    delegation_id, stage, "failed", error_code="CANDIDATE_REJECTED",
                    error_detail=candidate.detail, clock=self.clock)
                return
            settings = git.settings(repo)
            verified = recovery.verify(candidate, settings["verify_command"],
                                       timeout_seconds=settings.get("verify_timeout_seconds"))
            if not verified.passed:
                self.store.coordination_handoff_publication_stage(
                    delegation_id, stage, "failed", error_code="VERIFICATION_FAILED",
                    error_detail=verified.detail, clock=self.clock)
                return
            sha = recovery.commit(candidate, f"Handoff {row['bead_id']} ({delegation_id})")
            # SQLite can retain a committed stage after power loss only if the
            # referenced Git commit and checkout have reached disk first.
            self._sync_tree(trusted)
            self._sync_dir(trusted.parent)
            self.store.coordination_handoff_publication_stage(
                delegation_id, stage, "committed", commit_sha=sha, clock=self.clock)
            publication = self.store.coordination_handoff_publication(delegation_id)
            stage = "committed"
        if stage == "committed":
            self._require_publishable_origin(row, publication)
            if not trusted.is_dir():
                raise HandoffFailure("verified origin publication checkout is missing")
            recovery.push(trusted, branch, token=token, remote_url=git.clone_url(repo),
                          sha=publication["commit_sha"])
            self.store.coordination_handoff_publication_stage(
                delegation_id, stage, "pushed", clock=self.clock)
            stage = "pushed"
        if stage == "pushed":
            self._require_publishable_origin(row, publication)
            # The branch the sender started from, so the pull request carries only this work.
            base = publication["source_branch"]
            pull = git.open_pull(repo, head=branch, base=base, origin_only=True,
                                 title=f"Handoff {row['bead_id']}",
                                 body=f"Delegation {delegation_id} for Bead {row['bead_id']}.\n\n{row['reason']}")
            self.store.coordination_handoff_publication_stage(
                delegation_id, stage, "pr", pr_number=pull["number"],
                pr_url=pull.get("html_url") or "", clock=self.clock)
            publication = self.store.coordination_handoff_publication(delegation_id)
            stage = "pr"
        if stage == "pr":
            pull = git.pull(repo, publication["pr_number"])
            if ((pull.get("head") or {}).get("ref") != branch or
                    (pull.get("head") or {}).get("sha") != publication["commit_sha"] or
                    (pull.get("base") or {}).get("ref") != publication["source_branch"] or
                    ((pull.get("head") or {}).get("repo") or {}).get("full_name", "").casefold()
                    != repo.casefold() or
                    ((pull.get("base") or {}).get("repo") or {}).get("full_name", "").casefold()
                    != repo.casefold()):
                raise HandoffFailure("origin pull request identity changed")
            ci = git.check_state(repo, publication["commit_sha"])
            if ci in ("green", "red"):
                self.store.coordination_handoff_publication_stage(
                    delegation_id, stage, "passed" if ci == "green" else "failed",
                    ci_state=ci, error_code="" if ci == "green" else "CI_FAILED",
                    error_detail="" if ci == "green" else "origin CI failed", clock=self.clock)
            elif ci != publication["ci_state"]:
                self.store.coordination_handoff_publication_stage(
                    delegation_id, stage, stage, ci_state=ci, clock=self.clock)

    def _retire_recipient(self, receipt):
        """Remove a recipient whose publication passed or failed (vap-pgfn).

        A publication is requested once per delegation and fences the recipient's writes for
        good, so a finished one leaves the recipient nothing to do. Its workspace stays."""
        self._stop_broker(receipt["gate_id"])
        removed = _docker("rm", "-f", receipt["container_name"], check=False)
        if removed.returncode and "No such container" not in removed.stderr:
            raise HandoffFailure(f"could not remove {receipt['container_name']}: {removed.stderr.strip()[:200]}")
        self.store.coordination_handoff_receiver_retired(receipt["delegation_id"], clock=self.clock)

    def _require_publishable_origin(self, row, publication):
        _, bead, _ = self._source(row)
        if not self._ready(bead, row["receiver_actor"]):
            raise HandoffFailure("origin Bead owner or blockers changed before publication")
        if not self.app.can_write(row["repo"]):
            raise HandoffFailure("origin repository is no longer writable")
        remote = self.app.engine.git.request(
            f"/repos/{row['repo']}/branches/" + quote(publication["source_branch"], safe=""))
        remote_sha = (remote.get("commit") or {}).get("id") or (remote.get("commit") or {}).get("sha")
        if remote_sha != publication["base_sha"]:
            raise HandoffFailure("origin branch changed after sender checkout")

    def _launch_recipient(self, row, database):
        workspace = Path(row["workspace"]).resolve(strict=True)
        gate_id = "recipient-" + row["id"]
        existing = self.store.coordination_handoff_receiver_reserve(
            row["id"], gate_id=gate_id, container_name="fleet-opencode-recipient-" + row["id"][3:],
            password=secrets.token_urlsafe(32), clock=self.clock)
        try:
            gate = self.runner.gate(gate_id)
        except RunnerError:
            self.runner.register(gate_id, database, row["bead_id"], row["receiver_actor"],
                                 row["sender_actor"], workspace, self.writer_image, held=True)
            gate = self.runner.gate(gate_id)
        if (gate["database_name"] != database or gate["bead_id"] != row["bead_id"] or
                gate["sender"] != row["receiver_actor"] or gate["receiver"] != row["sender_actor"] or
                gate["workspace"] != str(workspace) or gate["state"] not in ("held", "open")):
            raise HandoffFailure("recipient runner gate identity changed")
        broker_dir = self.root / row["id"] / "broker"
        broker_dir.mkdir(mode=0o755, exist_ok=True)
        self._sync_dir(broker_dir.parent)
        broker_dir.chmod(0o755)
        token_file = broker_dir / "token"
        if not token_file.exists():
            fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as stream:
                stream.write(secrets.token_urlsafe(48))
                stream.flush()
                os.fsync(stream.fileno())
        fd = os.open(token_file, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
            token = os.read(fd, 256).decode().strip()
        finally:
            os.close(fd)
        # Covers a process death after token creation but before directory sync.
        self._sync_dir(broker_dir)
        if len(token) < 32:
            raise HandoffFailure("recipient broker token is invalid")
        socket_path = broker_dir / "handoff.sock"
        self._ensure_broker(gate_id, socket_path, token_file)
        worker = self._existing_worker(existing, workspace, broker_dir)
        if worker is None:
            worker, session = asyncio.run(handoff_opencode.start_sender(
                self.runner, gate_id, workspace, self.image, broker_dir, token, self.plugin,
                self.model_config, network=self.network, name=existing["container_name"],
                password=existing["password"]))
        else:
            session = asyncio.run(handoff_opencode.bind_worker(self.runner, gate_id, worker))
        self.store.coordination_handoff_receiver_started(row["id"], session, worker.endpoint)

    def _recover_released_broker(self, row):
        # A publication request is a receiver completion fence. Never reopen
        # its write gate while the controller verifies or publishes the tree.
        if self.store.coordination_handoff_publication(row["id"]):
            return
        receipt = self.store.coordination_handoff_receiver(row["id"])
        if receipt and (receipt["prompt_state"] == "submitting" or
                        (receipt["prompt_state"] == "uncertain" and
                         row["error_code"] != "RECIPIENT_PROMPT_UNCERTAIN")):
            self._prompt_uncertain(row)
            receipt = self.store.coordination_handoff_receiver(row["id"])
        if not receipt or not receipt["opencode_session"] or not receipt["endpoint"]:
            return
        try:
            _, bead, _ = self._source(row)
            live = self._recipient_live(row)
        except Exception:
            # Uncertain source/config evidence is reversible: admission checks
            # the live Bead before every new write and fails closed on outage.
            self.runner.hold(receipt["gate_id"])
            return
        if bead.get("assignee") != row["receiver_actor"] or not self._recipient_session_live(row):
            self.runner.checkpoint(receipt["gate_id"])
            return
        if not live:
            self.runner.hold(receipt["gate_id"])
            return
        if not self._ready(bead, row["receiver_actor"]):
            self.runner.hold(receipt["gate_id"])
            return
        gate = self.runner.gate(receipt["gate_id"])
        if gate["state"] not in ("open", "held") or gate["workspace"] != row["workspace"]:
            return
        self.runner.require_session(receipt["gate_id"], receipt["opencode_session"])
        if gate["state"] == "held":
            self.runner.activate(receipt["gate_id"])
        broker_dir = self.root / row["id"] / "broker"
        token_file = broker_dir / "token"
        if not token_file.exists() or len(token_file.read_text().strip()) < 32:
            return
        if self._existing_worker(receipt, Path(row["workspace"]), broker_dir) is None:
            return
        self._ensure_broker(receipt["gate_id"], broker_dir / "handoff.sock", token_file)
        self._deliver_prompt(row, receipt)

    @staticmethod
    def _prompt_id(row):
        # The delegation ID is durable and unique. OpenCode v2 treats a repeated
        # prompt with this ID as the same admitted input, including after restart.
        return "msg_" + row["id"][3:]

    @staticmethod
    def _prompt_text(row):
        # The writer image has no git and the recipient has no publish tool: the receiving
        # client asks Vapula to commit and publish. Without saying so, a recipient told to
        # "publish" hunts for git instead of doing the work (vap-flxp).
        return (LocalHandoff._legacy_prompt_text(row) + "\n\n"
                "Make the change by editing files in /workspace with your tools. Do not commit, "
                "push or open a pull request, and do not look for git: it is not installed. "
                "When you finish, Vapula commits your changes and publishes them.")

    @staticmethod
    def _legacy_prompt_text(row):
        """The prompt as sent before the publishing note; a handoff sent then still matches it."""
        return (f"Handoff {row['id']}: continue Bead {row['bead_id']} in origin repository "
                f"{row['repo']}. {row['reason']}")

    @staticmethod
    def _matching_prompt(item, prompt_id, prompt, session):
        """*prompt* is one text or a tuple of texts any of which matches."""
        if not isinstance(item, dict) or item.get("id") != prompt_id or item.get("type") != "user":
            return False
        prompts = prompt if isinstance(prompt, tuple) else (prompt,)
        # Inbox receipts and projected transcript messages have different v2
        # shapes. Both endpoints are scoped to the selected session.
        if "payload" in item:
            return (item.get("sessionID") == session and isinstance(item["payload"], dict)
                    and item["payload"].get("text") in prompts)
        return item.get("text") in prompts

    def _inspect_prompt(self, http, receipt, prompt_id, prompt):
        base = receipt["endpoint"] + "/api/session/" + receipt["opencode_session"]
        inbox = http.get(base + "/inbox")
        inbox.raise_for_status()
        items = inbox.json().get("data")
        if not isinstance(items, list):
            raise HandoffFailure("recipient inbox response is invalid")
        for item in items:
            if isinstance(item, dict) and item.get("id") == prompt_id:
                if not self._matching_prompt(item, prompt_id, prompt, receipt["opencode_session"]):
                    raise HandoffFailure("recipient prompt identity has different content")
                return True
        message = http.get(base + "/message/" + prompt_id)
        if message.status_code == 404:
            return False
        message.raise_for_status()
        if not self._matching_prompt(message.json().get("data"), prompt_id, prompt,
                                     receipt["opencode_session"]):
            raise HandoffFailure("recipient prompt identity has different content")
        return True

    def _inspect_legacy_prompt(self, http, receipt, prompt):
        """Find a pre-ID admission; never infer that an absent one is safe to resend.

        *prompt* is one text or a tuple of texts any of which matches."""
        prompts = prompt if isinstance(prompt, tuple) else (prompt,)
        base = receipt["endpoint"] + "/api/session/" + receipt["opencode_session"]
        found = set()
        inbox = http.get(base + "/inbox")
        inbox.raise_for_status()
        items = inbox.json().get("data")
        if not isinstance(items, list):
            raise HandoffFailure("recipient inbox response is invalid")
        for item in items:
            if (isinstance(item, dict) and item.get("type") == "user" and
                    item.get("sessionID") == receipt["opencode_session"] and
                    isinstance(item.get("payload"), dict) and item["payload"].get("text") in prompts):
                found.add(item.get("id"))
        cursor = None
        for _ in range(100):
            params = {"type": "user", "limit": "100"}
            if cursor:
                params["cursor"] = cursor
            else:
                params["order"] = "asc"
            page = http.get(base + "/message", params=params)
            page.raise_for_status()
            data = page.json()
            items = data.get("data")
            if not isinstance(items, list) or not isinstance(data.get("cursor"), dict):
                raise HandoffFailure("recipient transcript response is invalid")
            for item in items:
                if (isinstance(item, dict) and item.get("type") == "user" and
                        item.get("text") in prompts):
                    found.add(item.get("id"))
            cursor = data["cursor"].get("next")
            if not cursor:
                break
        else:
            raise HandoffFailure("recipient transcript is too long to reconcile")
        if not found:
            return None
        if len(found) != 1 or not all(isinstance(value, str) and value.startswith("msg_")
                                      for value in found):
            raise HandoffFailure("recipient legacy prompt is ambiguous")
        return found.pop()

    def _deliver_prompt(self, row, receipt):
        state = receipt["prompt_state"]
        if state not in ("pending", "submitting", "uncertain") or not receipt["endpoint"] or not receipt["opencode_session"]:
            return
        prompt = self._prompt_text(row)
        # Recovery recognises a prompt sent by an older version too.
        known = (prompt, self._legacy_prompt_text(row))
        prompt_id = receipt["prompt_input_id"]
        if state == "pending":
            prompt_id = self._prompt_id(row)
            if not self.store.coordination_handoff_prompt_transition(
                    row["id"], "pending", "submitting", prompt_id=prompt_id):
                return
            state = "submitting"
        elif not prompt_id:
            try:
                with httpx.Client(auth=("opencode", receipt["password"]), timeout=15) as http:
                    legacy_id = self._inspect_legacy_prompt(http, receipt, known)
            except Exception:
                self._prompt_uncertain(row)
                return
            if legacy_id:
                self.store.coordination_handoff_prompt_transition(
                    row["id"], state, "submitted", prompt_id=legacy_id)
            else:
                self._prompt_uncertain(row)
            return
        try:
            with httpx.Client(auth=("opencode", receipt["password"]), timeout=15) as http:
                if not self._inspect_prompt(http, receipt, prompt_id, known):
                    response = http.post(receipt["endpoint"] + "/api/session/" +
                                         receipt["opencode_session"] + "/prompt",
                                         json={"id": prompt_id, "text": prompt})
                    response.raise_for_status()
                    if not self._matching_prompt(response.json().get("data"), prompt_id, prompt,
                                                 receipt["opencode_session"]):
                        raise HandoffFailure("recipient prompt receipt has different content")
        except Exception:
            # The request may already have been accepted. The next tick inspects
            # the session and retries only with this same durable input ID.
            self._prompt_uncertain(row)
            return
        self.store.coordination_handoff_prompt_transition(
            row["id"], state, "submitted", prompt_id=prompt_id)

    def _prompt_uncertain(self, row):
        self.store.coordination_handoff_prompt_uncertain(row["id"], clock=self.clock)

    def _ensure_broker(self, gate_id, socket_path, token_file):
        def listening():
            probe = socket.socket(socket.AF_UNIX)
            try:
                probe.settimeout(.5)
                probe.connect(str(socket_path))
                return True
            except OSError:
                return False
            finally:
                probe.close()

        size = len(os.fsencode(socket_path))
        if size > MAX_SOCKET_PATH:
            raise HandoffFailure(f"recipient broker socket path is {size} bytes; "
                                 f"AF_UNIX allows at most {MAX_SOCKET_PATH}: {socket_path}")
        if listening():
            return
        # Beside the broker directory, not in it: that directory is mounted into
        # the sandboxed OpenCode container.
        directory = Path(socket_path).parent
        log_path = directory.with_name(directory.name + ".log")
        with os.fdopen(os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as log:
            process = subprocess.Popen(
                [sys.executable, "-m", "vapula.handoff_broker", "--db", str(self.runner.path),
                 "--id", gate_id, "--socket", str(socket_path), "--token-file", str(token_file)],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                env={**os.environ, "BEADS_SERVER_HOST": server_beads.HOST,
                     "BEADS_SERVER_PORT": str(server_beads.PORT), "BEADS_SERVER_USER": server_beads.USER,
                     "BEADS_ROOT": str(server_beads.STUB_ROOT), "BD_BIN": beads.BD_BIN},
                start_new_session=True)
        self._brokers[gate_id] = process
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if listening():
                return
            if process.poll() is not None:
                break
            time.sleep(.05)
        status = process.poll()
        if status is None:
            process.terminate()
            process.wait(timeout=10)
        what = "did not become ready" if status is None else f"exited with status {status}"
        output = log_path.read_text(errors="replace").strip()[-2000:]
        raise HandoffFailure(f"recipient broker {what}" + (f":\n{output}" if output else ""))

    def _replaceable(self, receipt, info):
        """A recipient that stopped before it was ever given its task (vap-7hkk).

        A worker that crashes at start (a broken image, say) is left behind exited. The
        prompt is the recipient's only instruction and is recorded before it is sent, so a
        stopped container with no OpenCode session bound (in the store or the runner's
        ledger) and its prompt still pending has
        done nothing on the handoff's behalf, and a fresh one may take its place. Anything
        else stays an identity change."""
        return (not info.get("State", {}).get("Running") and not receipt["opencode_session"]
                and receipt["prompt_state"] == "pending" and not receipt["prompt_input_id"]
                and self.runner.session(receipt["gate_id"]) is None)

    def _existing_worker(self, receipt, workspace, broker_dir):
        inspected = _docker("inspect", receipt["container_name"], check=False)
        if inspected.returncode:
            return None
        rows = json.loads(inspected.stdout)
        if not isinstance(rows, list) or len(rows) != 1:
            raise HandoffFailure("recipient Docker inspect is ambiguous")
        info = rows[0]
        if self._replaceable(receipt, info):
            _docker("rm", "-f", receipt["container_name"])
            return None
        image_id = _docker("image", "inspect", "--format", "{{.Id}}", self.image).stdout.strip()
        mounts = {mount.get("Destination"): mount for mount in info.get("Mounts", [])}
        for destination, source in (("/workspace", workspace), ("/run/vapula", broker_dir),
                                    ("/opt/vapula-handoff", self.plugin)):
            mount = mounts.get(destination)
            if not mount or mount.get("Source") != str(source) or mount.get("RW"):
                raise HandoffFailure("recipient container mounts changed")
        if (not info.get("State", {}).get("Running") or info.get("Image") != image_id or
                info.get("HostConfig", {}).get("RestartPolicy", {}).get("Name") not in ("", "no") or
                "OPENCODE_SERVER_PASSWORD=" + receipt["password"] not in info.get("Config", {}).get("Env", [])):
            raise HandoffFailure("recipient container identity changed")
        ports = info.get("NetworkSettings", {}).get("Ports", {}).get("4096/tcp")
        if not ports or ports[0].get("HostIp") not in ("127.0.0.1", "::1"):
            raise HandoffFailure("recipient endpoint is not loopback-only")
        return OpenCodeDockerWorker(receipt["container_name"],
                                    "http://127.0.0.1:" + ports[0]["HostPort"], receipt["password"])
