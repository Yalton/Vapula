"""A direct candidate must receive a fresh-context verdict before its PR."""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from fleet import isolation, recovery, settings as fleet_settings
from vapula import engine, gitea, jobs, publication_review
from vapula.config import Config, Contact
from vapula.store import Store


class PublicationReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / "store.db")
        self.git = MagicMock()
        self.remote = self.root / "remote.git"
        subprocess.run(["git", "init", "--bare", "-q", str(self.remote)], check=True)
        self.git.clone_url.return_value = str(self.remote)
        self.git.settings.return_value = {"integration_branch": "integration", "verify_command": "true",
                                          "publication_review": True}
        self.git.open_pull.return_value = {"number": 4, "html_url": "https://g/pulls/4"}
        cfg = Config((Contact("local", "Local", "local", None, ("direct",)),),
                     ("o/r",), "x:y")
        self.eng = engine.Engine(self.store, cfg, self.git, MagicMock(),
                                 workspace_root=self.root, token="T")
        self.tid = self.store.create_direct("local", "o/r", "add flag")
        self.trusted = self.root / "builder-controller"
        subprocess.run(["git", "init", "-q", str(self.trusted)], check=True)
        subprocess.run(["git", "-C", str(self.trusted), "-c", "user.name=t",
                        "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "base"], check=True)
        self.base = self._git("rev-parse", "HEAD").stdout.strip()
        (self.trusted / "change.txt").write_text("product change\n")
        self._git("add", "-A")
        self._git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "change")
        self.head = self._git("rev-parse", "HEAD").stdout.strip()
        self.aid = self.store.new_attempt(self.tid, f"direct/{self.tid}",
                                          str(self.root / "builder"), "local", model="chosen-model")
        self.store.update_attempt(self.aid, stage="committed", starting_sha=self.base,
                                  commit_sha=self.head, finished_at="now")
        self.store.set_state(self.tid, "publishing")
        engine._write_private(engine.pr_body_path(self.trusted), "Approved task: add flag")
        engine._write_private(engine.review_input_path(self.trusted), json.dumps({
            "intent": "Approved task: add flag", "summary": "Changed product behavior",
            "assumptions": "none", "verification": "true"}))

    def _git(self, *args):
        return subprocess.run(["git", "-C", str(self.trusted), *args], check=True,
                              capture_output=True, text=True)

    def test_publication_worker_capacity_uses_the_builders_agent(self):
        self.store.update_attempt(self.aid, agent="reviewer")
        contact = replace(self.eng.cfg.contacts[0], id="reviewer", max_concurrent=1)
        self.eng.cfg = replace(self.eng.cfg, contacts=(*self.eng.cfg.contacts, contact))
        other = self.store.create_direct("reviewer", "o/r", "busy reviewer")
        self.store.set_state(other, "running")
        self.eng.capacity.decide.return_value = ("local", "")
        self.eng.capacity.local_wait.return_value = None
        resolved = fleet_settings.ResolvedEngine("opencode", "local", "chosen-model", "http://local")
        worker = isolation.Worker("fleet-direct-review", "http://e", "k", "c", isolation.OPENCODE)

        with patch.object(Config, "engine_for", return_value=resolved), \
                patch.object(self.eng, "spawn", return_value=worker) as spawn:
            self.eng.step(self.store.thread(self.tid))
            spawn.assert_not_called()
            self.assertEqual(self.store.thread(self.tid)["reason"], "waiting: reviewer has 1 job running (limit 1)")

            self.store.set_state(other, "merged")
            self.eng.step(self.store.thread(self.tid))
            spawn.assert_called_once()
        attempt = next(a for a in self.store.attempts(self.tid) if a["role"] == "publication-review")
        self.assertEqual(attempt["agent"], "reviewer")
        self.assertEqual(self.eng.running_count("reviewer"), 1)

    def test_created_repository_cannot_disable_publication_review(self):
        self.store.set_repo(self.tid, "o/r", created=True)
        self.git.settings.return_value["publication_review"] = False
        self.assertTrue(self.eng._settings(self.store.thread(self.tid))["publication_review"])

    def test_outside_mechanism_is_flagged_as_pr_checklist_without_blocking(self):
        """vap-7pd3: when a mechanism's reader lives outside /workspace (or deploy-hosts is not visible),
        the reviewer flags it as 'unverified mechanism: <name>, claimed reader <where>', does not block
        publication, and the PR body renders it as an owner checklist item."""
        (self.trusted / ".deploy.json").write_text('{"target":"llcbox"}\n')
        self._git("add", ".deploy.json")
        diff = self._git("diff", "--cached")
        text = publication_review.prompt(
            intent="Set up CD via Jenkins.", summary="Added .deploy.json for Jenkins stack-deploy.",
            assumptions="", verification="true", sha=self.head,
            changed=".deploy.json", patch=diff.stdout)
        self.assertIn("outside /workspace", text)
        self.assertIn("unverified mechanism: <name>, claimed reader <where>", text)
        self.assertIn("deploy-hosts", text)
        self.assertIn('do NOT return "changes" for "no reader found"', text)
        resolved = fleet_settings.ResolvedEngine("opencode", "local", "chosen-model", "http://local")
        worker = isolation.Worker("fleet-direct-review", "http://e", "k", "c", isolation.OPENCODE)
        checklist_note = "unverified mechanism: .deploy.json (target llcbox), claimed reader Jenkins stack-deploy"
        with patch.object(self.eng, "_publication_engine", return_value=resolved), \
                patch.object(self.eng, "spawn", return_value=worker), \
                patch("fleet.recovery.push") as push:
            self.eng.step(self.store.thread(self.tid))
            review_attempt = next(a for a in self.store.attempts(self.tid)
                                  if a["role"] == "publication-review")
            (Path(review_attempt["workspace"]) / ".fleet-review.json").write_text(json.dumps({
                "verdict": "approve",
                "notes": [checklist_note],
                "risk": "high",
                "risk_reasons": ["deployment configuration"],
            }))
            with patch.object(self.eng, "worker_status", return_value="FINISHED"), \
                    patch.object(self.eng, "finish_worker", side_effect=lambda t, a, s:
                                 self.store.update_attempt(a["id"], status=s, finished_at="now")):
                self.eng.step(self.store.thread(self.tid))
            self.eng.step(self.store.thread(self.tid))
            push.assert_called_once()
        body = self.git.open_pull.call_args.kwargs["body"]
        self.assertIn("Owner verification checklist:", body)
        self.assertIn(f"- [ ] {checklist_note}", body)
        self.assertNotIn("Findings:", body)

    def test_deploy_json_with_target_missing_from_visible_deploy_hosts_is_rejected(self):
        """vap-7pd3: when deploy-hosts is visible in /workspace and .deploy.json names an unsupported
        target, the reviewer rejects it and publication is blocked."""
        (self.trusted / "deploy-hosts.json").write_text('{"hosts": ["webbox", "hosta"]}\n')
        (self.trusted / ".deploy.json").write_text('{"target": "unknownbox"}\n')
        self._git("add", "deploy-hosts.json", ".deploy.json")
        diff = self._git("diff", "--cached")
        text = publication_review.prompt(
            intent="Set up CD via Jenkins.", summary="Added .deploy.json targeting unknownbox.",
            assumptions="", verification="true", sha=self.head,
            changed="deploy-hosts.json\n.deploy.json", patch=diff.stdout)
        self.assertIn("deploy-hosts", text)
        self.assertIn("unknownbox", text)
        resolved = fleet_settings.ResolvedEngine("opencode", "local", "chosen-model", "http://local")
        worker = isolation.Worker("fleet-direct-review", "http://e", "k", "c", isolation.OPENCODE)
        with patch.object(self.eng, "_publication_engine", return_value=resolved), \
                patch.object(self.eng, "spawn", return_value=worker), \
                patch("fleet.recovery.push") as push:
            self.eng.step(self.store.thread(self.tid))
            review_attempt = next(a for a in self.store.attempts(self.tid)
                                  if a["role"] == "publication-review")
            (Path(review_attempt["workspace"]) / ".fleet-review.json").write_text(json.dumps({
                "verdict": "changes",
                "notes": [".deploy.json: target 'unknownbox' is missing from deploy-hosts.json."],
                "risk": "high",
                "risk_reasons": ["unsupported deployment target"],
            }))
            with patch.object(self.eng, "worker_status", return_value="FINISHED"), \
                    patch.object(self.eng, "finish_worker", side_effect=lambda t, a, s:
                                 self.store.update_attempt(a["id"], status=s, finished_at="now")):
                self.eng.step(self.store.thread(self.tid))
            push.assert_not_called()
            self.git.open_pull.assert_not_called()

    def test_invented_in_repo_mechanism_is_rejected(self):
        """vap-7pd3: a file nothing in /workspace reads with no outside reader claimed is rejected."""
        (self.trusted / ".auto-magic.json").write_text('{"enabled": true}\n')
        self._git("add", ".auto-magic.json")
        diff = self._git("diff", "--cached")
        text = publication_review.prompt(
            intent="Add feature flag.", summary="Added .auto-magic.json.",
            assumptions="", verification="true", sha=self.head,
            changed=".auto-magic.json", patch=diff.stdout)
        self.assertIn('Return "changes" if a file or mechanism has no reader in /workspace', text)
        self.assertIn("no outside reader claimed", text)
        resolved = fleet_settings.ResolvedEngine("opencode", "local", "chosen-model", "http://local")
        worker = isolation.Worker("fleet-direct-review", "http://e", "k", "c", isolation.OPENCODE)
        with patch.object(self.eng, "_publication_engine", return_value=resolved), \
                patch.object(self.eng, "spawn", return_value=worker), \
                patch("fleet.recovery.push") as push:
            self.eng.step(self.store.thread(self.tid))
            review_attempt = next(a for a in self.store.attempts(self.tid)
                                  if a["role"] == "publication-review")
            (Path(review_attempt["workspace"]) / ".fleet-review.json").write_text(json.dumps({
                "verdict": "changes",
                "notes": [".auto-magic.json: nothing in /workspace reads this file and no outside reader is claimed."],
                "risk": "medium",
                "risk_reasons": ["unreferenced configuration file"],
            }))
            with patch.object(self.eng, "worker_status", return_value="FINISHED"), \
                    patch.object(self.eng, "finish_worker", side_effect=lambda t, a, s:
                                 self.store.update_attempt(a["id"], status=s, finished_at="now")):
                self.eng.step(self.store.thread(self.tid))
            push.assert_not_called()
            self.git.open_pull.assert_not_called()

    def test_worker_prompt_forbids_invented_features_without_nudging_deploy_json(self):
        from vapula import prompts
        self.assertIn("Vapula has no deploy path for other repositories", prompts.WORK_ORDER_MECHANISM)
        self.assertNotIn(".deploy.json", prompts.WORK_ORDER_MECHANISM)
        self.assertNotIn("acmeorg-ops", prompts.WORK_ORDER_MECHANISM)

    def test_unverified_mechanism_parsing_variants_and_mixed_notes(self):
        """vap-7pd3: regex normalizes bullets, bold/italic markers, spaces before colon, and dashes."""
        from vapula import review
        variants = [
            "unverified mechanism: .deploy.json, claimed reader Jenkins",
            "- **unverified mechanism** : .deploy.json, claimed reader Jenkins",
            "* unverified mechanism - stacks/app.yml, claimed reader stacks",
            "  **Unverified Mechanism:** .deploy.json, claimed reader acmeorg-ops",
            "- *unverified mechanism* — foo.conf, claimed reader other repo",
        ]
        regular = [
            "app.py:42: handle empty input",
            "tests/test_app.py: add regression test",
        ]
        unverified, findings = review.split_notes(variants + regular)
        self.assertEqual(unverified, variants)
        self.assertEqual(findings, regular)
        section = publication_review.section(
            self.head, "agent", "model",
            {"verdict": "changes", "notes": variants + regular, "risk": "medium", "risk_reasons": ["x"]},
        )
        self.assertIn("Owner verification checklist:", section)
        for item in variants:
            self.assertIn(f"- [ ] {item}", section)
        self.assertIn("Findings:", section)
        for item in regular:
            self.assertIn(f"- {item}", section)

    def test_unverified_mechanism_holds_auto_merge_even_when_agent_merge_allowed(self):
        """vap-7pd3: a PR with any unverified mechanism never auto-merges, even with git_authority.merge=agent,
        and is labeled needs-owner-check."""
        from vapula import review
        self.store.add_review(
            self.tid, str(self.aid), "publication", 1, "agent", "model", "approve",
            ["unverified mechanism: .deploy.json, claimed reader Jenkins stack-deploy"],
            scope_hash=self.head, risk="high", risk_reasons=["deployment"],
        )
        self.store.set_state(self.tid, "awaiting-ci", pr_number=4, pr_url="https://g/o/r/pulls/4")
        self.git.pull.return_value = {"number": 4, "state": "open", "head": {"sha": self.head},
                                      "mergeable": True, "html_url": "https://g/o/r/pulls/4"}
        self.git.check_state.return_value = "green"
        self.eng.step(self.store.thread(self.tid))
        self.git.merge.assert_not_called()
        self.git.add_label.assert_called_once_with("o/r", 4, review.OWNER_CHECK_LABEL)
        self.assertEqual(self.store.thread(self.tid)["state"], "done")

    def test_changes_verdict_keeps_unverified_mechanism_out_of_repair_prompt(self):
        """vap-7pd3: repair prompts receive only worker findings, never owner-only unverified mechanisms."""
        resolved = fleet_settings.ResolvedEngine("opencode", "local", "chosen-model", "http://local")
        worker = isolation.Worker("fleet-direct-repair", "http://e", "k", "c", isolation.OPENCODE)
        verdict = {
            "verdict": "changes",
            "notes": [
                "unverified mechanism: .deploy.json, claimed reader Jenkins stack-deploy",
                "app.py: fix null check",
            ],
            "risk": "high",
            "risk_reasons": ["bug"],
        }
        with patch.object(self.eng, "_publication_engine", return_value=resolved), \
                patch.object(self.eng, "spawn", return_value=worker) as spawn:
            self.eng._publication_repair(
                self.store.thread(self.tid), self.store.current_attempt(self.tid),
                self.trusted, verdict, {"verify_command": "true"},
            )
        prompt_text = spawn.call_args.args[3]
        self.assertIn("app.py: fix null check", prompt_text)
        self.assertNotIn("unverified mechanism", prompt_text)

    def test_team_piece_and_final_pr_bodies_include_unverified_checklist_and_block_auto_merge(self):
        """vap-7pd3: team piece and final review PR bodies render unverified mechanisms as owner
        checklists, add needs-owner-check, and hold auto-merge."""
        from vapula import review, team_engine
        te = team_engine.TeamRunner(self.eng)
        jid = self.store.create_team(
            "o/r", "add deploy",
            {"lead": "local", "builders": ["local"], "piece_reviewer": "local", "final_reviewer": "local"},
            ["o/r"],
        )
        self.store.add_pieces(jid, [{"id": "p1", "repo": "o/r", "title": "wire deploy",
                                     "description": "desc", "acceptance": "acc",
                                     "builder": "local", "depends_on": []}])
        self.store.update_piece(jid, "p1", state="awaiting-ci", branch="piece/p1",
                                checkout=str(self.trusted), pr_number=7,
                                pr_url="https://g/o/r/pulls/7", commit_sha=self.head)
        piece_note = "unverified mechanism: .deploy.json, claimed reader Jenkins stack-deploy"
        final_note = "- **unverified mechanism** - stacks/app.yml, claimed reader stacks"
        self.store.add_review(jid, "p1", "piece", 1, "rev", "m", "approve", [piece_note],
                              risk="high", risk_reasons=["deploy"])
        self.store.add_review(jid, "", "final", 1, "rev", "m", "approve", [final_note],
                              risk="high", risk_reasons=["deploy"])
        job = self.store.thread(jid)
        body = te._review_pull_body(job, "o/r")
        self.assertIn("Owner verification checklist:", body)
        self.assertIn(f"- [ ] {piece_note}", body)
        self.assertIn(f"- [ ] {final_note}", body)
        # Piece awaiting-ci must hold auto-merge and label needs-owner-check
        self.git.pull.return_value = {"number": 7, "state": "open", "head": {"sha": self.head},
                                      "mergeable": True, "created_at": "2026-11-24T00:00:00Z"}
        self.git.check_state.return_value = "green"
        self.git.merge.reset_mock()
        self.git.add_label.reset_mock()
        te._awaiting_ci(job, self.store.piece(jid, "p1"), {}, {})
        self.git.merge.assert_not_called()
        self.git.add_label.assert_called_once_with("o/r", 7, review.OWNER_CHECK_LABEL)

    def test_approval_gates_push_and_records_exact_head(self):
        resolved = fleet_settings.ResolvedEngine("opencode", "local", "chosen-model", "http://local")
        worker = isolation.Worker("fleet-direct-review", "http://e", "k", "c", isolation.OPENCODE)
        with patch.object(self.eng, "_publication_engine", return_value=resolved), \
                patch.object(self.eng, "spawn", return_value=worker) as spawn, \
                patch("fleet.recovery.push") as push:
            self.eng.step(self.store.thread(self.tid))
            push.assert_not_called()
            review_attempt = next(a for a in self.store.attempts(self.tid)
                                  if a["role"] == "publication-review")
            self.assertEqual(review_attempt["starting_sha"], self.head)
            self.assertEqual(self.store.current_attempt(self.tid)["id"], self.aid)
            self.assertIn("Changed product behavior", spawn.call_args.args[3])
            self.assertIn("+product change", spawn.call_args.args[3])
            (Path(review_attempt["workspace"]) / ".fleet-review.json").write_text(
                '{"verdict":"approve","notes":[],"risk":"low","risk_reasons":["one module"]}')
            with patch.object(self.eng, "worker_status", return_value="FINISHED"), \
                    patch.object(self.eng, "finish_worker", side_effect=lambda t, a, s:
                                 self.store.update_attempt(a["id"], status=s, finished_at="now")):
                self.eng.step(self.store.thread(self.tid))
            push.assert_not_called()
            self.eng.step(self.store.thread(self.tid))
            push.assert_called_once()
        body = self.git.open_pull.call_args.kwargs["body"]
        self.assertIn("Fresh-context review", body)
        self.assertIn(self.head, body)
        self.assertTrue(body.startswith("**Risk: low**\n\n"))
        self.assertIn(engine.RISK_PENDING, body)  # the scanner waits until the label lands
        self.git.set_risk_label.assert_called_once_with("o/r", 4, "low")
        self.assertEqual(self.store.thread(self.tid)["state"], "awaiting-ci")
        # vap-ec0r.6: the track record notes the pull request with what the fleet pushed.
        noted = self.store.fleet_pull("o/r", 4)
        self.assertEqual((noted["source"], noted["work_ref"], noted["risk"], noted["tier"], noted["model"],
                          noted["agent"], noted["fleet_sha"], noted["outcome"]),
                         ("vapula-direct", self.tid, "low", "local", "chosen-model", "local", self.head, ""))

    def test_declared_contracts_reach_the_reviewer_and_the_pull_request(self):
        # vap-ec0r.8: contracts come from the reviewed base commit, not the candidate.
        (self.trusted / ".fleet.json").write_text(json.dumps({"contracts": [
            {"resource": "orders", "kind": "table", "paths": ["writer.py", "report.py"]}]}))
        (self.trusted / "report.py").write_text("read orders\n")
        (self.trusted / "writer.py").write_text("write orders\n")
        self._git("add", "-A")
        self._git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "contracts")
        base = self._git("rev-parse", "HEAD").stdout.strip()
        (self.trusted / "writer.py").write_text("write orders net of discount\n")
        (self.trusted / ".fleet.json").write_text("{}")
        self._git("add", "-A")
        self._git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "writer")
        head = self._git("rev-parse", "HEAD").stdout.strip()
        self.store.update_attempt(self.aid, starting_sha=base, commit_sha=head)
        resolved = fleet_settings.ResolvedEngine("opencode", "local", "chosen-model", "http://local")
        worker = isolation.Worker("fleet-direct-review", "http://e", "k", "c", isolation.OPENCODE)
        with patch.object(self.eng, "_publication_engine", return_value=resolved), \
                patch.object(self.eng, "spawn", return_value=worker) as spawn, \
                patch("fleet.recovery.push"):
            self.eng.step(self.store.thread(self.tid))
            prompt = spawn.call_args.args[3]
            self.assertIn("orders (table)", prompt)
            self.assertIn('"report.py"', prompt)
            self.assertIn("changes the .fleet.json contracts", prompt)
            review_attempt = next(a for a in self.store.attempts(self.tid)
                                  if a["role"] == "publication-review")
            (Path(review_attempt["workspace"]) / ".fleet-review.json").write_text(
                '{"verdict":"approve","notes":[],"risk":"medium","risk_reasons":["shared table"]}')
            with patch.object(self.eng, "worker_status", return_value="FINISHED"), \
                    patch.object(self.eng, "finish_worker", side_effect=lambda t, a, s:
                                 self.store.update_attempt(a["id"], status=s, finished_at="now")):
                self.eng.step(self.store.thread(self.tid))
            self.eng.step(self.store.thread(self.tid))
        body = self.git.open_pull.call_args.kwargs["body"]
        self.assertTrue(body.startswith("**Risk: medium**\n\n"))
        self.assertIn("Data contracts checked: orders (table).", body)
        self.git.set_risk_label.assert_called_once_with("o/r", 4, "medium")

    def test_the_contract_line_belongs_to_one_reviewed_commit(self):
        engine._write_private(engine.review_contracts_path(self.trusted), json.dumps(
            {"sha": self.base, "summary": "Data contracts checked: orders (table)."}))
        self.assertEqual(engine._review_contracts(self.trusted, self.head), "")
        self.assertEqual(engine._review_contracts(self.trusted, self.base),
                         "Data contracts checked: orders (table).")
        engine._write_private(engine.review_contracts_path(self.trusted), "{not json")
        self.assertEqual(engine._review_contracts(self.trusted, self.base), "")

    def test_a_track_record_failure_never_stops_publishing(self):
        # vap-ec0r.6 review: noting the pull request is bookkeeping; the pull request still goes out.
        resolved = fleet_settings.ResolvedEngine("opencode", "local", "chosen-model", "http://local")
        worker = isolation.Worker("fleet-direct-review", "http://e", "k", "c", isolation.OPENCODE)
        with patch.object(self.eng, "_publication_engine", return_value=resolved), \
                patch.object(self.eng, "spawn", return_value=worker), patch("fleet.recovery.push"), \
                patch.object(self.store, "note_fleet_pull", side_effect=sqlite3.OperationalError("locked")), \
                patch("builtins.print") as printed:
            self.eng.step(self.store.thread(self.tid))
            review_attempt = next(a for a in self.store.attempts(self.tid) if a["role"] == "publication-review")
            (Path(review_attempt["workspace"]) / ".fleet-review.json").write_text(
                '{"verdict":"approve","notes":[],"risk":"low","risk_reasons":["one module"]}')
            with patch.object(self.eng, "worker_status", return_value="FINISHED"), \
                    patch.object(self.eng, "finish_worker", side_effect=lambda t, a, s:
                                 self.store.update_attempt(a["id"], status=s, finished_at="now")):
                self.eng.step(self.store.thread(self.tid))
            self.eng.step(self.store.thread(self.tid))
        self.assertEqual(self.store.thread(self.tid)["state"], "awaiting-ci")
        self.assertTrue(any("track record" in str(c.args[0]) for c in printed.call_args_list))

    def test_changes_get_one_verified_repair_then_final_changes_publish(self):
        resolved = fleet_settings.ResolvedEngine("opencode", "local", "chosen-model", "http://local")
        worker = isolation.Worker("fleet-direct-review", "http://e", "k", "c", isolation.OPENCODE)

        def finish(thread, attempt, status):
            self.store.update_attempt(attempt["id"], status=status, finished_at="now")

        env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        with patch.dict(os.environ, env), \
                patch.object(self.eng, "_publication_engine", return_value=resolved), \
                patch.object(self.eng, "spawn", return_value=worker) as spawn, \
                patch.object(self.eng, "worker_status", return_value="FINISHED"), \
                patch.object(self.eng, "finish_worker", side_effect=finish), \
                patch.object(recovery, "verify", return_value=recovery.Verification(True, "passed")):
            self.eng.step(self.store.thread(self.tid))  # reviewer one
            first = next(a for a in self.store.attempts(self.tid) if a["role"] == "publication-review")
            (Path(first["workspace"]) / ".fleet-review.json").write_text(
                '{"verdict":"changes","notes":["change.txt: handle empty input"]}')
            self.eng.step(self.store.thread(self.tid))  # verdict one
            self.eng.step(self.store.thread(self.tid))  # repair worker
            repair = next(a for a in self.store.attempts(self.tid) if a["role"] == "publication-repair")
            (Path(repair["workspace"]) / "change.txt").write_text("product change\nhandles empty input\n")
            proof = Path(repair["workspace"]) / ".fleet-evidence"
            proof.mkdir()
            (proof / "evidence.md").write_text("Repair verified: empty input works\n")
            self.eng.step(self.store.thread(self.tid))  # verify and commit repair
            self.assertNotEqual(self.store.current_attempt(self.tid)["commit_sha"], self.head)
            self.assertIn("Repair verified", engine.evidence.render_worker(
                engine.worker_evidence_path(self.trusted)))
            self.eng.step(self.store.thread(self.tid))  # reviewer two
            reviews = [a for a in self.store.attempts(self.tid) if a["role"] == "publication-review"]
            self.assertEqual(len(reviews), 2)
            (Path(reviews[-1]["workspace"]) / ".fleet-review.json").write_text(
                '{"verdict":"changes","notes":["change.txt: edge case remains"]}')
            self.eng.step(self.store.thread(self.tid))  # verdict two
            self.assertFalse(self._remote_head(f"direct/{self.tid}"))
            self.eng.step(self.store.thread(self.tid))  # publish with verdict
            self.assertEqual(self._remote_head(f"direct/{self.tid}"),
                             self.store.current_attempt(self.tid)["commit_sha"])
            self.assertEqual(spawn.call_count, 3)
        self.assertIn("edge case remains", self.git.open_pull.call_args.kwargs["body"])
        self.assertIn("Repair: one repair attempted", self.git.open_pull.call_args.kwargs["body"])

    def _remote_head(self, branch):
        result = subprocess.run(["git", "-C", str(self.remote), "rev-parse",
                                 f"refs/heads/{branch}"], capture_output=True, text=True)
        return result.stdout.strip() if result.returncode == 0 else ""

    def test_publication_repair_error_records_detail_on_attempt_and_stall_reason(self):
        """vap-7isd: ERROR attempts persist their last error message on attempt.detail and stall reason."""
        resolved = fleet_settings.ResolvedEngine("opencode", "codex", "gpt-5", "http://local")
        worker = isolation.Worker("fleet-direct-repair", "http://e", "k", "c", isolation.OPENCODE)
        builder = self.store.current_attempt(self.tid)
        with self.store._connect() as db:
            db.execute("UPDATE attempts SET provider = 'codex' WHERE id = ?", (builder["id"],))
        self.store.add_review(self.tid, str(builder["id"]), "publication", 1, "local", "m",
                              "changes", ["fix bug"], scope_hash=self.head, risk="low", risk_reasons=[])

        def cache_error(thread, attempt):
            self.store.add_events(thread["id"], [{"id": "err-1", "type": "error", "timestamp": "t",
                                                  "error": "upstream 502 bad gateway"}],
                                  bead_seq=attempt["bead_seq"], series=attempt["series"],
                                  piece_id=attempt["piece_id"], role=attempt["role"])

        with patch.object(self.eng, "_publication_engine", return_value=resolved), \
                patch.object(self.eng, "spawn", return_value=worker), \
                patch.object(self.eng, "worker_status", return_value="ERROR"), \
                patch.object(self.eng, "_cache_final_events", side_effect=cache_error), \
                patch.object(self.eng, "_stop_attempt"), \
                patch("fleet.isolation.reclaim_candidate"):
            self.eng.step(self.store.thread(self.tid))  # start repair
            self.eng.step(self.store.thread(self.tid))  # settle ERROR
        repair = next(a for a in self.store.attempts(self.tid) if a["role"] == "publication-repair")
        self.assertEqual(repair["status"], "ERROR")
        self.assertEqual(repair["detail"], "upstream 502 bad gateway")
        thread = self.store.thread(self.tid)
        self.assertEqual(thread["state"], "stalled")
        self.assertIn("upstream 502 bad gateway", thread["reason"])

    def test_publication_repair_usage_limit_enters_usage_wait_and_resumes_publishing(self):
        """vap-7isd: usage-limit ERROR during publication repair enters usage-wait and resumes publishing."""
        resolved = fleet_settings.ResolvedEngine("opencode", "codex", "gpt-5", "http://local")
        worker = isolation.Worker("fleet-direct-repair", "http://e", "k", "c", isolation.OPENCODE)
        builder = self.store.current_attempt(self.tid)
        with self.store._connect() as db:
            db.execute("UPDATE attempts SET provider = 'codex' WHERE id = ?", (builder["id"],))
        self.store.add_review(self.tid, str(builder["id"]), "publication", 1, "local", "m",
                              "changes", ["fix bug"], scope_hash=self.head, risk="low", risk_reasons=[])

        def cache_limit(thread, attempt):
            self.store.add_events(thread["id"], [{"id": "err-limit", "type": "error", "timestamp": "t",
                                                  "error": "You have hit your usage limit for Codex"}],
                                  bead_seq=attempt["bead_seq"], series=attempt["series"],
                                  piece_id=attempt["piece_id"], role=attempt["role"])

        self.eng.capacity.decide = lambda _c: (None, "codex at 100%")
        self.eng.capacity.blocked_until = lambda _c: self.eng.clock() + 3600
        with patch.object(self.eng, "_publication_engine", return_value=resolved), \
                patch.object(self.eng, "spawn", return_value=worker), \
                patch.object(self.eng, "worker_status", return_value="ERROR"), \
                patch.object(self.eng, "_cache_final_events", side_effect=cache_limit), \
                patch.object(self.eng, "_stop_attempt"), \
                patch("fleet.isolation.reclaim_candidate"):
            self.eng.step(self.store.thread(self.tid))  # start repair
            self.eng.step(self.store.thread(self.tid))  # hit usage limit -> usage-wait
        repair = next(a for a in self.store.attempts(self.tid) if a["role"] == "publication-repair")
        self.assertEqual(repair["status"], "usage-wait")
        self.assertIn("usage limit", repair["detail"])
        thread = self.store.thread(self.tid)
        self.assertEqual(thread["state"], "usage-wait")
        self.assertTrue(thread["resume_at"])

        # Once usage is available again, _on_usage_wait resumes back to publishing (not queued).
        self.eng.clock = lambda: 4_000_000_000
        self.eng.capacity.decide = lambda _c: ("codex", "")
        self.eng.capacity.blocked_until = lambda _c: None
        self.eng.step(self.store.thread(self.tid))
        self.assertEqual(self.store.thread(self.tid)["state"], "publishing")
        self.assertIsNone(self.eng._publication_attempt(self.store.thread(self.tid), builder, "publication-repair"))


