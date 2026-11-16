import base64
import io
import json
import os
import subprocess
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from vapula import lead, server, spec_uploads
from team_fixture import TEAM, TeamCase, piece


def upload(name, data):
    return {"name": name, "content_b64": base64.b64encode(data).decode()}


def archive(entries):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as zip_file:
        for name, data in entries:
            zip_file.writestr(name, data)
    return output.getvalue()


class ValidationTests(unittest.TestCase):
    def test_zip_skips_non_text_and_keeps_nested_markdown(self):
        docs, note = spec_uploads.parse([upload("specs.zip", archive([
            ("epics/one.md", "# One"), ("logo.png", b"\x89PNG"),
            (".DS_Store", b"metadata"), ("__MACOSX/._one.md", b"metadata")]))])
        self.assertEqual(docs, {"epics/one.md": "# One"})
        self.assertIn("logo.png", note)
        self.assertIn(".DS_Store", note)
        self.assertIn("__MACOSX", note)

    def test_zip_rejects_traversal_symlink_and_oversize(self):
        with self.assertRaises(spec_uploads.InvalidSpecs):
            spec_uploads.parse([upload("specs.zip", archive([("../secret.md", "bad")]))])
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as zip_file:
            info = zipfile.ZipInfo("link.md")
            info.create_system = 3
            info.external_attr = 0o120777 << 16
            zip_file.writestr(info, "target")
        with self.assertRaises(spec_uploads.InvalidSpecs):
            spec_uploads.parse([upload("specs.zip", output.getvalue())])
        with self.assertRaisesRegex(spec_uploads.InvalidSpecs, "20 MiB"):
            spec_uploads.parse([upload("specs.zip", archive([("large.md", "x" * (spec_uploads.MAX_UNPACKED + 1))]))])

    def test_loose_docs_require_valid_names_and_utf8(self):
        with self.assertRaises(spec_uploads.InvalidSpecs):
            spec_uploads.parse([upload("../../bad.md", b"bad")])
        with self.assertRaises(spec_uploads.InvalidSpecs):
            spec_uploads.parse([upload("good.md", b"ok"), upload("good.md", b"again")])
        with self.assertRaises(spec_uploads.InvalidSpecs):
            spec_uploads.parse([upload("bad.md", b"\xff")])


