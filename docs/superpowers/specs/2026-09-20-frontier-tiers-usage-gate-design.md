# Frontier tiers with a working usage gate

Status: approved design, not yet implemented
Date: 2026-09-20
Extends: [2026-09-10-fleet-scheduling-design.md](2026-09-10-fleet-scheduling-design.md)

## Why

The scheduler already has `claude`, `codex` and `frontier` tiers, a usage gate,
and label-driven tier assignment. None of it has ever run a real issue, because
the gate has never had a number to gate on. Headroom's `subscription_window`
shows `poll_count: 0` after eleven days: it polls only after traffic flows
through it, it reads `~/.claude/.credentials.json` for the host user rather than
the fleet's mounted homes, and it never refreshes an expired OAuth token. The
fleet's Claude access token expired on 2026-09-11. Every frontier tier has
therefore been "unmeasured", which the gate correctly treats as "unavailable",
and the only way through was a one-off blind run per provider that spends
subscription without knowing the window.

Separately, `usage.percent_used` reads Codex from `primary_window`, which is the
five-hour window, and treats it as the weekly figure.

## Rules the operator set

- Claude and Codex may take work only while their **weekly** usage is below 70%.
- Claude additionally requires **session** (five-hour) usage below 70%.
- Codex's five-hour window is not gated. One line to add if wanted.
- Frontier tiers run **Opus** for Claude. If an issue is handed to a frontier
  model it should be good at finishing it.
- Tier assignment is by hand (a Gitea label on the issue) or by project default
  (`tier` in `.fleet.json`). Nothing infers difficulty from issue text.

## Design

### 1. Usage source: `fleet/subscription.py`

The scanner polls both vendors directly and owns token refresh. It runs as
uid 10001 in the Canvas container, where the fleet homes are mounted at
`/home/openhands/.claude` and `/home/openhands/.codex`, readable and writable.

`claude_window(home, http, now)`:

1. Read `{home}/.credentials.json` → `claudeAiOauth`.
2. If `expiresAt` is within 60 s of `now`, refresh:
   `POST https://platform.claude.com/v1/oauth/token` with
   `{"grant_type": "refresh_token", "refresh_token": ..., "client_id":
   "9d1c250a-e61b-44d9-88ed-5944d1962f5e"}`. Write `accessToken`,
   `refreshToken`, `expiresAt` back. Endpoint and client id read out of the
   vendored `claude` binary on devhost on 2026-09-20 (`TOKEN_URL`, `CLIENT_ID`
   in its OAuth config; the `22422756-…` id there is the local-oauth dev
   profile).
3. `GET https://api.anthropic.com/api/oauth/usage` with
   `Authorization: Bearer <accessToken>` and `anthropic-beta: oauth-2025-04-20`.
4. Return `{"five_hour": <utilization %>, "seven_day": <utilization %>}`.

`codex_window(home, http, now)`:

1. Read `{home}/auth.json` → `tokens.access_token`, `tokens.refresh_token`,
   `tokens.account_id`, `last_refresh`.
2. `GET https://chatgpt.com/backend-api/wham/usage` with
   `Authorization: Bearer <access_token>` and `ChatGPT-Account-Id: <account_id>`.
3. On 401, or when `last_refresh` is older than 24 h, refresh:
   `POST https://auth.openai.com/oauth/token` with
   `{"grant_type": "refresh_token", "refresh_token": ..., "client_id":
   "app_EMoamEEZ73f0CkXaXp7hrann"}`. Write `tokens.*` and `last_refresh` back,
   retry the GET once. Endpoint and client id read out of the vendored `codex`
   binary on devhost on 2026-09-20.
4. Return `{"five_hour": primary_window.used_percent,
   "seven_day": secondary_window.used_percent}`.

`poll(claude_home, codex_home)` returns
`{"claude": <window or None>, "codex": <window or None>}` and never raises: a
provider whose poll fails is `None` and one line is printed naming the provider
and the reason. The reason is the exception's class and message with any token
value redacted; the token itself is never printed, logged, persisted outside the
credentials file, or included in an exception.

Write-back is atomic: write a temp file beside the target, `chmod 600`, rename.
Keys the fleet does not manage are preserved. Refresh-token rotation means a
refresh whose write-back fails strands the CLI's own auth, so write-back happens
before the function returns and a write failure raises, which makes the
provider unknown for this scan rather than silently running on a token that
will be rejected next time.

The `http` argument is a callable `(method, url, headers, body) -> (status,
bytes)` so tests inject responses without a network. The default wraps
`urllib` with a 15 s timeout.