class ContractReviewTests(unittest.TestCase):
    """vap-ec0r.8: the reviewer sees declared readers and writers of what a diff touches."""

    CONTRACTS = [{"resource": "orders", "kind": "table", "description": "net totals after discount",
                  "paths": ["app/orders_writer.py", "reports/**"]},
                 {"resource": "invoices", "kind": "queue", "paths": ["billing/*.py"]}]

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.write({"app/orders_writer.py": "def write(): pass\n",
                    "reports/nightly.py": "SELECT total FROM orders\n",
                    "reports/weekly.py": "SELECT total FROM orders\n",
                    "billing/send.py": "send()\n", "app/other.py": "x = 1\n",
                    ".fleet.json": json.dumps({"contracts": self.CONTRACTS})})
        self.base = self.commit("base")

    def write(self, files):
        for name, text in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def commit(self, message):
        git = ["git", "-C", str(self.repo)]
        subprocess.run([*git, "add", "-A"], check=True)
        subprocess.run([*git, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", message],
                       check=True)
        return subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True,
                              text=True).stdout.strip()

    def review(self, files):
        self.write(files)
        head = self.commit("change")
        return publication_review.contracts_review(
            self.repo, self.base, head, publication_review.diff(self.repo, self.base, head))

    def test_touching_a_writer_lists_the_other_readers_and_writers(self):
        result = self.review({"app/orders_writer.py": "def write(): discount()\n"})
        self.assertIn("orders (table)", result["prompt"])
        self.assertIn("net totals after discount", result["prompt"])
        self.assertIn("reports/nightly.py", result["prompt"])
        self.assertIn("reports/weekly.py", result["prompt"])
        self.assertIn("reports/**", result["prompt"])
        self.assertNotIn("SELECT total", result["prompt"])  # paths only, never file contents
        self.assertNotIn("invoices", result["prompt"])
        self.assertEqual(result["checked"], ["orders"])
        self.assertIn("Data contracts checked: orders (table)", result["summary"])

    def test_no_touched_contract_says_none_were_touched(self):
        result = self.review({"app/other.py": "x = 2\n"})
        self.assertEqual(result["checked"], [])
        self.assertEqual(result["prompt"], "")
        self.assertIn("none touched", result["summary"])

    def test_no_contracts_declared_adds_nothing(self):
        (self.repo / ".fleet.json").unlink()
        self.base = self.commit("drop config")
        result = self.review({"app/other.py": "x = 2\n"})
        self.assertEqual((result["prompt"], result["summary"], result["checked"]), ("", "", []))

    def test_the_resource_named_outside_declared_paths_is_flagged(self):
        result = self.review({"app/other.py": "rows = db.query('orders')\n"})
        self.assertIn("app/other.py", result["prompt"])
        self.assertIn("not declared", result["prompt"])
        self.assertIn("orders", result["summary"])
        self.assertIn("app/other.py", result["summary"])
        # A longer identifier containing the name is not the resource.
        result = self.review({"app/other.py": "reorders_total = 1\n"})
        self.assertNotIn("not declared", result["prompt"])

    def test_the_base_branch_contracts_apply_when_the_candidate_drops_them(self):
        result = self.review({"app/orders_writer.py": "def write(): discount()\n",
                              ".fleet.json": json.dumps({"contracts": []})})
        self.assertEqual(result["checked"], ["orders"])
        self.assertIn("reports/nightly.py", result["prompt"])
        self.assertIn("changes the .fleet.json contracts", result["prompt"])
        self.assertIn("changes .fleet.json contracts", result["summary"])

    def test_an_unrelated_fleet_json_edit_is_not_flagged(self):
        changed = dict(json.loads((self.repo / ".fleet.json").read_text()), tier="frontier")
        result = self.review({".fleet.json": json.dumps(changed)})
        self.assertNotIn("contracts", result["prompt"].replace("Data contracts", ""))

    def test_invalid_contracts_fall_back_to_none_and_say_so(self):
        (self.repo / ".fleet.json").write_text(json.dumps({"contracts": [{"resource": "orders"}]}))
        self.base = self.commit("break config")
        with patch("builtins.print") as printed:
            result = self.review({"app/orders_writer.py": "def write(): discount()\n"})
        self.assertEqual(result["checked"], [])
        self.assertIn("ignored", result["summary"])
        self.assertIn("ignored", result["prompt"])
        self.assertTrue(printed.called)

    def test_file_names_come_from_the_patch_headers(self):
        # Review fix: a name holding " b/" must not be misread from the diff --git line.
        self.write({"app/odd b/x.py": "pass\n", "reports/a b/q.py": "pass\n"})
        self.base = self.commit("odd names")
        result = self.review({"app/odd b/x.py": "orders = 1\n", "reports/a b/q.py": "orders\n"})
        self.assertIn('"app/odd b/x.py"', result["prompt"])
        self.assertNotIn('"x.py"', result["prompt"])
        self.assertNotIn('"reports/a b/q.py"', result["prompt"].split("not declared")[1])
        # A deleted file is attributed from its --- line; a removed line starting "--" is content.
        (self.repo / "app/odd b/x.py").unlink()
        self.base = self.commit("restore")
        self.write({"app/gone.py": "-- orders\nkeep\n"})
        self.base = self.commit("gone")
        (self.repo / "app/gone.py").unlink()
        result = self.review({"app/other.py": "x = 3\n"})
        self.assertIn('"app/gone.py"', result["prompt"])

    def test_other_readers_are_listed_only_from_pattern_directories(self):
        calls = []
        real = publication_review._git_text
        def spy(workspace, *args):
            calls.append(args)
            return real(workspace, *args)
        with patch.object(publication_review, "_git_text", side_effect=spy):
            result = self.review({"app/orders_writer.py": "def write(): discount()\n"})
        self.assertIn('"reports/nightly.py"', result["prompt"])
        listing = [args for args in calls if "ls-tree" in args]
        self.assertEqual(len(listing), 1)
        self.assertEqual(listing[0][listing[0].index("--") + 1:], ("app/orders_writer.py", "reports"))
        self.assertTrue(all("--end-of-options" in args for args in calls
                            if {"show", "diff", "ls-tree", "cat-file"} & set(args)))

    def test_a_git_failure_never_breaks_the_review(self):
        with patch("builtins.print"):
            result = publication_review.contracts_review(self.repo / "missing", self.base, "f" * 40, "")
        self.assertEqual(result["checked"], [])
        self.assertIn("could not be read", result["summary"])

    def test_the_prompt_section_is_bounded(self):
        many = [{"resource": f"table_{i:02d}", "kind": "table", "description": "d" * 300,
                 "paths": [f"t{i}/" + "x" * 150 + f"/{j}.py" for j in range(20)] + ["shared/**"]}
                for i in range(20)]
        for entry in many:
            entry["paths"] = entry["paths"][:20]
            entry["paths"][-1] = "shared/**"
        self.write({".fleet.json": json.dumps({"contracts": many}),
                    **{f"shared/f{i}.py": "x\n" for i in range(200)}})
        self.base = self.commit("many")
        result = self.review({"shared/f0.py": "y\n"})
        self.assertEqual(len(result["checked"]), 20)
        self.assertLessEqual(len(result["prompt"]), publication_review.CONTRACTS_LIMIT + 200)
        self.assertLessEqual(len(result["summary"]), publication_review.CONTRACTS_SUMMARY_LIMIT)

    def test_prompt_and_section_carry_contracts_without_changing_the_verdict_shape(self):
        text = publication_review.prompt(intent="i", summary="s", assumptions="a", verification="v",
                                         changed="app/orders_writer.py", patch="+x", sha="a" * 40,
                                         contracts="Data contracts touched by this change:\n- orders")
        self.assertIn("Data contracts touched by this change", text)
        self.assertIn('{"verdict":"approve|changes"', text)
        verdict = {"verdict": "approve", "notes": [], "risk": "low", "risk_reasons": ["x"]}
        section = publication_review.section("a" * 40, "agent", "model", verdict,
                                             contracts="Data contracts checked: orders (table) @here")
        self.assertIn("Data contracts checked: orders (table)", section)
        self.assertNotIn("@here", section)  # inert like the rest of the section
        self.assertEqual(publication_review.with_risk(section, "low").split("\n\n", 1)[0], "**Risk: low**")
        self.assertNotIn("Data contracts", publication_review.section("a" * 40, "agent", "model", verdict))


