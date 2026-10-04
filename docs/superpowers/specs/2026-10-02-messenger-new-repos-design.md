# Fleet Messenger: new repositories and open repo access — design

Date: 2026-10-02
Status: approved in conversation, awaiting written-spec review
Builds on: `docs/superpowers/specs/2026-10-02-fleet-messenger-design.md`

## Purpose

The repository field must not block the owner. A direct task names an
existing repository, or names none, and then the messenger creates a new one
and the agent's work is pushed to it. Example: "Make a calculator in python"
with an empty repository field ends as `fleet/<name>` with code on `main`.

## Decisions

- **Empty repository field means a new repository.** The messenger never
  guesses whether a message refers to an existing repository.
- **New repositories live in the private Gitea org `fleet`**, owned by the
  owner (`yalt`) and the bot (`openhands-bot`). The org name is configurable as
  `new_repo_org` in `messenger.json`, default `fleet`.
- **A new repository's work is pushed straight to `main`** after the isolated
  verifier passes. No pull request, no CI wait. Follow-ups on that thread land
  the same way.
- **Existing repositories keep today's flow**: a pull request into
  `integration`, merged when CI is green.
- **Any repository the bot can write to is allowed.** The hand-kept `repos`
  list in `messenger.json` is no longer required; if present it is ignored.
- **Gitea only.** GitHub stays a later spec; a Gitea push mirror is the
  likely first step.
- **Workers gain no credentials and no forge tools.** Only the messenger
  creates, renames and pushes repositories.

## Setup (done 2026-10-02)

- Org `fleet` created, private, with `yalt` and `openhands-bot` in Owners.
- A second bot token, `fleet-messenger`, scoped `write:organization`,
  `write:repository`, `write:issue`, `read:user`, is stored on devhost at
  `~/.config/agent-fleet/messenger-gitea-token` (0600). The messenger uses this
  token; the scanner keeps its own `gitea-token`, whose scopes do not include
  organizations.
- `fleet-messenger.service` sets `FLEET_GITEA_TOKEN_FILE` to the new file.

## Flow

### Starting a task

- **Repository given:** allowed when the bot has push permission on it.
  Otherwise the request is refused with that reason.
- **Repository empty:** the thread is created with `repo` empty and
  `repo_created` false, and shown as "new repository".

### Creating the repository

At launch, before preparing the checkout, the engine creates a private
repository in `new_repo_org` with:

- a provisional name: the instruction slugged to lowercase letters, digits
  and dashes, at most 40 characters, plus `-` and the first 4 characters of the
  thread id (for example `make-a-calculator-in-python-3f2a`);
- `auto_init` true and default branch `main`, so the existing clone, import
  and verify code runs unchanged.

The engine records `repo` and sets `repo_created` true before anything else,
so a restart never creates a second repository for the same thread.

### Naming

The agent may write `.fleet-repo.json` at the repository root:
`{"name": "py-calculator", "description": "A command-line calculator"}`.
The prompt for new-repository threads says so.

Before committing, the engine reads the file with the same limits as
`.fleet-assumptions.md` (bounded read, symlinks and directories removed and
ignored) and deletes it so it is never committed. After the push succeeds,
the engine applies the suggestion; renaming after the push keeps the push on
the URL the trusted clone was made from. A suggested name is used
when it matches `^[a-z0-9][a-z0-9-]{1,48}[a-z0-9]$` and no repository of
that name exists in the org; the engine then renames the repository and
updates `repo`. A description up to 200 characters is set on the repository.
Otherwise the provisional name stays and the reason is recorded in the
thread. A rename failure never blocks the push.

### Landing

For a thread with `repo_created`:

- The branch is `main`. The checkout is prepared from the current `main`.
- After verification passes, the engine commits and pushes `HEAD:main`
  without force, then sets the thread to `merged` with no pull request.
- The prompt omits the pull-request wording and adds the naming instructions.
- A push rejected because `main` moved makes the thread `stalled` with that
  reason. Retry starts a fresh attempt from the current `main`; no pull
  request is closed because none exists.
- Follow-ups use the same rules.

Threads without `repo_created` behave exactly as before.

### Verification

A new repository has no tests at first. The prompt already requires tests,
and the default `unittest` check rejects zero tests, which is a failed
attempt (one retry, then `stalled`). The thread reason says
"no tests found" so the owner can see why.

## Interfaces

- `messenger.json`: `repos` optional and ignored; new optional
  `new_repo_org` (string, default `fleet`).
- Store: threads gain `repo_created INTEGER NOT NULL DEFAULT 0`; `repo` may be
  empty for a `queued` new-repository thread. Existing databases are migrated
  in place with `ALTER TABLE ... ADD COLUMN` when the column is missing.
- Gitea client: `create_org_repo(org, name, description) -> dict`,
  `rename_repo(repo, new_name) -> dict`, `repo_exists(repo) -> bool` (already
  present), `set_description(repo, text)`.
- API: `POST /api/contacts/{id}/threads` accepts `repo` empty or missing.
  Thread JSON gains `repo_created`.
- UI: the repository field's placeholder reads
  "owner/repo — leave empty for a new repository"; a thread with no repository
  yet shows "new repository".

## Errors

- **Create fails** (org missing, permission, name taken after retries): the
  thread stays `queued` with the Gitea reason, under the existing transient
  and give-up rules. A name collision on the provisional name retries with a
  fresh 4-character suffix, up to 3 times, then gives up with the reason.
- **Rename fails:** provisional name kept, reason recorded, push continues.
- **Push rejected:** `stalled` as above.
- **No tests:** failed attempt as above.

## Security

- Repository creation is limited to `new_repo_org`, always private.
- Agent-suggested names and descriptions are untrusted input: validated,
  size-limited, and never used in a shell or a path.
- Direct pushes to `main` happen only for threads with `repo_created`.
- The scanner never sees `fleet/` repositories as work: `tracked_repos` skips
  every repository whose owner is the messenger's org by name
  (`FLEET_MESSENGER_ORG`, default `fleet`, compared case-insensitively),
  whatever its token can read; they also carry no `agent` label.

## Testing

- Unit: empty repository accepted; repository created with provisional name
  and `repo_created` set before launch; restart does not create a second
  repository; name validation, collision retry, rename and description;
  direct push to `main` and `merged` with no pull request; push rejection to
  `stalled`; retry and follow-up on a created repository; existing-repository
  path unchanged; allowlist accepts any writable repository and refuses
  others; store migration adds the column to an existing database.
- Playwright: an empty repository field creates a thread shown as
  "new repository".
- Live: "Make a calculator in python" with no repository ends as
  `fleet/<name>` with code and tests on `main`.

## Out of scope

- Inferring the target repository from the message text.
- GitHub, including mirrors.
- Choosing the org or visibility per task from the UI.
