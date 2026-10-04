# Messenger New Repositories Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A direct task with an empty repository field creates a private repository in the Gitea org `fleet` and lands the agent's verified work on its `main`; any repository the bot can write to is accepted.

**Architecture:** The engine gains a "created repository" path beside the existing pull-request path. A thread with an empty `repo` gets a repository created at launch (provisional name, `auto_init`, `main`), recorded with `repo_created = 1` before anything else. Created-repository threads use `main` as branch and base, push straight to `main` after verification, apply an agent-suggested name after the push, and go to `merged`. Naming rules live in a new small module. The server drops the hand-kept allowlist.

**Tech Stack:** Python 3 standard library; existing `fleet.recovery`, `fleet.launch`; React UI; Playwright.

**Spec:** `docs/superpowers/specs/2026-10-02-messenger-new-repos-design.md` (builds on `docs/superpowers/specs/2026-10-02-fleet-messenger-design.md`)

## Global Constraints

- Python standard library only. Tests are `unittest` files in `OpenHands/devhost/`; run from there. Full suite: `python3 -m unittest discover -q` (545 OK at the start of this plan).
- New repositories: Gitea org from `messenger.json` key `new_repo_org`, default `fleet`; always `private: true`, `auto_init: true`, `default_branch: "main"`.
- Provisional name: instruction slugged to `[a-z0-9-]`, at most 40 characters, then `-` and the first 4 hex characters of the thread id after `d-`. Collision: retry with 4 random hex characters, at most 3 attempts in total.
- Suggested-name rule: `^[a-z0-9][a-z0-9-]{1,48}[a-z0-9]$`; description at most 200 characters.
- `.fleet-repo.json` is read with at most 4096 bytes, never followed through a symlink, removed whatever it is, never committed.
- Direct pushes go to `main` only for threads with `repo_created = 1`, never forced.
- Workers gain no credentials or forge tools.
- The Gitea token never appears in a reason, log line, or response.
- The messenger reads its token from `FLEET_GITEA_TOKEN_FILE`; the unit sets it to `%h/.config/agent-fleet/messenger-gitea-token`.
- Commits: messages end with `Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>` after a blank line. No push or deploy without the owner's go-ahead (Task 6).

## Review Focus

1. **Restart between repository creation and launch.** The thread must reuse the recorded repository, never create a second one. Pinned in Task 4 (`test_created_repo_is_reused_after_restart`).
2. **A follow-up on a created repository after the owner edited `main` in Gitea.** The new attempt starts from the current `main`, so its push is a fast-forward; only a concurrent change rejects it, and that stalls rather than overwrites. Pinned in Task 4 (`test_push_rejected_stalls_without_retry`, `test_follow_up_on_created_repo_starts_from_main`).
3. **A hostile or odd `.fleet-repo.json`** (huge, a symlink, a directory, invalid JSON, a name with `/` or `..`, a name that already exists). The repository keeps its provisional name and the push still happens. Pinned in Task 2 (`test_read_request_rejects_bad_input`) and Task 4 (`test_bad_name_request_keeps_provisional_name`).
4. **An instruction with no usable letters** ("???" or emoji only). The provisional name must still be valid. Pinned in Task 2 (`test_provisional_name_falls_back`).
5. **An existing repository the bot cannot write to.** Refused at creation with a clear reason; the old allowlist message is gone. Pinned in Task 5 (`test_unwritable_repo_is_refused`).

---

## File Structure

```
OpenHands/devhost/
  messenger/config.py        # new_repo_org; repos optional
  messenger/store.py         # repo_created column + migration; set_repo()
  messenger/naming.py        # NEW: provisional_name, valid_name, read_request
  messenger/gitea.py         # create_org_repo, rename_repo, set_description
  messenger/prompts.py       # new-repository prompt variant
  messenger/engine.py        # created-repository path in _launch/_on_publishing/_branch
  messenger/server.py        # empty repo allowed; writable check only; repo_created in JSON
  fleet-messenger.service    # FLEET_GITEA_TOKEN_FILE
  messenger-ui/src/NewTask.tsx, Threads.tsx, ThreadView.tsx, api.ts
  test_messenger_config.py, test_messenger_store.py, test_messenger_naming.py (NEW),
  test_messenger_gitea.py, test_messenger_engine_newrepo.py (NEW), test_messenger_server.py,
  test_deploy.py, messenger-ui/tests/messenger.spec.ts
```

---

### Task 1: Config and store

**Files:**
- Modify: `OpenHands/devhost/messenger/config.py`
- Modify: `OpenHands/devhost/messenger/store.py`
- Test: `OpenHands/devhost/test_messenger_config.py`, `OpenHands/devhost/test_messenger_store.py`