@pytest.mark.parametrize("config, reason", [
    ('{"git_authority":{"merge":"agent"}}', ""),
    ('{"git_authority":{"merge":"pr"}}', 'merge is "pr"'),
    ('{"git_authority":{"merge":"owner"}}', 'merge is "owner"'),
    ('{"git_authority":{}}', "git_authority.merge is missing"),
    ('{}', "git_authority is missing"),
    (404, ".fleet.json is missing"),
    ('{broken', ".fleet.json is invalid JSON"),
    ('[]', ".fleet.json must be a JSON object"),
    ('{"git_authority":{"merge":true}}', "git_authority.merge is invalid"),
])
def test_direct_job_default_branch_merge_authority(tmp_path, config, reason):
    store = Store(tmp_path / "store.db")
    tid = store.create_direct("local", "o/r", "add flag")
    store.set_state(tid, "awaiting-ci", pr_number=4, pr_url="https://g/o/r/pulls/4")
    cfg = Config((Contact("local", "Local", "local", None, ("direct",)),),
                 ("o/r",), "x:y")
    client = gitea.Client("https://g", "token")
    eng = engine.Engine(store, cfg, client, MagicMock(), workspace_root=tmp_path, token="token")

    def request(path, method="GET", payload=None):
        if path == "/repos/o/r/pulls/4":
            return {"state": "open", "head": {"sha": "candidate"}, "mergeable": True}
        if path == "/repos/o/r/commits/candidate/status":
            return {"statuses": [{"status": "success"}]}
        if path == "/repos/o/r/contents/.fleet.json":
            if isinstance(config, int):
                raise gitea.GiteaError(config, "fixture")
            return {"encoding": "base64", "content": base64.b64encode(config.encode()).decode()}
        if path == "/repos/o/r/pulls/4/merge" and method == "POST":
            return None
        pytest.fail(f"Unexpected API call: {method} {path}")

    with patch.object(client, "request", side_effect=request) as api:
        eng.step(store.thread(tid))
        eng.tick()
    api.assert_any_call("/repos/o/r/contents/.fleet.json")
    merge_calls = [c for c in api.call_args_list if c.args[0] == "/repos/o/r/pulls/4/merge"]
    job = jobs.view(store.job_details([store.thread(tid)])[0])
    assert job["done"]
    assert len(merge_calls) == (0 if reason else 1)
    if reason:
        assert job["state"] == "done"
        assert job["pr_state"] == "open"
        assert reason in job["reason"]
        notices = [row["event"]["text"] for row in store.events(tid)]
        assert len(notices) == 1
        assert reason in notices[0] and "https://g/o/r/pulls/4" in notices[0]
    else:
        assert job["state"] == "merged"
        assert job["pr_state"] == "merged"


