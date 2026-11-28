"""bin/sync-fleet-skills: AgentSkills -> fleet-skills copy, against local git repos."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[2] / "bin" / "sync-fleet-skills"
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
    # Never the developer's real ~/.config/vapula/client.env.
    "VAPULA_CLIENT_CONFIG": "/nonexistent/vapula-tests/client.env",
    "FLEET_SKILLS_REPO": "", "FLEET_SKILLS_GITEA_REPO": "example-owner/fleet-skills",
}


def load():
    loader = importlib.machinery.SourceFileLoader("sync_fleet_skills", str(SCRIPT))
    spec = importlib.util.spec_from_loader("sync_fleet_skills", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout


def write(root: Path, files: dict):
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


class SyncTests(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, GIT_ENV)
        env.start()
        self.addCleanup(env.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.mod = load()
        self.skills = ("alpha", "beta")

        self.source = self.tmp / "AgentSkills"
        self.source.mkdir()
        git(self.source, "init", "-q", "-b", "master")
        write(self.source, {
            "alpha/SKILL.md": "alpha v2\n", "alpha/new.md": "added\n",
            "beta/SKILL.md": "beta\n",
            "interactive/SKILL.md": "needs a person\n",
        })
        git(self.source, "add", "-A")
        git(self.source, "commit", "-q", "-m", "edit alpha")

        # fleet-skills: a bare remote seeded with older alpha, plus a file
        # AgentSkills has since deleted, and a fleet-only file outside the list.
        self.remote = self.tmp / "fleet-skills.git"
        git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.remote))
        seed = self.tmp / "seed"
        git(self.tmp, "clone", "-q", str(self.remote), str(seed))
        git(seed, "switch", "-q", "-c", "main")
        write(seed, {"alpha/SKILL.md": "alpha v1\n", "alpha/gone.md": "deleted upstream\n",
                     "beta/SKILL.md": "beta\n", "README.md": "fleet\n"})
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "seed")
        git(seed, "push", "-q", "origin", "main")

        self.tea_log = self.tmp / "tea.log"
        tea = self.tmp / "tea"
        tea.write_text(textwrap.dedent(f"""\
            #!/bin/sh
            printf '%s\\n' "$@" > {self.tea_log}
            echo "https://gitea.example/example-owner/fleet-skills/pulls/9"
        """))
        tea.chmod(0o755)
        self.tea = str(tea)

    def sync(self, dry_run=False):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"TEA_BIN": self.tea}), \
                redirect_stdout(out), redirect_stderr(err):
            try:
                rc = self.mod.sync(self.source, str(self.remote), dry_run, skills=self.skills)
            except self.mod.SyncError as exc:
                return 1, out.getvalue(), str(exc)
        return rc, out.getvalue(), err.getvalue()

    def remote_branches(self):
        return git(self.remote, "for-each-ref", "--format=%(refname:short)", "refs/heads").split()

    def test_dry_run_summarises_and_pushes_nothing(self):
        rc, out, _ = self.sync(dry_run=True)
        self.assertEqual(rc, 0)
        for name in ("alpha/SKILL.md", "alpha/new.md", "alpha/gone.md"):
            self.assertIn(name, out)
        self.assertNotIn("beta", out)
        self.assertIn("dry run", out)
        self.assertEqual(self.remote_branches(), ["main"])
        self.assertFalse(self.tea_log.exists())

    def test_sync_pushes_a_branch_with_only_listed_skills_and_opens_a_pr(self):
        rc, out, _ = self.sync()
        self.assertEqual(rc, 0)
        self.assertIn("pulls/9", out)
        head = git(self.source, "rev-parse", "HEAD").strip()
        branch = f"sync/agentskills-{head[:12]}"
        self.assertIn(branch, self.remote_branches())
        files = git(self.remote, "ls-tree", "-r", "--name-only", branch).split()
        self.assertEqual(sorted(files), ["README.md", "alpha/SKILL.md", "alpha/new.md",
                                         "beta/SKILL.md"])
        self.assertEqual(git(self.remote, "show", f"{branch}:alpha/SKILL.md"), "alpha v2\n")
        self.assertIn(head, git(self.remote, "log", "-1", "--format=%B", branch))
        tea_args = self.tea_log.read_text().split("\n")
        self.assertEqual(tea_args[:8], ["pulls", "create", "--repo", "example-owner/fleet-skills",
                                        "--base", "main", "--head", branch])

    def test_nothing_to_do_when_fleet_skills_already_matches(self):
        self.sync()
        git(self.tmp, "clone", "-q", str(self.remote), "merge")
        merge = self.tmp / "merge"
        git(merge, "merge", "-q", "--ff-only",
            f"origin/sync/agentskills-{git(self.source, 'rev-parse', 'HEAD')[:12]}")
        git(merge, "push", "-q", "origin", "main")
        self.tea_log.unlink()
        rc, out, _ = self.sync()
        self.assertEqual(rc, 0)
        self.assertIn("nothing to do", out)
        self.assertFalse(self.tea_log.exists())

    def test_uncommitted_change_in_a_listed_skill_is_refused(self):
        write(self.source, {"beta/extra.md": "untracked\n"})
        rc, _, err = self.sync(dry_run=True)
        self.assertEqual(rc, 1)
        self.assertIn("beta/extra.md", err)

    def test_dirt_outside_the_listed_skills_is_ignored_and_never_copied(self):
        write(self.source, {"interactive/SKILL.md": "edited\n", "stray.txt": "x\n"})
        rc, out, _ = self.sync(dry_run=True)
        self.assertEqual(rc, 0)
        self.assertNotIn("interactive", out)
        self.assertNotIn("stray", out)

    def test_fleet_global_instructions_are_synced_when_present(self):
        write(self.source, {"global-instructions/extra/fleet.md": "# Fleet Rules\nProper fix over hack.\n"})
        git(self.source, "add", "global-instructions/extra/fleet.md")
        git(self.source, "commit", "-q", "-m", "add fleet instructions")
        rc, out, _ = self.sync()
        self.assertEqual(rc, 0)
        head = git(self.source, "rev-parse", "HEAD").strip()
        branch = f"sync/agentskills-{head[:12]}"
        self.assertEqual(
            git(self.remote, "show", f"{branch}:FLEET_INSTRUCTIONS.md"),
            "# Fleet Rules\nProper fix over hack.\n",
        )

    def test_fleet_instructions_loader_reads_synced_file_into_prompts(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from fleet import isolation
        from vapula import prompts
        skills_dir = self.tmp / "skills"
        skills_dir.mkdir()
        (skills_dir / "FLEET_INSTRUCTIONS.md").write_text("# Fleet Rules\nUse US Central time.\n")
        with mock.patch.dict(os.environ, {"FLEET_SKILLS_REPO": "git@example:agents/fleet-skills.git",
                                          "FLEET_SKILLS_DIR": str(skills_dir)}):
            self.assertIn("Use US Central time.", isolation.fleet_instructions())
            dp = prompts.direct_prompt(repo="o/r", instruction="do x", follow_ups=(), verify_command="pytest")
            self.assertIn("Use US Central time.", dp)
            bp = prompts.bead_prompt(repo="o/r", task_line="t", bead={"title": "b", "description": "d", "acceptance": "a"},
                                     n=1, total=1, done_titles=(), verify_command="pytest", new_repo=False,
                                     follow_ups=(), previous_failure="")
            self.assertIn("Use US Central time.", bp)

    def test_a_listed_skill_missing_from_agentskills_is_refused(self):
        self.skills = ("alpha", "beta", "absent")
        rc, _, err = self.sync(dry_run=True)
        self.assertEqual(rc, 1)
        self.assertIn("absent", err)
        self.assertEqual(self.remote_branches(), ["main"])

    def test_cli_dry_run(self):
        result = subprocess.run([sys.executable, str(SCRIPT), str(self.source), "--fleet-skills",
                                 str(self.remote), "--dry-run"], text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        # The real list names skills this fixture lacks.
        self.assertEqual(result.returncode, 1)
        self.assertIn("not committed in AgentSkills", result.stderr)
        self.assertIn("pre-landing-review", result.stderr)

    def test_without_a_gitea_repository_nothing_is_pushed(self):
        with mock.patch.dict(os.environ, {"FLEET_SKILLS_GITEA_REPO": ""}):
            rc, _, err = self.sync()
        self.assertEqual(rc, 1)
        self.assertIn("FLEET_SKILLS_GITEA_REPO", err)
        self.assertEqual(self.remote_branches(), ["main"])

    def test_cli_needs_a_fleet_skills_repository(self):
        result = subprocess.run([sys.executable, str(SCRIPT), str(self.source), "--dry-run"], text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(result.returncode, 2)
        self.assertIn("FLEET_SKILLS_REPO", result.stderr)
        self.assertIn("client.env", result.stderr)

    def test_cli_reads_fleet_skills_repo_from_client_env(self):
        config = self.tmp / "client.env"
        config.write_text(f"# fleet\nFLEET_SKILLS_REPO = {self.remote}\n")
        with mock.patch.dict(os.environ, {"VAPULA_CLIENT_CONFIG": str(config)}):
            result = subprocess.run([sys.executable, str(SCRIPT), str(self.source), "--dry-run"], text=True,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(result.returncode, 1)  # It got as far as the real skill list.
        self.assertIn("not committed in AgentSkills", result.stderr)


class GiteaRepoTests(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {"VAPULA_CLIENT_CONFIG": "/nonexistent/vapula-tests/client.env",
                                           "FLEET_SKILLS_GITEA_REPO": ""})
        env.start()
        self.addCleanup(env.stop)
        self.mod = load()

    def test_owner_and_name_come_from_the_clone_url(self):
        for url in ("git@gitea.example.net:example-owner/fleet-skills.git",
                    "git@gitea.example.net:example-owner/fleet-skills",
                    "ssh://git@gitea.example.net/example-owner/fleet-skills.git",
                    "ssh://git@gitea.example.net:2222/example-owner/fleet-skills",
                    "https://gitea.example.net/example-owner/fleet-skills.git",
                    "https://gitea.example.net/example-owner/fleet-skills/"):
            self.assertEqual(self.mod.gitea_repo(url), "example-owner/fleet-skills", url)

    def test_a_local_path_needs_the_override(self):
        with self.assertRaisesRegex(self.mod.SyncError, "FLEET_SKILLS_GITEA_REPO"):
            self.mod.gitea_repo("/srv/git/fleet-skills.git")
        with mock.patch.dict(os.environ, {"FLEET_SKILLS_GITEA_REPO": "other/skills"}):
            self.assertEqual(self.mod.gitea_repo("/srv/git/fleet-skills.git"), "other/skills")


if __name__ == "__main__":
    unittest.main()