**Interfaces:**
- Produces:
  - `Config` gains a last field `new_repo_org: str = "fleet"`. `repos` stays as a field (existing tests construct `Config(contacts, repos, password, workers)` positionally) but `load` no longer requires it: missing → `()`, present → validated as before.
  - `new_repo_org` must match `^[A-Za-z0-9_.-]+$`, else `ConfigError`.
  - Threads table gains `repo_created INTEGER NOT NULL DEFAULT 0`. `Store.__init__` adds the column to an existing database when `PRAGMA table_info(threads)` lacks it.
  - `Store.create_direct(contact, repo, instruction)` accepts `repo == ""`.
  - `Store.set_repo(thread_id, repo, *, created) -> None` sets `repo`, sets `repo_created = 1` when `created` is true (never back to 0), bumps the version, raises `KeyError` for an unknown thread.

- [ ] **Step 1: Write failing tests**

Add to `test_messenger_config.py` (class `ConfigTests`):

```python
    def test_repos_optional_and_org_default(self):
        data = json.loads(json.dumps(self.good))
        del data["repos"]
        loaded = config.load(write(data))
        self.assertEqual(loaded.repos, ())
        self.assertEqual(loaded.new_repo_org, "fleet")
        data["new_repo_org"] = "agents"
        self.assertEqual(config.load(write(data)).new_repo_org, "agents")

    def test_bad_org_rejected(self):
        data = json.loads(json.dumps(self.good))
        data["new_repo_org"] = "a/b"
        with self.assertRaises(config.ConfigError):
            config.load(write(data))
```

Add to `test_messenger_store.py` (class `StoreTests`):

```python
    def test_new_repo_thread_then_set_repo(self):
        tid = self.store.create_direct("local", "", "make a calculator")
        thread = self.store.thread(tid)
        self.assertEqual((thread["repo"], thread["repo_created"]), ("", 0))
        mark = thread["version"]
        self.store.set_repo(tid, "fleet/calc-ab12", created=True)
        thread = self.store.thread(tid)
        self.assertEqual((thread["repo"], thread["repo_created"]), ("fleet/calc-ab12", 1))
        self.assertGreater(thread["version"], mark)
        self.store.set_repo(tid, "fleet/py-calculator", created=False)
        self.assertEqual(self.store.thread(tid)["repo_created"], 1)
        with self.assertRaises(KeyError):
            self.store.set_repo("d-missing", "x/y", created=True)

    def test_existing_database_gains_repo_created(self):
        import sqlite3
        path = Path(self.dir.name) / "old.db"
        db = sqlite3.connect(path)
        db.executescript(SCHEMA_WITHOUT_REPO_CREATED)
        db.commit()
        db.close()
        store = Store(path)
        tid = store.create_direct("local", "", "x")
        self.assertEqual(store.thread(tid)["repo_created"], 0)
```

and at module level of `test_messenger_store.py`:

```python
from messenger import store as store_module

SCHEMA_WITHOUT_REPO_CREATED = store_module.SCHEMA.replace(
    "  followups INTEGER NOT NULL DEFAULT 0, pr_number INTEGER, pr_url TEXT,\n"
    "  repo_created INTEGER NOT NULL DEFAULT 0,\n",
    "  followups INTEGER NOT NULL DEFAULT 0, pr_number INTEGER, pr_url TEXT,\n")
```

- [ ] **Step 2: Run to verify failure**

Run: `cd OpenHands/devhost && python3 -m unittest test_messenger_config test_messenger_store -v`
Expected: the new tests fail (`KeyError: 'repos'`/`AttributeError: new_repo_org`/`no such column: repo_created`).

- [ ] **Step 3: Implement**

`config.py`:

```python
ORG = re.compile(r"^[A-Za-z0-9_.-]+$")


@dataclass(frozen=True)
class Config:
    contacts: tuple[Contact, ...]
    repos: tuple[str, ...]
    password_scrypt: str
    max_direct_workers: int
    new_repo_org: str = "fleet"
```

In `load`, replace the `repos` block and the return:

```python
    repos = raw.get("repos", [])
    if not isinstance(repos, list) or any(not isinstance(r, str) or not REPO.match(r) for r in repos):
        raise ConfigError("repos must be a list of owner/name")
    org = raw.get("new_repo_org", "fleet")
    if not isinstance(org, str) or not ORG.match(org):
        raise ConfigError("new_repo_org must be a Gitea org name")
    ...
    return Config(contacts, tuple(repos), stored, workers, org)
```

Update the module docstring's first line to "Messenger configuration: who the contacts are, where new repositories go, and the owner's login hash."

`store.py`: in `SCHEMA`, change the threads line

```
  followups INTEGER NOT NULL DEFAULT 0, pr_number INTEGER, pr_url TEXT,
```

to

```
  followups INTEGER NOT NULL DEFAULT 0, pr_number INTEGER, pr_url TEXT,
  repo_created INTEGER NOT NULL DEFAULT 0,
```