class ProductionPathTests(TeamCase):
    real_git = True

    def setUp(self):
        super().setUp()
        self.remote = self.root / "remote.git"
        subprocess.run(["git", "init", "--bare", str(self.remote)], check=True, capture_output=True)
        subprocess.run(["git", "--git-dir", str(self.remote), "config", "receive.autogc", "false"],
                       check=True, capture_output=True)
        seed = self.root / "seed"
        subprocess.run(["git", "init", str(seed)], check=True, capture_output=True)
        (seed / "README.md").write_text("# Seed\n")
        (seed / ".gitignore").write_text("docs/specs/\n*.txt\n")
        for args in (["add", "README.md", ".gitignore"], ["-c", "user.name=Test", "-c", "user.email=t@t", "commit", "-m", "seed"],
                     ["branch", "-M", "main"], ["remote", "add", "origin", str(self.remote)],
                     ["push", "origin", "main"], ["push", "origin", "main:integration"]):
            subprocess.run(["git", "-C", str(seed), *args], check=True, capture_output=True)
        subprocess.run(["git", "--git-dir", str(self.remote), "symbolic-ref", "HEAD", "refs/heads/main"],
                       check=True, capture_output=True)
        self.git.clone_url.side_effect = lambda repo: str(self.remote)

    def test_upload_commit_disables_automatic_git_maintenance_without_inherited_config(self):
        real_run = subprocess.run
        commits = []

        def record_git(args, **kwargs):
            if "commit" in args:
                commits.append(args)
            return real_run(args, **kwargs)

        with patch.dict(os.environ, {"GIT_CONFIG_COUNT": "0"}), \
                patch.object(spec_uploads.subprocess, "run", side_effect=record_git):
            sha = spec_uploads.publish({"id": "j-test", "repo": "o/r"},
                                       {"intro.md": "# Intro"}, git=self.git, token="T",
                                       workspace_root=self.root / "ws",
                                       integration_branch="integration")
        self.assertTrue(sha)
        self.assertEqual(len(commits), 1)
        self.assertIn("maintenance.auto=false", commits[0])

    def test_api_upload_is_first_job_commit_and_lead_reads_it(self):
        app = server.App(self.cfg, self.store, self.eng, wake=MagicMock(), ui_dir=None,
                         can_write=lambda repo: repo.startswith("o/"), settings_path=self.root / "fleet.json")
        app.sessions.add("test-session")
        headers = {"Cookie": "fm_session=test-session", "Content-Type": "application/json"}
        payload = {"kind": "team", "instruction": "Build from specs", "repos": ["o/r", "o/kit"],
                   "spec_uploads": [upload("specs.zip", archive([("epic.md", "# Epic\r\n"),
                                                                  ("requirements.txt", "Text\r\n"),
                                                                  ("résumé.md", "# Résumé\n"),
                                                                  ("image.png", b"PNG")]))]}
        status, _, raw = app.handle("POST", "/api/threads", headers, json.dumps(payload).encode())
        self.assertEqual(status, 201, raw)
        data = json.loads(raw)
        job_id = data["thread"]["id"]
        self.assertIn("image.png", data["spec_upload_note"])
        self.eng.team.step(self.store.thread(job_id))
        job = self.store.thread(job_id)
        self.assertEqual(job["state"], "leading")
        specs_sha = self.store.team_specs(job_id)["commit_sha"]
        self.assertTrue(specs_sha)
        stored = subprocess.run(["git", "--git-dir", str(self.remote), "show",
                                 f"integration:docs/specs/{job_id}/epic.md"],
                                check=True, capture_output=True, text=True).stdout
        self.assertEqual(stored, "# Epic\n")
        self.assertEqual(subprocess.run(["git", "--git-dir", str(self.remote), "show",
                                         f"integration:docs/specs/{job_id}/requirements.txt"],
                                        check=True, capture_output=True, text=True).stdout, "Text\n")
        self.assertEqual(subprocess.run(["git", "--git-dir", str(self.remote), "show",
                                         f"integration:docs/specs/{job_id}/résumé.md"],
                                        check=True, capture_output=True, text=True).stdout, "# Résumé\n")
        attempt = self.eng.team._live(job, "lead")
        state = json.loads((Path(attempt["workspace"]) / lead.STATE_FILE).read_text())
        self.assertIn(f"docs/specs/{job_id}/", state["request"])
        self.assertEqual((Path(attempt["workspace"]) / "docs/specs" / job_id / "epic.md").read_text(), "# Epic\n")
        self.assertEqual(subprocess.run(["git", "--git-dir", str(self.remote), "rev-list", "--count",
                                         "main..integration"], check=True, capture_output=True,
                                        text=True).stdout.strip(), "1")
        self.eng.team.step(self.store.thread(job_id))
        self.assertEqual(self.store.team_specs(job_id)["commit_sha"], specs_sha)
        other = self.root / "other"
        subprocess.run(["git", "clone", "-b", "integration", str(self.remote), str(other)],
                       check=True, capture_output=True)
        (other / "OTHER.md").write_text("later\n")
        for args in (["add", "OTHER.md"], ["-c", "user.name=Test", "-c", "user.email=t@t", "commit", "-m", "later"],
                     ["push", "origin", "integration"]):
            subprocess.run(["git", "-C", str(other), *args], check=True, capture_output=True)
        self.assertEqual(spec_uploads.publish(job, {"epic.md": "# Epic\r\n", "requirements.txt": "Text\r\n",
                                                      "résumé.md": "# Résumé\n"},
                                              git=self.git, token="T", workspace_root=self.root / "ws",
                                              integration_branch="integration"), specs_sha)
        self.job = job_id
        self.lead_says({"add_pieces": [piece("p1", "o/kit", "codex")]})
        builder = self.live("builder", "p1")
        self.assertIsNotNone(builder)
        spec_path = f".fleet-repos/o__r/docs/specs/{job_id}/résumé.md"
        self.assertEqual((Path(builder["workspace"]) / spec_path).read_text(), "# Résumé\n")
        self.assertIn(f"Read the Markdown/text specs relevant to this work at .fleet-repos/o__r/docs/specs/{job_id}/.",
                      self.launch.call_args.args[1])
        self.finish("builder", "p1", files={"feature.py": "VALUE = 1\n"})
        self.tick()
        reviewer = self.live("piece-review", "p1")
        self.assertIsNotNone(reviewer)
        self.assertEqual((Path(reviewer["workspace"]) / spec_path).read_text(), "# Résumé\n")
        self.assertIn(f".fleet-repos/o__r/docs/specs/{job_id}/", self.launch.call_args.args[1])

    def test_invalid_upload_type_is_http_400(self):
        app = server.App(self.cfg, self.store, self.eng, wake=MagicMock(), ui_dir=None,
                         can_write=lambda repo: repo.startswith("o/"), settings_path=self.root / "fleet.json")
        app.sessions.add("test-session")
        payload = {"kind": "team", "instruction": "Build", "repos": ["o/r"],
                   "spec_uploads": [{"name": None, "content_b64": ""}]}
        status, _, raw = app.handle("POST", "/api/threads",
                                    {"Cookie": "fm_session=test-session", "Content-Type": "application/json"},
                                    json.dumps(payload).encode())
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(raw)["field"], "spec_uploads")

    def test_repository_symlink_cannot_redirect_spec_commit(self):
        outside = self.root / "outside"
        outside.mkdir()
        seed = self.root / "seed"
        (seed / "docs").symlink_to(outside, target_is_directory=True)
        for args in (["add", "docs"], ["-c", "user.name=Test", "-c", "user.email=t@t", "commit", "-m", "link"],
                     ["push", "origin", "HEAD:integration"]):
            subprocess.run(["git", "-C", str(seed), *args], check=True, capture_output=True)
        with self.assertRaisesRegex(RuntimeError, "repository symlink"):
            spec_uploads.publish({"id": "j-test", "repo": "o/r"}, {"intro.md": "# Intro"},
                                 git=self.git, token="T", workspace_root=self.root / "ws",
                                 integration_branch="integration")
        self.assertFalse((outside / "specs").exists())