@pytest.mark.parametrize("error", [TimeoutError("timeout"), gitea.GiteaError(503, "unavailable")])
@pytest.mark.parametrize("mergeable", [True, False])
def test_direct_job_retries_unreadable_merge_authority(tmp_path, error, mergeable):
    store = Store(tmp_path / "store.db")
    tid = store.create_direct("local", "o/r", "add flag")
    store.set_state(tid, "awaiting-ci", pr_number=4)
    cfg = Config((Contact("local", "Local", "local", None, ("direct",)),), ("o/r",), "x:y")
    client = gitea.Client("https://g", "token")
    eng = engine.Engine(store, cfg, client, MagicMock(), workspace_root=tmp_path, token="token")
    config = '{"git_authority":{"merge":"agent"}}'

    with patch.object(client, "pull", side_effect=[
            {"state": "open", "head": {"sha": "candidate"}, "mergeable": mergeable},
            {"state": "open", "head": {"sha": "candidate"}, "mergeable": True}]), \
            patch.object(client, "check_state", return_value="green"), \
            patch.object(client, "fetch_file", side_effect=[error, config]), \
            patch.object(client, "request") as api:
        eng.step(store.thread(tid))
        assert store.thread(tid)["state"] == "awaiting-ci"
        assert not store.events(tid)
        api.assert_not_called()
        eng.step(store.thread(tid))

    assert store.thread(tid)["state"] == "merged"
    api.assert_called_once_with("/repos/o/r/pulls/4/merge", "POST",
                                {"Do": "merge", "head_commit_id": "candidate"})