After `db.executescript(SCHEMA)` in `__init__`:

```python
            columns = {row[1] for row in db.execute("PRAGMA table_info(threads)")}
            if "repo_created" not in columns:
                db.execute("ALTER TABLE threads ADD COLUMN repo_created INTEGER NOT NULL DEFAULT 0")
```

New method:

```python
    def set_repo(self, thread_id, repo, *, created):
        with closing(self._connect()) as db, db:
            if db.execute("SELECT 1 FROM threads WHERE id = ?", (thread_id,)).fetchone() is None:
                raise KeyError(thread_id)
            v = self._bump(db)
            db.execute("UPDATE threads SET repo = ?, repo_created = MAX(repo_created, ?),"
                       " updated_at = ?, version = ? WHERE id = ?",
                       (repo, 1 if created else 0, now(), v, thread_id))
```

- [ ] **Step 4: Run tests**

Run: `python3 -m unittest test_messenger_config test_messenger_store -v && python3 -m unittest discover -q`
Expected: all pass; suite OK.

- [ ] **Step 5: Commit**

```bash
git add messenger/config.py messenger/store.py test_messenger_config.py test_messenger_store.py
git commit -F - <<'EOF'
feat: let messenger threads start without a repository

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>
EOF
```

---

### Task 2: Naming rules (`messenger/naming.py`)

**Files:**
- Create: `OpenHands/devhost/messenger/naming.py`
- Test: `OpenHands/devhost/test_messenger_naming.py`

**Interfaces:**
- Produces:
  - `naming.REQUEST_FILE = ".fleet-repo.json"`
  - `naming.provisional_name(instruction: str, suffix: str) -> str`
  - `naming.valid_name(name: object) -> bool`
  - `naming.read_request(workspace: Path) -> tuple[str | None, str | None, str]` returning `(name, description, note)`; always removes whatever is at the path; `note` explains a rejection ("" when accepted or absent).

- [ ] **Step 1: Write failing tests**

```python
"""Names for repositories the messenger creates."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from messenger import naming


class NamingTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def write(self, data):
        (self.root / naming.REQUEST_FILE).write_text(data if isinstance(data, str) else json.dumps(data))

    def test_provisional_name_slugs_and_suffixes(self):
        name = naming.provisional_name("Make a Calculator in Python, please!", "3f2a")
        self.assertEqual(name, "make-a-calculator-in-python-please-3f2a")
        self.assertTrue(naming.valid_name(name))
        long = naming.provisional_name("word " * 40, "abcd")
        self.assertLessEqual(len(long), 45)
        self.assertTrue(naming.valid_name(long))

    def test_provisional_name_falls_back(self):
        for text in ("???", "🙂🙂", "", "---"):
            with self.subTest(text=text):
                name = naming.provisional_name(text, "beef")
                self.assertEqual(name, "project-beef")
                self.assertTrue(naming.valid_name(name))

    def test_valid_name(self):
        for good in ("py-calculator", "abc", "a1-b2"):
            self.assertTrue(naming.valid_name(good), good)
        for bad in ("A", "ab", "-abc", "abc-", "a/b", "..", "x" * 51, "has space", 7, None, "Upper"):
            self.assertFalse(naming.valid_name(bad), bad)

    def test_read_request_accepts_and_removes(self):
        self.write({"name": "py-calculator", "description": "A calculator"})
        self.assertEqual(naming.read_request(self.root), ("py-calculator", "A calculator", ""))
        self.assertFalse((self.root / naming.REQUEST_FILE).exists())

    def test_read_request_absent(self):
        self.assertEqual(naming.read_request(self.root), (None, None, ""))

    def test_read_request_rejects_bad_input(self):
        cases = {
            "not json": "{",
            "not an object": [1, 2],
            "bad name": {"name": "../evil"},
            "huge": "x" * 10000,
        }
        for label, data in cases.items():
            with self.subTest(label):
                self.write(data)
                name, desc, note = naming.read_request(self.root)
                self.assertIsNone(name)
                self.assertTrue(note)
                self.assertFalse((self.root / naming.REQUEST_FILE).exists())

    def test_read_request_never_follows_symlinks_or_dirs(self):
        target = self.root / "secret.json"
        target.write_text(json.dumps({"name": "stolen-name"}))
        os.symlink(target, self.root / naming.REQUEST_FILE)
        self.assertEqual(naming.read_request(self.root)[0], None)
        self.assertFalse((self.root / naming.REQUEST_FILE).is_symlink())
        self.assertTrue(target.exists())
        (self.root / naming.REQUEST_FILE).mkdir()
        self.assertEqual(naming.read_request(self.root)[0], None)
        self.assertFalse((self.root / naming.REQUEST_FILE).exists())

    def test_description_is_capped(self):
        self.write({"name": "abc", "description": "d" * 500})
        self.assertEqual(len(naming.read_request(self.root)[1]), 200)
```

