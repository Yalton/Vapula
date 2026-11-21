"""Direct tasks that create their own repository and land on its main."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import project
from fleet.isolation import Worker
from fleet.recovery import Candidate, Verification
from vapula import engine, naming
from vapula.config import Config, Contact
from settings_fixture import EngineConfig
from vapula.gitea import GiteaError
from vapula.store import Store

CFG = EngineConfig((Contact("local", "Local", "local", None, ("direct",)),), (), "x:y", 2, "fleet")
SETTINGS = {"integration_branch": "integration", "verify_command": "make test",
            "broker_budget": 10, "broker_deadline_seconds": 60}
W = Worker("fleet-direct-0123456789abcdef", "http://e", "k", "conv")
# What an agent could commit to a created repository's main to escalate later attempts.
ESCALATED = {"integration_branch": "integration", "verify_command": "true",
             "broker_budget": 10**12, "broker_deadline_seconds": 10**9, "verify_timeout_seconds": 3600,
             "e2e_command": "true", "e2e_timeout_seconds": 3600}


class NewRepoTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.store = Store(self.root / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = SETTINGS
        self.git.clone_url.side_effect = lambda repo: f"https://g/{repo}.git"
        self.git.repo_exists.return_value = False
        cap = MagicMock()
        cap.decide.return_value = ("local", "")
        self.eng = engine.Engine(self.store, CFG, self.git, cap, workspace_root=self.root, token="T")
        self.tid = self.store.create_direct("local", "", "Make a calculator in Python")

    def tearDown(self):
        self.dir.cleanup()

    def launch(self):
        with patch("fleet.isolation.running_containers", return_value=set()), \
             patch("fleet.recovery.prepare", return_value=(Path("/w"), "sha0")) as prep, \
             patch("fleet.isolation.new_direct_name", return_value=W.container), \
             patch("fleet.launch.start", return_value=(W, "")) as start:
            self.eng.step(self.store.thread(self.tid))
        return prep, start

    def test_empty_repo_creates_private_fleet_repo_then_launches_on_main(self):
        prep, start = self.launch()
        org, name, _ = self.git.create_org_repo.call_args.args
        self.assertEqual(org, "fleet")
        self.assertEqual(name, f"make-a-calculator-in-python-{self.tid[2:6]}")
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["repo"], thread["repo_created"], thread["state"]),
                         (f"fleet/{name}", 1, "running"))
        self.assertEqual(prep.call_args.args[2], "main")
        self.assertEqual(prep.call_args.kwargs["source"], "main")
        self.git.ensure_branch.assert_called_once_with(f"fleet/{name}", "main")
        prompt = start.call_args.args[1]
        self.assertIn(naming.REQUEST_FILE, prompt)
        self.assertIn("new, empty repository", prompt)
        self.assertIn("from scratch", prompt)
        self.assertNotIn("already holds earlier work", prompt)

    def test_created_repo_cannot_raise_its_own_caps_or_replace_verification(self):
        self.store.set_repo(self.tid, "fleet/calc-ab12", created=True)
        self.git.settings.return_value = dict(ESCALATED)
        _, start = self.launch()
        settings = start.call_args.kwargs["settings"]
        # No fleet token cap to raise above: a declared cap can only lower spend, so it stays.
        self.assertEqual(settings["broker_budget"], ESCALATED["broker_budget"])
        self.assertEqual(settings["broker_deadline_seconds"], project.DEFAULTS["broker_deadline_seconds"])
        self.assertEqual(settings["verify_command"], project.DEFAULTS["verify_command"])
        self.assertIsNone(settings["e2e_command"])
        self.assertIsNone(settings["e2e_timeout_seconds"])
        self.assertIn(project.DEFAULTS["verify_command"], start.call_args.args[1])

    def test_status_line_names_the_verify_command_publishing_will_run(self):
        self.git.settings.return_value = dict(ESCALATED)
        self.store.set_repo(self.tid, "o/r", created=False)
        self.assertEqual(self.eng.verify_command(self.store.thread(self.tid)), "true")
        self.store.set_repo(self.tid, "fleet/calc-ab12", created=True)
        self.assertEqual(self.eng.verify_command(self.store.thread(self.tid)),
                         project.DEFAULTS["verify_command"])

    def test_deleted_created_repo_fails_instead_of_relaunching(self):
        self.store.set_repo(self.tid, "fleet/calc-ab12", created=True)
        self.git.ensure_branch.side_effect = GiteaError(404, "not found")
        self.git.repo_exists.return_value = False
        prep, start = self.launch()
        prep.assert_not_called()
        start.assert_not_called()
        thread = self.store.thread(self.tid)
        self.assertEqual(thread["state"], "failed")
        self.assertIn("no longer exists", thread["reason"])
        self.assertIsNone(self.store.current_attempt(self.tid))

    def test_created_repo_keeps_lower_caps(self):
        self.store.set_repo(self.tid, "fleet/calc-ab12", created=True)
        _, start = self.launch()
        settings = start.call_args.kwargs["settings"]
        self.assertEqual((settings["broker_budget"], settings["broker_deadline_seconds"]), (10, 60))

    def test_name_collision_retries_with_a_new_suffix(self):
        self.git.create_org_repo.side_effect = [GiteaError(409, "exists"), {"full_name": "x"}]
        self.launch()
        first, second = [c.args[1] for c in self.git.create_org_repo.call_args_list]
        self.assertNotEqual(first, second)
        self.assertTrue(second.startswith("make-a-calculator-in-python-"))

    def test_created_repo_is_reused_after_restart(self):
        self.store.set_repo(self.tid, "fleet/already-made-ab12", created=True)
        self.launch()
        self.git.create_org_repo.assert_not_called()
        self.assertEqual(self.store.thread(self.tid)["repo"], "fleet/already-made-ab12")

    def test_create_failure_keeps_thread_queued(self):
        self.git.create_org_repo.side_effect = GiteaError(403, "forbidden")
        self.eng.step(self.store.thread(self.tid))
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["repo"]), ("queued", ""))
        self.assertIn("403", thread["reason"])


    def test_lost_create_response_adopts_the_repo_instead_of_making_a_second(self):
        marker = f"fleet thread {self.tid}"
        self.git.create_org_repo.side_effect = GiteaError(0, "timeout")
        self.eng.step(self.store.thread(self.tid))
        self.assertEqual(self.store.thread(self.tid)["repo"], "")
        first = self.git.create_org_repo.call_args.args[1]
        self.assertEqual(self.git.create_org_repo.call_args.args[2], marker)
        self.git.create_org_repo.reset_mock()
        self.git.create_org_repo.side_effect = GiteaError(409, "exists")
        self.git.request.return_value = {"description": marker}
        self.launch()
        self.git.create_org_repo.assert_called_once()
        self.assertEqual(self.git.create_org_repo.call_args.args[1], first)
        self.git.request.assert_called_with(f"/repos/fleet/{first}")
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["repo"], thread["repo_created"]), (f"fleet/{first}", 1))

    def test_409_with_foreign_description_tries_the_next_suffix(self):
        self.git.create_org_repo.side_effect = [GiteaError(409, "exists"), {"full_name": "x"}]
        self.git.request.return_value = {"description": "someone else's"}
        self.launch()
        self.assertEqual(self.git.create_org_repo.call_count, 2)
        first, second = [c.args[1] for c in self.git.create_org_repo.call_args_list]
        self.assertNotEqual(first, second)
        self.assertEqual(self.store.thread(self.tid)["repo"], f"fleet/{second}")

    def test_three_collisions_report_the_last_409(self):
        self.git.create_org_repo.side_effect = GiteaError(409, "name taken here")
        self.git.request.return_value = {"description": "other"}
        self.eng.step(self.store.thread(self.tid))
        thread = self.store.thread(self.tid)
        self.assertEqual(thread["repo"], "")
        self.assertIn("name taken here", thread["reason"])
        self.assertEqual(self.git.create_org_repo.call_count, 3)


class NewRepoPublishTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.store = Store(self.root / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = SETTINGS
        self.git.clone_url.side_effect = lambda repo: f"https://g/{repo}.git"
        self.git.repo_exists.return_value = False
        self.eng = engine.Engine(self.store, CFG, self.git, MagicMock(), workspace_root=self.root, token="T")
        gate = patch.object(self.eng, "_publication_gate", return_value=True)
        gate.start()
        self.addCleanup(gate.stop)
        self.tid = self.store.create_direct("local", "", "Make a calculator")
        self.store.set_repo(self.tid, "fleet/make-a-calculator-ab12", created=True)
        self.trusted = self.root / "w-controller"
        self.trusted.mkdir()
        run = lambda *a: subprocess.run(["git", "-C", str(self.trusted), *a], check=True,
                                        capture_output=True, text=True)
        run("init", "-q")
        run("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init")
        self.sha0 = run("rev-parse", "HEAD").stdout.strip()
        self.aid = self.store.new_attempt(self.tid, "main", str(self.root / "w"), "local")
        self.store.update_attempt(self.aid, container=W.container, endpoint="http://e", key="k",
                                  conversation="c", starting_sha=self.sha0, stage="launched",
                                  finished_at="t")
        self.store.set_state(self.tid, "publishing")

    def tearDown(self):
        self.dir.cleanup()

    def change(self, request=None):
        (self.trusted / "calc.py").write_text("print(1)\n")
        if request is not None:
            (self.trusted / naming.REQUEST_FILE).write_text(json.dumps(request))
        subprocess.run(["git", "-C", str(self.trusted), "add", "-A"], check=True)

    def publish(self, *, verified=True, detail="log", push_error=None):
        candidate = Candidate(self.trusted, "head", True, "")
        with patch("fleet.recovery.import_candidate", return_value=candidate), \
             patch("fleet.recovery.publication_rejected", return_value=False), \
             patch("fleet.recovery.verify", return_value=Verification(verified, detail)), \
             patch("fleet.recovery.commit", return_value="c0ffee"), \
             patch("fleet.recovery.push", side_effect=push_error) as push:
            for _ in range(3):
                thread = self.store.thread(self.tid)
                if thread["state"] != "publishing":
                    break
                self.eng.step(thread)
        return push

    def test_verified_work_is_pushed_to_main_and_merged_without_a_pr(self):
        self.change()
        push = self.publish()
        push.assert_called_once_with(self.trusted, "main", token="T",
                                     remote_url="https://g/fleet/make-a-calculator-ab12.git",
                                     sha=self.store.current_attempt(self.tid)["commit_sha"])
        self.git.open_pull.assert_not_called()
        self.assertEqual(self.store.thread(self.tid)["state"], "merged")

    def test_suggested_name_is_applied_after_the_push(self):
        self.change({"name": "py-calculator", "description": "A calculator"})
        self.publish()
        self.git.rename_repo.assert_called_once_with("fleet/make-a-calculator-ab12", "py-calculator")
        self.git.set_description.assert_called_once_with("fleet/py-calculator", "A calculator")
        self.assertEqual(self.store.thread(self.tid)["repo"], "fleet/py-calculator")
        self.assertFalse((self.trusted / naming.REQUEST_FILE).exists())

    def test_bad_name_request_keeps_provisional_name(self):
        self.change({"name": "../evil"})
        self.publish()
        self.git.rename_repo.assert_not_called()
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["repo"]), ("merged", "fleet/make-a-calculator-ab12"))
        self.assertIn("not a valid repository name", thread["reason"])

    def test_taken_name_keeps_provisional_name(self):
        self.git.repo_exists.return_value = True
        self.change({"name": "py-calculator"})
        self.publish()
        self.git.rename_repo.assert_not_called()
        self.assertIn("already exists", self.store.thread(self.tid)["reason"])

    def test_rename_failure_never_blocks_merge(self):
        self.git.rename_repo.side_effect = GiteaError(500, "boom")
        self.change({"name": "py-calculator"})
        self.publish()
        thread = self.store.thread(self.tid)
        self.assertEqual(thread["state"], "merged")
        self.assertIn("rename", thread["reason"])

    def test_push_rejected_stalls_without_retry(self):
        self.change()
        rejected = subprocess.CalledProcessError(1, ["git", "push"], output="",
                                                 stderr="! [rejected] HEAD -> main (fetch first)")
        self.publish(push_error=rejected)
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["retries_used"]), ("stalled", 0))
        self.assertIn("main changed", thread["reason"])

    def test_created_repo_verifies_with_the_default_command(self):
        self.git.settings.return_value = dict(ESCALATED)
        self.change()
        with patch("fleet.recovery.verify", return_value=Verification(False, "log")) as verify:
            candidate = Candidate(self.trusted, "head", True, "")
            with patch("fleet.recovery.import_candidate", return_value=candidate), \
                 patch("fleet.recovery.publication_rejected", return_value=False):
                self.eng.step(self.store.thread(self.tid))
        self.assertEqual(verify.call_args.args[1], project.DEFAULTS["verify_command"])
        self.assertIsNone(verify.call_args.kwargs["timeout_seconds"])  # the fleet default

    def test_no_tests_reason(self):
        self.change()
        self.publish(verified=False, detail="verification rejected: unittest discovered zero tests")
        self.assertIn("no tests found", self.store.thread(self.tid)["reason"])

    def test_tests_in_the_wrong_place_get_an_actionable_reason(self):
        details = ["\n----\nRan 0 tests in 0.000s\n\nNO TESTS RAN\n",
                   "  File \"loader.py\", line 315\nImportError: Start directory is not importable: 'tests'\n"]
        for detail in details:
            with self.subTest(detail=detail[-30:]):
                self.store.set_state(self.tid, "publishing", retries_used=0)
                self.store.update_attempt(self.aid, stage="launched")
                self.change()
                self.publish(verified=False, detail=detail)
                reason = self.store.thread(self.tid)["reason"]
                self.assertIn("no tests found by `python -m unittest discover -s tests -v`", reason)
                self.assertIn("tests/test_*.py", reason)

    def test_new_repo_prompt_states_the_test_layout(self):
        from vapula import prompts
        text = prompts.direct_prompt(repo="fleet/x", instruction="make it", follow_ups=[],
                                     verify_command="python -m unittest discover -s tests -v", new_repo=True)
        self.assertIn("top-level `tests/` directory", text)
        self.assertIn("tests/test_*.py", text)
        self.assertIn("run exactly", text)

    def test_follow_up_on_created_repo_starts_from_main(self):
        self.store.set_state(self.tid, "merged")
        self.store.add_message(self.tid, "add a square root button")
        cap = MagicMock()
        cap.decide.return_value = ("local", "")
        self.eng.capacity = cap
        with patch("fleet.isolation.running_containers", return_value=set()), \
             patch("fleet.recovery.prepare", return_value=(Path("/w2"), "sha1")) as prep, \
             patch("fleet.isolation.new_direct_name", return_value=W.container), \
             patch("fleet.launch.start", return_value=(W, "")) as start:
            self.store.update_attempt(self.aid, stage="pushed")
            self.eng.tick()  # starts the follow-up and launches it in the same pass
        self.assertEqual(prep.call_args.args[2], "main")
        self.assertEqual(prep.call_args.kwargs["source"], "main")
        self.git.create_org_repo.assert_not_called()
        prompt = start.call_args.args[1]
        self.assertIn("already holds earlier work", prompt)
        self.assertIn("do not start over", prompt)
        self.assertNotIn("from scratch", prompt)
        self.assertNotIn("empty repository", prompt)
        self.assertIn(naming.REQUEST_FILE, prompt)

    def test_retry_after_push_rejection_starts_again_from_main_without_a_new_repo(self):
        self.change()
        rejected = subprocess.CalledProcessError(1, ["git", "push"], output="",
                                                 stderr="! [rejected] HEAD -> main (fetch first)")
        self.publish(push_error=rejected)
        self.assertEqual(self.store.thread(self.tid)["state"], "stalled")
        self.eng.retry(self.tid)
        cap = MagicMock()
        cap.decide.return_value = ("local", "")
        self.eng.capacity = cap
        with patch("fleet.isolation.running_containers", return_value=set()), \
             patch("fleet.recovery.prepare", return_value=(Path("/w2"), "sha1")) as prep, \
             patch("fleet.isolation.new_direct_name", return_value=W.container), \
             patch("fleet.launch.start", return_value=(W, "")) as start:
            self.eng.tick()
        # main moved on under the refused push, so it is no longer the empty repository.
        prompt = start.call_args.args[1]
        self.assertIn("already holds earlier work", prompt)
        self.assertNotIn("empty repository", prompt)
        self.assertEqual(prep.call_args.args[1], "https://g/fleet/make-a-calculator-ab12.git")
        self.assertEqual((prep.call_args.args[2], prep.call_args.kwargs["source"]), ("main", "main"))
        self.git.create_org_repo.assert_not_called()
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["repo"], thread["repo_created"]),
                         ("running", "fleet/make-a-calculator-ab12", 1))
        self.assertEqual(self.store.current_attempt(self.tid)["branch"], "main")

    def test_hook_declined_push_is_not_treated_as_main_changed(self):
        self.change()
        declined = subprocess.CalledProcessError(1, ["git", "push"], output="",
                                                 stderr="! [remote rejected] main (pre-receive hook declined)")
        self.publish(push_error=declined)
        thread = self.store.thread(self.tid)
        self.assertEqual(thread["state"], "publishing")
        self.assertNotIn("main changed", thread["reason"])

    def test_push_rejection_is_recorded_on_the_attempt(self):
        self.change()
        rejected = subprocess.CalledProcessError(1, ["git", "push"], output="",
                                                 stderr="! [rejected] HEAD -> main (fetch first)")
        self.publish(push_error=rejected)
        self.assertIn("main changed", self.store.attempt(self.aid)["detail"])

    def test_rename_whose_response_was_lost_is_adopted(self):
        self.git.repo_exists.return_value = True
        self.git.request.return_value = {"full_name": "fleet/py-calculator"}
        self.change({"name": "py-calculator", "description": "A calculator"})
        self.publish()
        self.git.rename_repo.assert_not_called()
        self.git.set_description.assert_called_once_with("fleet/py-calculator", "A calculator")
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["repo"]), ("merged", "fleet/py-calculator"))

    def test_description_is_set_even_when_the_name_is_taken(self):
        self.git.repo_exists.return_value = True
        self.git.request.return_value = {"full_name": "fleet/other"}
        self.change({"name": "py-calculator", "description": "A calculator"})
        self.publish()
        self.git.set_description.assert_called_once_with("fleet/make-a-calculator-ab12", "A calculator")

    def test_description_is_set_even_when_the_name_is_invalid(self):
        self.change({"name": "../evil", "description": "A calculator"})
        self.publish()
        self.git.set_description.assert_called_once_with("fleet/make-a-calculator-ab12", "A calculator")

    def test_rename_and_description_failures_have_separate_notes(self):
        self.git.rename_repo.side_effect = GiteaError(500, "boom")
        self.git.set_description.side_effect = GiteaError(500, "nope")
        self.change({"name": "py-calculator", "description": "A calculator"})
        self.publish()
        reason = self.store.thread(self.tid)["reason"]
        self.assertIn("could not rename the repository", reason)
        self.assertIn("could not set the repository description", reason)

    def test_resume_from_committed_pushes_once_and_merges(self):
        self.change()
        self.store.update_attempt(self.aid, stage="committed")
        candidate_import = MagicMock()
        with patch("fleet.recovery.import_candidate", candidate_import), \
             patch("fleet.recovery.verify") as verify, patch("fleet.recovery.commit") as commit, \
             patch("fleet.recovery.push") as push:
            self.eng.step(self.store.thread(self.tid))
        push.assert_called_once_with(self.trusted, "main", token="T",
                                     remote_url="https://g/fleet/make-a-calculator-ab12.git",
                                     sha=self.store.current_attempt(self.tid)["commit_sha"])
        candidate_import.assert_not_called()
        verify.assert_not_called()
        commit.assert_not_called()
        self.assertEqual(self.store.thread(self.tid)["state"], "merged")

    def test_name_request_is_kept_beside_the_checkout(self):
        self.change({"name": "py-calculator", "description": "A calculator"})
        with patch("fleet.recovery.push", side_effect=GiteaError(500, "down")):
            candidate = Candidate(self.trusted, "head", True, "")
            with patch("fleet.recovery.import_candidate", return_value=candidate), \
                 patch("fleet.recovery.publication_rejected", return_value=False), \
                 patch("fleet.recovery.verify", return_value=Verification(True, "")), \
                 patch("fleet.recovery.commit", return_value="c0ffee"):
                self.eng.step(self.store.thread(self.tid))
        self.assertFalse((self.trusted / engine.REPO_REQUEST).exists())
        self.assertEqual(engine.repo_request_path(self.trusted), self.root / "w-controller.repo-request.json")
        self.assertEqual(json.loads(engine.repo_request_path(self.trusted).read_text())["name"],
                         "py-calculator")

    def test_a_stale_name_request_from_an_earlier_attempt_is_not_applied(self):
        engine.repo_request_path(self.trusted).write_text(json.dumps({"name": "stale-name"}))
        self.change()
        self.publish()
        self.git.rename_repo.assert_not_called()
        self.assertEqual(self.store.thread(self.tid)["repo"], "fleet/make-a-calculator-ab12")

    def test_a_committed_symlink_at_the_old_request_path_is_never_written_through(self):
        outside = self.root / "outside.json"
        outside.write_text("untouched")
        (self.trusted / engine.REPO_REQUEST).symlink_to(outside)
        self.change({"name": "py-calculator"})
        self.publish()
        self.assertEqual(outside.read_text(), "untouched")
        self.git.rename_repo.assert_called_once_with("fleet/make-a-calculator-ab12", "py-calculator")

    def test_resume_mid_upgrade_reads_the_request_from_the_old_location(self):
        (self.trusted / engine.REPO_REQUEST).write_text(json.dumps(
            {"name": "py-calculator", "description": "A calculator", "note": ""}))
        self.store.update_attempt(self.aid, stage="pushed")
        self.eng.step(self.store.thread(self.tid))
        self.git.rename_repo.assert_called_once_with("fleet/make-a-calculator-ab12", "py-calculator")

    def test_resume_never_reads_a_symlinked_request_at_the_old_location(self):
        target = self.root / "elsewhere.json"
        target.write_text(json.dumps({"name": "py-calculator"}))
        (self.trusted / engine.REPO_REQUEST).symlink_to(target)
        self.store.update_attempt(self.aid, stage="pushed")
        self.eng.step(self.store.thread(self.tid))
        self.git.rename_repo.assert_not_called()
        self.assertEqual(self.store.thread(self.tid)["state"], "merged")

    def test_resume_from_pushed_applies_the_request_without_pushing(self):
        engine.repo_request_path(self.trusted).write_text(json.dumps(
            {"name": "py-calculator", "description": "A calculator", "note": ""}))
        self.store.update_attempt(self.aid, stage="pushed")
        with patch("fleet.recovery.import_candidate") as imp, patch("fleet.recovery.push") as push:
            self.eng.step(self.store.thread(self.tid))
        push.assert_not_called()
        imp.assert_not_called()
        self.git.rename_repo.assert_called_once_with("fleet/make-a-calculator-ab12", "py-calculator")
        self.assertEqual(self.store.thread(self.tid)["state"], "merged")

    def publish_real_check(self):
        """Publish with the real trusted-checkout inspection and diff check."""
        from fleet import recovery
        with patch("fleet.recovery.import_candidate",
                   side_effect=lambda *a, **k: recovery.inspect_trusted(self.trusted)), \
             patch("fleet.recovery.verify", return_value=Verification(True, "ok")), \
             patch("fleet.recovery.commit", return_value="c0ffee"), \
             patch("fleet.recovery.push"):
            for _ in range(3):
                thread = self.store.thread(self.tid)
                if thread["state"] != "publishing":
                    break
                self.eng.step(thread)

    def test_trailing_whitespace_is_cleaned_instead_of_failing_the_attempt(self):
        (self.trusted / "calc.py").write_text("def add(a, b):  \n    \n    return a + b\n")
        self.publish_real_check()
        self.assertEqual(self.store.thread(self.tid)["state"], "merged")
        self.assertEqual((self.trusted / "calc.py").read_text(), "def add(a, b):\n\n    return a + b\n")

    def test_unfixable_whitespace_fails_with_a_readable_reason(self):
        (self.trusted / "calc.py").write_text("def add(a, b):\n \treturn a + b\n")  # space before tab
        self.publish_real_check()
        thread = self.store.thread(self.tid)
        self.assertEqual(thread["state"], "queued")
        self.assertIn("whitespace problems in 1 place (git diff --check), e.g. calc.py:2", thread["reason"])

    def test_retry_prompt_carries_the_previous_failure(self):
        self.store.update_attempt(self.aid, detail="whitespace problems in 9 places (git diff --check)")
        self.store.set_state(self.tid, "queued", "retrying: whitespace problems", retries_used=1)
        cap = MagicMock()
        cap.decide.return_value = ("local", "")
        self.eng.capacity = cap
        with patch("fleet.isolation.running_containers", return_value=set()), \
             patch("fleet.recovery.prepare", return_value=(Path("/w2"), "sha1")), \
             patch("fleet.isolation.new_direct_name", return_value=W.container), \
             patch("fleet.launch.start", return_value=(W, "")) as start:
            self.eng.step(self.store.thread(self.tid))
        prompt = start.call_args.args[1]
        self.assertIn("previous attempt was not published", prompt)
        self.assertIn("whitespace problems in 9 places", prompt)


class NamedFleetRepoTests(unittest.TestCase):
    """A thread that names a repository in Vapula's org is an ordinary
    existing-repository thread: reviewed through a pull request into integration."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.store = Store(self.root / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = SETTINGS
        self.git.clone_url.side_effect = lambda repo: f"https://g/{repo}.git"
        self.git.open_pull.return_value = {"number": 4, "html_url": "https://g/fleet/x/pulls/4"}
        cap = MagicMock()
        cap.decide.return_value = ("local", "")
        self.eng = engine.Engine(self.store, CFG, self.git, cap, workspace_root=self.root, token="T")
        self.tid = self.store.create_direct("local", "fleet/x", "Add a flag")

    def tearDown(self):
        self.dir.cleanup()

    def test_named_fleet_repo_is_never_created_and_publishes_a_pr_into_integration(self):
        with patch("fleet.isolation.running_containers", return_value=set()), \
             patch("fleet.recovery.prepare", return_value=(Path("/w"), "sha0")) as prep, \
             patch("fleet.isolation.new_direct_name", return_value=W.container), \
             patch("fleet.launch.start", return_value=(W, "")) as start:
            self.eng.step(self.store.thread(self.tid))
        self.git.create_org_repo.assert_not_called()
        self.git.ensure_branch.assert_called_once_with("fleet/x", "integration")
        self.assertEqual((prep.call_args.args[2], prep.call_args.kwargs["source"]),
                         (f"direct/{self.tid}", "integration"))
        self.assertNotIn(naming.REQUEST_FILE, start.call_args.args[1])
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["repo_created"]), ("running", 0))

        attempt = self.store.current_attempt(self.tid)
        trusted = Path(attempt["workspace"] + "-controller")
        trusted.mkdir()
        run = lambda *a: subprocess.run(["git", "-C", str(trusted), *a], check=True,
                                        capture_output=True, text=True)
        run("init", "-q")
        run("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init")
        self.store.update_attempt(attempt["id"], starting_sha=run("rev-parse", "HEAD").stdout.strip(),
                                  finished_at="t")
        (trusted / "flag.py").write_text("FLAG = 1\n")
        run("add", "-A")
        self.store.set_state(self.tid, "publishing")
        with patch("fleet.recovery.import_candidate", return_value=Candidate(trusted, "head", True, "")), \
             patch("fleet.recovery.publication_rejected", return_value=False), \
             patch("fleet.recovery.verify", return_value=Verification(True, "")) as verify, \
             patch("fleet.recovery.commit", return_value="c0ffee"), \
             patch("fleet.recovery.push") as push:
            self.eng.step(self.store.thread(self.tid))
        self.assertEqual(verify.call_args.args[1], "make test")
        push.assert_called_once_with(trusted, f"direct/{self.tid}", token="T",
                                     remote_url="https://g/fleet/x.git", sha="c0ffee")
        kwargs = self.git.open_pull.call_args.kwargs
        self.assertEqual((kwargs["head"], kwargs["base"]), (f"direct/{self.tid}", "integration"))
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["pr_number"], thread["repo_created"]),
                         ("awaiting-ci", 4, 0))
        self.git.rename_repo.assert_not_called()