def test_container_error_detail_formats_oom_and_stderr_tail():
    from fleet import isolation
    import subprocess

    inspect_out = subprocess.CompletedProcess([], 0, "137\ttrue\t\n", "")
    logs_out = subprocess.CompletedProcess([], 0, "", "npm install likec4\nKilled\n")
    with patch.object(isolation.subprocess, "run", side_effect=[inspect_out, logs_out]):
        detail = isolation.container_error_detail("fleet-direct-abc")
    assert "container OOMKilled (exit 137)" in detail
    assert "Killed" in detail


def test_finish_worker_records_container_error_detail_when_no_error_event(tmp_path):
    from fleet import isolation

    store = Store(tmp_path / "store.db")
    tid = store.create_direct("codex", "o/r", "repair skill")
    ws = tmp_path / "ws"
    ws.mkdir()
    aid = store.new_attempt(tid, f"direct/{tid}", str(ws), "codex", role="publication-repair")
    store.update_attempt(aid, container="fleet-direct-565", runtime="opencode-worker")
    cfg = Config((Contact("codex", "Codex", "frontier", "codex", ("direct",)),), ("o/r",), "x:y")
    eng = engine.Engine(store, cfg, MagicMock(), MagicMock(), workspace_root=tmp_path, token="token")

    with patch.object(isolation, "container_error_detail", return_value="container OOMKilled (exit 137); Killed"), \
            patch.object(eng, "_stop_attempt"), \
            patch.object(isolation, "reclaim_candidate"):
        eng.finish_worker(store.thread(tid), store.attempt(aid), "ERROR")

    att = store.attempt(aid)
    assert att["status"] == "ERROR"
    assert "container OOMKilled (exit 137)" in att["detail"]


