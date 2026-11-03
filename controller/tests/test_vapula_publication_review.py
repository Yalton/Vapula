"""A direct candidate must receive a fresh-context verdict before its PR."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import isolation, recovery, settings as fleet_settings
from vapula import engine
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
                     ("o/r",), "x:y", 2)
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

    def test_created_repository_cannot_disable_publication_review(self):
        self.store.set_repo(self.tid, "o/r", created=True)
        self.git.settings.return_value["publication_review"] = False
        self.assertTrue(self.eng._settings(self.store.thread(self.tid))["publication_review"])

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