- [ ] **Step 2: Run to verify failure**

Run: `python3 -m unittest test_messenger_naming -v`
Expected: `ImportError: cannot import name 'naming'`.

- [ ] **Step 3: Implement**

```python
"""Names for repositories the messenger creates.

A new repository starts with a provisional name derived from the owner's
instruction. The agent may suggest a better one in `.fleet-repo.json`; that
file is worker-authored, so it is read with a size limit, never followed
through a link, and removed whatever it turns out to be.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

REQUEST_FILE = ".fleet-repo.json"
REQUEST_LIMIT = 4096
SLUG_LIMIT = 40
DESCRIPTION_LIMIT = 200
NAME = re.compile(r"^[a-z0-9][a-z0-9-]{1,48}[a-z0-9]$")


def provisional_name(instruction, suffix):
    slug = re.sub(r"[^a-z0-9]+", "-", (instruction or "").lower()).strip("-")[:SLUG_LIMIT].strip("-")
    return f"{slug or 'project'}-{suffix}"


def valid_name(name):
    return isinstance(name, str) and bool(NAME.match(name))


def _take(path):
    """Read at most REQUEST_LIMIT bytes from a regular file, then remove the path."""
    if path.is_symlink() or not path.exists():
        path.unlink(missing_ok=True)
        return None
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
        return None
    if not path.is_file():
        path.unlink(missing_ok=True)
        return None
    with path.open("rb") as handle:
        raw = handle.read(REQUEST_LIMIT + 1)
    path.unlink()
    return raw


def read_request(workspace):
    raw = _take(Path(workspace) / REQUEST_FILE)
    if raw is None:
        return None, None, ""
    if len(raw) > REQUEST_LIMIT:
        return None, None, f"{REQUEST_FILE} is larger than {REQUEST_LIMIT} bytes"
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, None, f"{REQUEST_FILE} is not valid JSON"
    if not isinstance(data, dict):
        return None, None, f"{REQUEST_FILE} must be a JSON object"
    name = data.get("name")
    if not valid_name(name):
        return None, None, f"suggested name {str(name)[:60]!r} is not a valid repository name"
    description = data.get("description")
    description = description[:DESCRIPTION_LIMIT] if isinstance(description, str) else None
    return name, description, ""
```

Note: a symlink `.fleet-repo.json` exists only in the untrusted worker copy; `recovery.import_candidate` recreates in-checkout links as links. `_take` unlinks the link itself (never its target).

- [ ] **Step 4: Run tests**

Run: `python3 -m unittest test_messenger_naming -v`
Expected: 8 pass.

- [ ] **Step 5: Commit**

```bash
git add messenger/naming.py test_messenger_naming.py
git commit -F - <<'EOF'
feat: name repositories the messenger creates

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>
EOF
```

---

### Task 3: Gitea client additions

**Files:**
- Modify: `OpenHands/devhost/messenger/gitea.py`
- Test: `OpenHands/devhost/test_messenger_gitea.py`

**Interfaces:**
- Produces:
  - `Client.create_org_repo(org: str, name: str, description: str = "") -> dict` — `POST /orgs/{org}/repos` with `{"name", "description", "private": True, "auto_init": True, "default_branch": "main"}`; raises `GiteaError` (409 on a taken name).
  - `Client.rename_repo(repo: str, new_name: str) -> dict` — `PATCH /repos/{repo}` with `{"name": new_name}`.
  - `Client.set_description(repo: str, text: str) -> None` — `PATCH /repos/{repo}` with `{"description": text}`.

- [ ] **Step 1: Write failing tests** (add to class `GiteaTests`)

```python
    def test_create_org_repo_is_private_and_initialised(self):
        with patch.object(self.client, "request", return_value={"full_name": "fleet/calc-ab12"}) as req:
            got = self.client.create_org_repo("fleet", "calc-ab12", "A calculator")
        self.assertEqual(got["full_name"], "fleet/calc-ab12")
        path, method, body = req.call_args.args
        self.assertEqual((path, method), ("/orgs/fleet/repos", "POST"))
        self.assertEqual(body, {"name": "calc-ab12", "description": "A calculator", "private": True,
                                "auto_init": True, "default_branch": "main"})

    def test_rename_and_describe(self):
        with patch.object(self.client, "request", return_value={"full_name": "fleet/py-calculator"}) as req:
            self.assertEqual(self.client.rename_repo("fleet/calc-ab12", "py-calculator")["full_name"],
                             "fleet/py-calculator")
            self.client.set_description("fleet/py-calculator", "A calculator")
        self.assertEqual(req.call_args_list[0].args, ("/repos/fleet/calc-ab12", "PATCH", {"name": "py-calculator"}))
        self.assertEqual(req.call_args_list[1].args,
                         ("/repos/fleet/py-calculator", "PATCH", {"description": "A calculator"}))
```