### 2. Gate rule: `fleet/usage.py`

`THRESHOLD` default becomes 70 (`FLEET_USAGE_THRESHOLD` still overrides).

`available(name, window, threshold)`:

- `window is None` → False (unknown is unavailable; unchanged semantics)
- claude → `window["seven_day"] < threshold and window["five_hour"] < threshold`
- codex → `window["seven_day"] < threshold`

`choose_provider(used, allowed)` returns the available provider with the most
weekly headroom; ties break on name. `unavailable_tiers(used)` keeps its shape:
`tier:claude`, `tier:codex` for unavailable providers, `tier:frontier` when
neither is available.

`percent_used`, `blind_run_available`, `record_blind_run` and the state-dir
marker are deleted. The scanner's `--usage-policy` bootstrap code, the
`blind-run-*` markers, and the "spending the one blind run" branch in `spawn`
go with them.

### 3. Scanner

- `provider_usage()` → `subscription.poll(CLAUDE_HOME, CODEX_HOME)`, paths from
  `FLEET_CLAUDE_HOME` / `FLEET_CODEX_HOME` with the container defaults above.
  Called once per scan in the usage-gate phase; the result is threaded through
  dispatch and CI remediation as today. It prints one summary line:
  `usage: claude 5h 12% / 7d 41%; codex 7d 30%`, with `unknown (<reason>)` in
  place of a figure for a failed provider.
- `agent_settings("claude")` → `acp_model: "opus"`.
- `next_tier(current, ladder)`: a current tier that is a provider name or
  `frontier` and is not in the ladder returns `None` (terminal), so a hand-tagged
  frontier issue that fails twice becomes `agent-stuck` instead of being
  demoted to `local`. Any other unrecognised tier still restarts at the bottom.

### 4. Tagging

- `ensure_tier_labels(repo, token)` runs in the sync phase for each enrolled
  repo and creates `tier:claude`, `tier:codex`, `tier:frontier` if absent. The
  existing label list is read once; each missing label is one `POST
  /repos/{repo}/labels`. Colours: claude `#d97706`, codex `#0ea5e9`, frontier
  `#7c3aed`. A failure logs and does not stop the scan.
- `sync.sync_repo` takes the project's default tier. A new bead with no declared
  label is created with `tier:<default>`. A bead that already has any `tier:`
  label is never relabelled by sync, as today, so escalation survives.
  Existing unlabelled beads are left alone (they already resolve to `local`).

### 5. Headroom (operator step, after the above is live)

Run Headroom with `CLAUDE_CONFIG_DIR=/home/user/agent-fleet/claude-home` and
make `.credentials.json` mode 640 (group `yalt`). The scanner keeps the token
fresh; Headroom's background poll then works for Claude. Codex figures in
Headroom appear once ACP traffic flows through the proxy, which the existing
`OPENAI_BASE_URL` conversation secret already arranges. No code.

## Testing

`test_fleet_subscription.py`, using a fake `http` and temp homes:

- Claude: valid token → usage parsed; expired token → refresh POST, rotated
  tokens written back, then usage GET; refresh 4xx → `None`; write-back
  failure → `None`, and the credentials file is unchanged.
- Codex: 200 → parsed from `primary_window`/`secondary_window`; 401 → refresh
  then retry once; stale `last_refresh` → refresh first.
- Write-back preserves unrelated keys and mode 600.
- No token substring appears in any raised exception message or printed line
  across all failure paths.

`test_fleet_usage.py` (updated):

- claude blocked by 5h alone, by 7d alone; allowed under both.
- codex allowed with 5h at 95% and 7d at 50%; blocked by 7d.
- `choose_provider` picks by weekly headroom among available; unknown never
  chosen; `unavailable_tiers` emits `tier:frontier` only when both are out.

`test_agent_fleet_scan.py`:

- `next_tier("claude", ["local", "local-coder", "frontier"])` is `None`.
- `agent_settings("claude")["acp_model"] == "opus"`.
- `ensure_tier_labels` creates only the missing labels and is a no-op when all
  exist.
- the usage summary line for measured, unknown, and mixed results.

`test_fleet_sync.py`:

- new bead without a label gets the project default tier; a declared label wins;
  an existing labelled bead is untouched.

Live proof: one issue on `yalt/agent-testbed` labelled `tier:claude`, watched
from claim to merged PR. That is the first real ACP run this fleet has done and
also the first Headroom usage figure.

## Out of scope

- Inferring tier from issue content.
- Gating Codex's five-hour window.
- Per-issue model selection beyond the tier.
- Retiring Headroom from the request path.
