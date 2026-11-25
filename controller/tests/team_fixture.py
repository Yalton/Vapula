"""A team job on a real Store and LiveConfig, with Docker, git and Gitea faked."""

from __future__ import annotations

import itertools
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fleet.isolation import Worker
from vapula import agents, engine, lead
from vapula.config import Config
from vapula.store import Store
from settings_fixture import sample

SETTINGS = {"integration_branch": "integration", "verify_command": "python -m unittest",
            "broker_budget": 3_000_000, "broker_deadline_seconds": 7200}
TEAM = {"lead": "frontier", "builders": ["local", "codex"], "piece_reviewer": "claude",
        "final_reviewer": "frontier", "max_parallel": 3}


def piece(pid, repo="o/r", builder="local", deps=()):
    return {"id": pid, "repo": repo, "title": f"Piece {pid}", "description": f"build {pid}",
            "acceptance": f"{pid} works", "builder": builder, "depends_on": list(deps)}


def _prepared(workdir, *args, **kwargs):
    (Path(workdir) / ".git").mkdir(parents=True, exist_ok=True)
    return Path(workdir), f"sha-{Path(workdir).name}"


class TeamCase(unittest.TestCase):
    workers = 4
    real_git = False  # True: real clones, commits and pushes; only the verifier container is faked

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        raw = sample()
        for agent in raw["agents"]:
            agent["max_concurrent"] = self.workers
        raw["team"] = dict(TEAM)
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.cfg = agents.LiveConfig(Config((), ("o/r", "o/kit"), "x:y", self.workers), self.root / "fleet.json")
        self.store = Store(self.root / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = SETTINGS
        self.git.clone_url.side_effect = lambda repo: f"https://g/{repo}.git"
        self.git.pull_for_branch.return_value = None
        self.git.review_pull.return_value = None  # no integration -> default-branch review pull request
        numbers = itertools.count(1)
        self.git.open_pull.side_effect = lambda repo, **kw: {"number": (n := next(numbers)),
                                                             "html_url": f"https://g/{repo}/pulls/{n}"}
        self.cap = MagicMock()
        # A pinned contact keeps its provider: engine_for("codex", "claude") would raise.
        self.cap.decide.side_effect = lambda c: (("local", "") if c.tier == "local"
                                                 else (c.provider or "claude", ""))
        self.mirror = None
        self.eng = engine.Engine(self.store, self.cfg, self.git, self.cap, workspace_root=self.root / "ws",
                                 token="T", mirror=self.mirror)
        names = (f"fleet-direct-{i:016x}" for i in itertools.count(1))
        self.status = {}  # attempt id -> terminal status
        self.gated = {}   # attempt id -> engine.Gate
        launch_patch = patch("fleet.launch.start", side_effect=lambda workdir, prompt, provider, **kw:
                             (Worker(kw["name"], "http://e", "k", "conv"), ""))
        faked_git = [
            patch("fleet.recovery.prepare", side_effect=_prepared),
            # A stopped builder's files: none, so a retry starts from a plain checkout.
            patch("fleet.recovery.import_candidate", side_effect=lambda source, workdir, *a, **kw:
                  _prepared(workdir) and None),
            patch("fleet.recovery.commit", side_effect=lambda candidate, message: f"commit-{candidate.workspace.name}"),
            patch("fleet.recovery.push"),
            patch.object(engine.Engine, "gate", lambda eng, attempt, trusted, clone, settings, consume=None, **kwargs:
                         self.gated.get(attempt["id"]) or self.good_gate(trusted, consume)),
        ]
        real_git = [patch("fleet.isolation.verify", return_value=(True, "Ran 1 test\n\nOK"))]
        patches = [
            *(real_git if self.real_git else faked_git),
            patch("fleet.isolation.new_direct_name", side_effect=lambda: next(names)),
            patch("fleet.isolation.running_containers", return_value=set()),
            patch("fleet.isolation.reclaim_candidate"),
            launch_patch,
            patch("fleet.launch.stop_and_revoke"),
            patch("vapula.worker_events.fetch_events", return_value=[]),
            patch.object(engine.Engine, "worker_status", lambda eng, attempt: self.status.get(attempt["id"])),
        ]
        for p in patches:
            started = p.start()
            self.addCleanup(p.stop)
            if p is launch_patch:
                self.launch = started  # tests read launch.start's calls through self.launch
        self.job = self.store.create_team("o/r", "Add co-op mode", dict(TEAM), ["o/r", "o/kit"])

    @staticmethod
    def good_gate(trusted, consume):
        candidate = MagicMock(changed=True, detail="", workspace=Path(trusted))
        Path(trusted).mkdir(parents=True, exist_ok=True)
        return engine.Gate(candidate, consume(Path(trusted)) if consume else None, "", False)

    def tick(self):
        self.eng.team.step(self.store.thread(self.job))

    def thread(self):
        return self.store.thread(self.job)

    def live(self, role, piece_id=""):
        return self.eng.team._live(self.thread(), role, piece_id)

    def woke(self, text):
        """True once *text* is a pending checkpoint, or reached the live lead's state file.

        The lead starts in the tick that adds a checkpoint and takes it, so either may hold it.
        """
        if text in self.store.checkpoints(self.job):
            return True
        attempt = self.live("lead")
        if attempt is None:
            return False
        state = Path(attempt["workspace"]) / lead.STATE_FILE
        return state.is_file() and text in json.loads(state.read_text())["checkpoint"]

    def finish(self, role, piece_id="", files=None, status="FINISHED"):
        attempt = self.live(role, piece_id)
        self.assertIsNotNone(attempt, f"no live {role} {piece_id}")
        for name, data in (files or {}).items():
            path = Path(attempt["workspace"]) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(data if isinstance(data, str) else json.dumps(data))
        self.status[attempt["id"]] = status
        return attempt

    def lead_says(self, *actions):
        self.finish("lead", files={".fleet-lead.json": {"actions": list(actions)}})
        self.tick()

    def review(self, piece_id, verdict, notes=()):
        self.finish("piece-review", piece_id, {".fleet-review.json": {"verdict": verdict, "notes": list(notes)}})
        self.tick()


def git(*args):
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()


class RealGitTeamCase(TeamCase):
    """Real clones, commits and pushes into local bare repositories standing in for Gitea.

    Each repository starts with *seed_files* on its integration branch. With *default_branch*
    set, that branch holds the same commit and is the bare repository's HEAD (Gitea's default).
    """
    real_git = True
    seed_files = {}
    default_branch = ""

    def setUp(self):
        super().setUp()
        identity = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        env = patch.dict(os.environ, identity)
        env.start()
        self.addCleanup(env.stop)
        self.bare = {}
        for repo in ("o/r", "o/kit"):
            seed = self.root / "seed" / repo
            seed.mkdir(parents=True)
            git("-C", str(seed), "init", "-q", "-b", "integration")
            (seed / "README").write_text(repo)
            for name, text in self.seed_files.items():
                (seed / name).parent.mkdir(parents=True, exist_ok=True)
                (seed / name).write_text(text)
            git("-C", str(seed), "add", "-A")
            git("-C", str(seed), "commit", "-q", "-m", "init")
            if self.default_branch:
                git("-C", str(seed), "branch", self.default_branch)
            self.bare[repo] = self.root / "gitea" / f"{repo}.git"
            git("clone", "-q", "--bare", str(seed), str(self.bare[repo]))
            if self.default_branch:
                git("--git-dir", str(self.bare[repo]), "symbolic-ref", "HEAD", f"refs/heads/{self.default_branch}")
        self.git.clone_url.side_effect = lambda repo: str(self.bare[repo])

    def build(self, name, text, piece_id="p1"):
        workspace = Path(self.live("builder", piece_id)["workspace"])
        (workspace / name).parent.mkdir(parents=True, exist_ok=True)
        (workspace / name).write_text(text)
        self.finish("builder", piece_id)
        self.tick()