- [ ] **Step 2: Run to verify failure**

Run: `python3 -m unittest test_messenger_gitea -v`
Expected: `AttributeError: 'Client' object has no attribute 'create_org_repo'`.

- [ ] **Step 3: Implement** (add to `Client`)

```python
    def create_org_repo(self, org, name, description=""):
        return self.request(f"/orgs/{org}/repos", "POST", {
            "name": name, "description": description, "private": True,
            "auto_init": True, "default_branch": "main"})

    def rename_repo(self, repo, new_name):
        return self.request(f"/repos/{repo}", "PATCH", {"name": new_name})

    def set_description(self, repo, text):
        self.request(f"/repos/{repo}", "PATCH", {"description": text})
```

- [ ] **Step 4: Run tests**

Run: `python3 -m unittest test_messenger_gitea -v`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add messenger/gitea.py test_messenger_gitea.py
git commit -F - <<'EOF'
feat: create and rename repositories through the messenger's Gitea client

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>
EOF
```

---

### Task 4: Engine — created-repository path

**Files:**
- Modify: `OpenHands/devhost/messenger/engine.py` (`_launch` ~line 199, `_branch` ~195, `_on_publishing` ~320, `_fail_attempt`)
- Modify: `OpenHands/devhost/messenger/prompts.py`
- Create test: `OpenHands/devhost/test_messenger_engine_newrepo.py`

**Interfaces:**
- Consumes: `Store.set_repo`, `Config.new_repo_org`, `naming.*`, `Client.create_org_repo/rename_repo/set_description`, `GiteaError.status`.
- Produces:
  - `Engine._ensure_repo(thread) -> dict` — returns the (possibly refreshed) thread with `repo` set; creates the repository when `repo == ""`.
  - `Engine._branch(thread)` returns `"main"` when `thread["repo_created"]`.
  - `prompts.direct_prompt(..., new_repo: bool = False)` — when true, replaces "on its own branch" wording with "a new, empty repository" and adds the naming rule.
  - Attempt stages for created repositories: `launched` → `committed` → `pushed` → (thread `merged`). `.fleet-repo-request.json` in the trusted directory carries the accepted suggestion across a restart, like `.fleet-pr-body.md`.

Behavior (from the spec):

1. `_on_queued` calls `thread = self._ensure_repo(thread)` before the cleanup/limit/capacity checks. In `_ensure_repo`, when `thread["repo"] == ""`: up to 3 attempts — suffix is `thread["id"][2:6]` for the first, `secrets.token_hex(2)` afterwards; `create_org_repo(org, name, "")`; on `GiteaError` with status 409 try the next suffix; any other error propagates (step() handles waiting/give-up). On success `store.set_repo(id, f"{org}/{name}", created=True)` and return the refreshed thread. After 3 collisions raise `RuntimeError("could not find a free repository name")`.
2. `_launch` for `repo_created`: base `"main"`, skip `ensure_branch(integration)`, branch `"main"`, prompt with `new_repo=True`. Workdir naming unchanged.
3. `_on_publishing` for `repo_created`, stage `launched`: after `extract_assumptions`, call `naming.read_request(candidate.workspace)`; then the existing `_no_change`, verify, commit. Write `.fleet-repo-request.json` (`{"name":..., "description":..., "note":...}`) into the trusted directory after the commit (never committed). Verification failures whose detail contains "discovered zero tests" use the reason `"no tests found: add tests the project's verification command can run"`.
4. Stage `committed` → `recovery.push(trusted, "main", token=...)`. On `subprocess.CalledProcessError` whose stderr/stdout contains `rejected` or `non-fast-forward` or `fetch first`: set the thread `stalled` with `"main changed while the agent worked; retry to start again from the current main"` and return (no retry counted). Other errors propagate. On success stage `pushed`.
5. Stage `pushed` for `repo_created`: read `.fleet-repo-request.json` if present; if a name was accepted and differs from the current repository name, and `GET /repos/{org}/{name}` is 404 (`Client.repo_exists` false), `rename_repo` then `store.set_repo(id, f"{org}/{name}", created=True)`; set the description when present. Any rename/description error is recorded as a note, never raised. Then `set_state(id, "merged", note)` (reason empty when no note).
6. Threads without `repo_created` are untouched: existing tests must pass unchanged.
7. Follow-ups and retries on created repositories need no special code: `_requeue_stalled` has no PR to close, `_branch` returns `main`, `_launch` prepares from current `main`.

- [ ] **Step 1: Write failing tests** (`test_messenger_engine_newrepo.py`)

```python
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
from fleet.isolation import Worker
from fleet.recovery import Candidate, Verification
from messenger import engine, naming
from messenger.config import Config, Contact
from messenger.gitea import GiteaError
from messenger.store import Store