class PromptTests(TeamCase):
    def setUp(self):
        super().setUp()
        self.job = self.store.create_team("o/r", "Build from specs", dict(TEAM), ["o/r", "o/kit"],
                                          spec_uploads_json=json.dumps({"brief.md": "# Brief"}))
        self.store.set_team_specs_commit(self.job, "already-published")

    def test_builder_piece_and_final_review_see_main_repo_specs(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1", "o/kit", "codex")]})
        builder = self.live("builder", "p1")
        self.assertIsNotNone(builder)
        self.assertIn(f".fleet-repos/o__r/docs/specs/{self.job}/", self.launch.call_args.args[1])
        self.assertNotIn(".fleet-repos/.fleet-repos", self.launch.call_args.args[1])
        self.assertTrue((Path(builder["workspace"]) / ".fleet-repos" / "o__r" / ".git").is_dir())
        self.finish("builder", "p1")
        self.tick()
        reviewer = self.live("piece-review", "p1")
        self.assertIsNotNone(reviewer, (self.thread()["reason"], self.store.piece(self.job, "p1")))
        self.assertIn(f".fleet-repos/o__r/docs/specs/{self.job}/", self.launch.call_args.args[1])
        self.assertNotIn(".fleet-repos/.fleet-repos", self.launch.call_args.args[1])
        self.assertTrue((Path(reviewer["workspace"]) / ".fleet-repos" / "o__r" / ".git").is_dir())
        self.review("p1", "approve")
        self.git.pull.return_value = {"state": "open", "merged": True}
        self.tick()
        self.eng.team._start_final(self.thread(), TEAM, self.cfg.settings())
        self.assertIsNotNone(self.live("final-review"), (self.thread()["state"], self.thread()["reason"]))
        self.assertIn(f"docs/specs/{self.job}/", self.launch.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