def test_read_verdict_extracts_fenced_json_from_final_message(tmp_path):
    from vapula import review

    msg = (
        "I checked the diff and everything looks good.\n\n"
        "```json\n"
        '{"verdict": "approve", "notes": [], "risk": "low", "risk_reasons": ["docs only"]}\n'
        "```\n"
    )
    verdict, problem = review.read_verdict(tmp_path, "piece", final_message=msg)
    assert problem == ""
    assert verdict == {"verdict": "approve", "notes": [], "risk": "low", "risk_reasons": ["docs only"]}


def test_publication_review_accepts_opencode_final_message_without_file(tmp_path):
    """vap-7j14: when OpenCode reviewer puts fenced JSON in its final assistant message
    without writing .fleet-review.json, _publication_review uses it and publishes."""
    store = Store(tmp_path / "store.db")
    git = MagicMock()
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    git.clone_url.return_value = str(remote)
    git.settings.return_value = {"integration_branch": "integration", "verify_command": "true",
                                 "publication_review": True}
    git.open_pull.return_value = {"number": 9, "html_url": "https://g/pulls/9"}
    cfg = Config((Contact("local", "Local", "local", None, ("direct",)),), ("o/r",), "x:y")
    eng = engine.Engine(store, cfg, git, MagicMock(), workspace_root=tmp_path, token="T")
    tid = store.create_direct("local", "o/r", "add shot-spec section")
    trusted = tmp_path / "builder-controller"
    subprocess.run(["git", "init", "-q", str(trusted)], check=True)
    subprocess.run(["git", "-C", str(trusted), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-q", "--allow-empty", "-m", "base"], check=True)
    base = subprocess.run(["git", "-C", str(trusted), "rev-parse", "HEAD"],
                          check=True, capture_output=True, text=True).stdout.strip()
    (trusted / "SPEC.md").write_text("# Shot spec\n")
    subprocess.run(["git", "-C", str(trusted), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(trusted), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-q", "-m", "add spec"], check=True)
    head = subprocess.run(["git", "-C", str(trusted), "rev-parse", "HEAD"],
                          check=True, capture_output=True, text=True).stdout.strip()
    aid = store.new_attempt(tid, f"direct/{tid}", str(tmp_path / "builder"), "local", model="test-local-model")
    store.update_attempt(aid, stage="committed", starting_sha=base, commit_sha=head, finished_at="now")
    store.set_state(tid, "publishing")
    engine._write_private(engine.pr_body_path(trusted), "Approved task: add shot-spec section")
    engine._write_private(engine.review_input_path(trusted), json.dumps({
        "intent": "Approved task", "summary": "Added shot-spec", "assumptions": "none", "verification": "true"}))

    resolved = fleet_settings.ResolvedEngine("opencode", "local", "test-local-model", "http://local")
    worker = isolation.Worker("fleet-direct-review", "http://e", "k", "c", isolation.OPENCODE)
    final_msg = (
        "Looks clean.\n```json\n"
        '{"verdict": "approve", "notes": [], "risk": "low", "risk_reasons": ["docs only"]}\n'
        "```\n"
    )
    with patch.object(eng, "_publication_engine", return_value=resolved), \
            patch.object(eng, "spawn", return_value=worker), \
            patch.object(eng, "worker_status", return_value="FINISHED"), \
            patch.object(eng, "finish_worker", side_effect=lambda t, a, s: store.update_attempt(a["id"], status=s, finished_at="now")), \
            patch("fleet.recovery.push"):
        eng.step(store.thread(tid))
        rev = next(a for a in store.attempts(tid) if a["role"] == "publication-review")
        assert not (Path(rev["workspace"]) / ".fleet-review.json").exists()
        store.add_events(tid, [{"id": "ev-1", "type": "token", "content": final_msg}], role="publication-review", piece_id=rev["piece_id"])
        eng.step(store.thread(tid))
        eng.step(store.thread(tid))

    assert store.thread(tid)["state"] == "awaiting-ci"
    reviews = store.reviews(tid)
    assert len(reviews) == 1 and reviews[0]["verdict"] == "approve"


def test_publication_review_retries_once_when_verdict_missing_then_stalls(tmp_path):
    """vap-7j14: missing verdict retries once with an explicit reminder before stalling."""
    store = Store(tmp_path / "store.db")
    git = MagicMock()
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    git.clone_url.return_value = str(remote)
    git.settings.return_value = {"integration_branch": "integration", "verify_command": "true",
                                 "publication_review": True}
    cfg = Config((Contact("local", "Local", "local", None, ("direct",)),), ("o/r",), "x:y")
    eng = engine.Engine(store, cfg, git, MagicMock(), workspace_root=tmp_path, token="T")
    tid = store.create_direct("local", "o/r", "add shot-spec section")
    trusted = tmp_path / "builder-controller"
    subprocess.run(["git", "init", "-q", str(trusted)], check=True)
    subprocess.run(["git", "-C", str(trusted), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-q", "--allow-empty", "-m", "base"], check=True)
    base = subprocess.run(["git", "-C", str(trusted), "rev-parse", "HEAD"],
                          check=True, capture_output=True, text=True).stdout.strip()
    (trusted / "SPEC.md").write_text("# Shot spec\n")
    subprocess.run(["git", "-C", str(trusted), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(trusted), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-q", "-m", "add spec"], check=True)
    head = subprocess.run(["git", "-C", str(trusted), "rev-parse", "HEAD"],
                          check=True, capture_output=True, text=True).stdout.strip()
    aid = store.new_attempt(tid, f"direct/{tid}", str(tmp_path / "builder"), "local", model="test-local-model")
    store.update_attempt(aid, stage="committed", starting_sha=base, commit_sha=head, finished_at="now")
    store.set_state(tid, "publishing")
    engine._write_private(engine.pr_body_path(trusted), "Approved task")
    engine._write_private(engine.review_input_path(trusted), json.dumps({
        "intent": "Approved task", "summary": "Added shot-spec", "assumptions": "none", "verification": "true"}))

    resolved = fleet_settings.ResolvedEngine("opencode", "local", "test-local-model", "http://local")
    worker = isolation.Worker("fleet-direct-review", "http://e", "k", "c", isolation.OPENCODE)
    prompts_seen = []

    def fake_spawn(worker_id, workspace, name, prompt, *args, **kwargs):
        prompts_seen.append(prompt)
        return worker

    with patch.object(eng, "_publication_engine", return_value=resolved), \
            patch.object(eng, "spawn", side_effect=fake_spawn), \
            patch.object(eng, "worker_status", return_value="FINISHED"), \
            patch.object(eng, "finish_worker", side_effect=lambda t, a, s: store.update_attempt(a["id"], status=s, finished_at="now")):
        # 1st attempt starts -> finishes with prose only (no JSON, no file) -> marked verdict-retry, NOT stalled
        eng.step(store.thread(tid))
        rev1 = next(a for a in store.attempts(tid) if a["role"] == "publication-review")
        store.add_events(tid, [{"id": "ev-1", "type": "token", "content": "Everything looks fine to me."}],
                         role="publication-review", piece_id=rev1["piece_id"])
        eng.step(store.thread(tid))
        assert store.thread(tid)["state"] == "publishing"
        assert store.attempt(rev1["id"])["status"] == "verdict-retry"
        # Next step launches 1-shot retry with explicit JSON reminder
        eng.step(store.thread(tid))
        assert len(prompts_seen) == 2
        assert "previous review attempt finished without a valid JSON verdict" in prompts_seen[1]
        # 2nd attempt also finishes with no verdict -> now stalls
        eng.step(store.thread(tid))
        assert store.thread(tid)["state"] == "stalled"
        assert "reviewer verdict invalid" in store.thread(tid)["reason"]