CFG = Config((Contact("local", "Local", "local", None, ("direct",)),), (), "x:y", 2, "fleet")
SETTINGS = {"integration_branch": "integration", "verify_command": "make test",
            "broker_budget": 10, "broker_deadline_seconds": 60}
W = Worker("fleet-direct-0123456789abcdef", "http://e", "k", "conv")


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
        self.git.ensure_branch.assert_not_called()
        self.assertIn(naming.REQUEST_FILE, start.call_args.args[1])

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
        push.assert_called_once_with(self.trusted, "main", token="T")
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

    def test_no_tests_reason(self):
        self.change()
        self.publish(verified=False, detail="verification rejected: unittest discovered zero tests")
        self.assertIn("no tests found", self.store.thread(self.tid)["reason"])

    def test_follow_up_on_created_repo_starts_from_main(self):
        self.store.set_state(self.tid, "merged")
        self.store.add_message(self.tid, "add a square root button")
        cap = MagicMock()
        cap.decide.return_value = ("local", "")
        self.eng.capacity = cap
        with patch("fleet.isolation.running_containers", return_value=set()), \
             patch("fleet.recovery.prepare", return_value=(Path("/w2"), "sha1")) as prep, \
             patch("fleet.isolation.new_direct_name", return_value=W.container), \
             patch("fleet.launch.start", return_value=(W, "")):
            self.eng.tick()  # starts the follow-up and launches it in the same pass
        self.assertEqual(prep.call_args.args[2], "main")
        self.assertEqual(prep.call_args.kwargs["source"], "main")
        self.git.create_org_repo.assert_not_called()
```

Note for the implementer: `extract_assumptions` and `naming.read_request` both run against `candidate.workspace` (here the trusted directory) before `_no_change`; `_no_change` re-stages with `git add -A`, so removed files are seen as removed.

- [ ] **Step 2: Run to verify failure**

Run: `python3 -m unittest test_messenger_engine_newrepo -v`
Expected: failures and errors (no `_ensure_repo`, `create_org_repo` never called, push goes to `direct/...`).

- [ ] **Step 3: Implement**

`prompts.py`:

```python
NEW_REPO_NOTE = """This is a new, empty repository created for this task. Build the project from scratch.
If you want a better repository name than {repo}, write `.fleet-repo.json` at the repository root:
{{"name": "short-lowercase-name", "description": "one sentence"}}. Names use lowercase letters,
digits and dashes, 3-50 characters.
"""


def direct_prompt(*, repo, instruction, follow_ups, verify_command, new_repo=False):
    extra = ""
    if follow_ups:
        extra = "\nLater messages from the owner (newest last; they refine the task):\n" + "\n".join(
            f"- {text}" for text in follow_ups) + "\n"
    text = DIRECT_PROMPT.format(repo=repo, instruction=instruction, follow_ups=extra,
                                verify_command=verify_command)
    if new_repo:
        text = text.replace("checked out at /workspace on its own branch.",
                            "checked out at /workspace.") + "\n" + NEW_REPO_NOTE.format(repo=repo)
    return text
```

`engine.py` — imports: add `import json`, `import secrets`, `from messenger import naming`.

```python
REPO_REQUEST = ".fleet-repo-request.json"
NAME_ATTEMPTS = 3
PUSH_REJECTED = ("rejected", "non-fast-forward", "fetch first")
```

```python
    def _ensure_repo(self, thread):
        if thread["repo"]:
            return thread
        org = self.cfg.new_repo_org
        for attempt in range(NAME_ATTEMPTS):
            suffix = thread["id"][2:6] if attempt == 0 else secrets.token_hex(2)
            name = naming.provisional_name(thread["instruction"], suffix)
            try:
                self.git.create_org_repo(org, name, "")
            except GiteaError as exc:
                if exc.status == 409:
                    continue
                raise
            self.store.set_repo(thread["id"], f"{org}/{name}", created=True)
            return self.store.thread(thread["id"])
        raise RuntimeError("could not find a free repository name")
```

In `_on_queued`, first line after the contact check: `thread = self._ensure_repo(thread)`.

`_branch`:

```python
    def _branch(self, thread):
        if thread["repo_created"]:
            return "main"
        n = thread["followups"]
        return f"direct/{thread['id']}" if n == 0 else f"direct/{thread['id']}-{n + 1}"
```

In `_launch`, replace the settings/base block:

```python
        repo = thread["repo"]
        created = bool(thread["repo_created"])
        try:
            settings = self.git.settings(repo)
            base = "main" if created else settings["integration_branch"]
            if not created:
                self.git.ensure_branch(repo, base)
        except Exception as exc:
            ...unchanged...
```

and pass `new_repo=created` to `direct_prompt`.

In `_on_publishing`, inside stage `launched`, right after `assumptions = extract_assumptions(candidate.workspace)`:

```python
            request = naming.read_request(candidate.workspace) if thread["repo_created"] else None
```

replace the verification-failure return with:

```python
            if not verification.passed:
                reason = ("no tests found: add tests the project's verification command can run"
                          if "discovered zero tests" in verification.detail
                          else "verification failed: " + self._clean(verification.detail, 300))
                return self._fail_attempt(thread, attempt, reason)
```

after the commit, before `update_attempt(stage="committed")`:

```python
            if request is not None:
                name, description, note = request
                (trusted / REPO_REQUEST).write_text(json.dumps(
                    {"name": name, "description": description, "note": note}))
```

Stage `committed`:

```python
        if attempt["stage"] == "committed":
            try:
                recovery.push(trusted, branch, token=self.token)
            except subprocess.CalledProcessError as exc:
                text = f"{exc.stderr or ''}{exc.output or ''}"
                if thread["repo_created"] and any(word in text for word in PUSH_REJECTED):
                    self.store.set_state(thread["id"], "stalled",
                                         "main changed while the agent worked; "
                                         "retry to start again from the current main")
                    return
                raise
            self.store.update_attempt(attempt["id"], stage="pushed")
            attempt = self.store.attempt(attempt["id"])
        if thread["repo_created"] and attempt["stage"] == "pushed":
            self.store.set_state(thread["id"], "merged", self._apply_name(thread, trusted))
            return
```

(keep the existing `pushed`/`pr` pull-request block after this, unchanged.)

```python
    def _apply_name(self, thread, trusted):
        """Rename a created repository to the agent's suggestion; return a note."""
        path = trusted / REPO_REQUEST
        if not path.is_file():
            return ""
        request = json.loads(path.read_text())
        name, description, note = request.get("name"), request.get("description"), request.get("note") or ""
        repo = thread["repo"]
        org, current = repo.split("/", 1)
        try:
            if name and name != current:
                if self.git.repo_exists(f"{org}/{name}"):
                    return f"suggested name {name} already exists; kept {current}"
                self.git.rename_repo(repo, name)
                repo = f"{org}/{name}"
                self.store.set_repo(thread["id"], repo, created=True)
            if description:
                self.git.set_description(repo, description)
        except Exception as exc:  # noqa: BLE001 - naming never blocks the result
            return f"could not rename or describe the repository: {self._clean(exc, 200)}"
        return note
```

- [ ] **Step 4: Run tests**

Run: `python3 -m unittest test_messenger_engine_newrepo test_messenger_engine_launch test_messenger_engine_publish test_messenger_engine_ci -v && python3 -m unittest discover -q`
Expected: new tests pass; existing engine tests unchanged and passing; suite OK.

- [ ] **Step 5: Commit**

```bash
git add messenger/engine.py messenger/prompts.py test_messenger_engine_newrepo.py
git commit -F - <<'EOF'
feat: create a repository for direct tasks that name none and land on its main

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>
EOF
```

---

### Task 5: Server, service, and UI

**Files:**
- Modify: `OpenHands/devhost/messenger/server.py` (`PUBLIC_THREAD` line 23, `_create` ~152)
- Modify: `OpenHands/devhost/fleet-messenger.service`
- Modify: `OpenHands/devhost/messenger-ui/src/NewTask.tsx`, `Threads.tsx`, `ThreadView.tsx`, `api.ts`
- Test: `OpenHands/devhost/test_messenger_server.py`, `OpenHands/devhost/test_deploy.py`, `OpenHands/devhost/messenger-ui/tests/messenger.spec.ts`

**Interfaces:**
- Produces: `POST /api/contacts/{id}/threads` accepts `repo` empty or missing; a non-empty `repo` must match `owner/name` and be writable (403 `"the bot cannot write to <repo>"`). Thread JSON gains `repo_created` (bool).

- [ ] **Step 1: Write failing tests** (`test_messenger_server.py`, class `ServerTests`)

```python
    def test_empty_repo_creates_a_new_repo_thread(self):
        for body in ({"repo": "", "instruction": "make a calculator"}, {"instruction": "make a calculator"}):
            with self.subTest(body=body):
                status, thread = self.json("POST", "/api/contacts/local/threads", body)
                self.assertEqual(status, 201)
                self.assertEqual((thread["repo"], thread["repo_created"]), ("", False))

    def test_any_writable_repo_is_accepted(self):
        status, _ = self.json("POST", "/api/contacts/local/threads",
                              {"repo": "someone/else", "instruction": "x"})
        self.assertEqual(status, 201)

    def test_unwritable_repo_is_refused(self):
        app = server.App(self.cfg, self.store, self.engine, wake=self.wake, ui_dir=None,
                         can_write=lambda repo: False)
        app.sessions = self.app.sessions
        status, _, body = app.handle("POST", "/api/contacts/local/threads",
                                     {"Cookie": self.cookie, "Content-Type": "application/json"},
                                     json.dumps({"repo": "o/r", "instruction": "x"}).encode())
        self.assertEqual(status, 403)
        self.assertIn("cannot write to o/r", json.loads(body)["error"])

    def test_malformed_repo_is_400(self):
        self.assertEqual(self.json("POST", "/api/contacts/local/threads",
                                   {"repo": "not a repo", "instruction": "x"})[0], 400)
```

Update the existing `test_create_rejects_bad_requests` case `("/api/contacts/local/threads", {"repo": "evil/repo", ...}, 403)`: with `can_write` defaulting to `lambda repo: True` it is now 201 — remove that case (the unwritable path is covered above). Use the existing helper that sends `Content-Type: application/json` (check how `self.json` sends headers and match it).

`test_deploy.py`: add an assertion, in the style of the existing unit-file test, that `fleet-messenger.service` contains `FLEET_GITEA_TOKEN_FILE=%h/.config/agent-fleet/messenger-gitea-token`.

`messenger.spec.ts`: add

```ts
test("an empty repository field starts a new-repository thread", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByLabel("Instruction").fill("Make a calculator in python");
  await page.getByRole("button", { name: "Send" }).first().click();
  await expect(page.getByText("new repository").first()).toBeVisible();
});
```

- [ ] **Step 2: Run to verify failure**

Run: `cd OpenHands/devhost && python3 -m unittest test_messenger_server test_deploy -v`
Expected: the new tests fail (403 allowlist message, missing `repo_created`, missing unit line).

- [ ] **Step 3: Implement**

`server.py`: add `"repo_created"` to `PUBLIC_THREAD`; in `public_thread`, after building `data`, set `data["repo_created"] = bool(row.get("repo_created"))`. Replace the repo check in `_create`:

```python
        repo = (payload.get("repo") or "").strip()
        instruction = (payload.get("instruction") or "").strip()
        if repo:
            if not config.REPO.match(repo):
                return self._json(400, {"error": "repository must look like owner/name"})
            if not self.can_write(repo):
                return self._json(403, {"error": f"the bot cannot write to {repo}"})
```

`fleet-messenger.service`: add `Environment=FLEET_GITEA_TOKEN_FILE=%h/.config/agent-fleet/messenger-gitea-token` next to the other `Environment=` lines.

UI:
- `api.ts`: add `repo_created: boolean` to `Thread`.
- `NewTask.tsx`: placeholder `"owner/repo — leave empty for a new repository"`.
- `Threads.tsx` line 38: `{t.repo || "new repository"} · {t.state}…`.
- `ThreadView.tsx` line 98: `{thread.repo || "new repository"}`; when `thread.repo_created && thread.repo`, show a small `new` badge after the name.

- [ ] **Step 4: Run tests**

Run: `python3 -m unittest test_messenger_server test_deploy -v && python3 -m unittest discover -q`, then `cd messenger-ui && npx tsc -b && npm run build && npx playwright test`
Expected: all pass (Playwright 5 tests).

- [ ] **Step 5: Commit**

```bash
git add messenger/server.py fleet-messenger.service test_messenger_server.py test_deploy.py \
  messenger-ui/src messenger-ui/tests
git commit -F - <<'EOF'
feat: accept any writable repository or none at all from the messenger UI

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>
EOF
```

---

### Task 6: Deploy and live check (owner go-ahead required)

- [ ] **Step 1: Ask the owner** to approve pushing `feat/fleet-messenger` and running `deploy.sh`.
- [ ] **Step 2:** `git push` and `bash OpenHands/devhost/deploy.sh`; confirm `fleet-messenger.service` active and the journal shows no traceback.
- [ ] **Step 3:** Remove `repos` from `~/.config/agent-fleet/messenger.json` on devhost (it is ignored, keep the file tidy) only if the owner agrees; it is harmless to leave.
- [ ] **Step 4: Live:** as Local, send "Make a calculator in python" with no repository. Expected: a `fleet/...` repository appears in Gitea, the thread runs, ends `merged`, and `main` has code and tests. Record the thread id and repository in bead `lads-186`.

---

## Self-review notes

- **Spec coverage:** empty repo → new (T1, T4, T5); private org repo, provisional name, collisions (T2, T3, T4); restart reuse (T4); `.fleet-repo.json` naming, rename after push, description (T2, T4); direct push to `main`, no PR, `merged` (T4); push rejection → `stalled` (T4); follow-ups and retry (T4); no-tests reason (T4); allowlist → writable check (T5); config `new_repo_org`, `repos` optional (T1); store migration (T1); messenger token file (T5); UI wording (T5); live check (T6).
- **Spec amendment recorded:** rename happens after the push (commit e13460c).
