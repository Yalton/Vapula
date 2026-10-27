# devhost agent stack — fleet controller, workers and Headroom

Built 2026-09-09 around OpenHands Agent Canvas. **Canvas and its agent-server
were retired on 2026-10-04** (PRs #8, #9 and #19); sections below that describe
Canvas behaviour are kept, marked as history, because the measurements in them
still apply.

The fleet now runs without Canvas. A scanner and Vapula launch
disposable worker containers through one contract (`controller/fleet/launch.py`);
local work goes to the llama.cpp server (`ornith-1.5-q4`), and frontier
work goes to the Claude and ChatGPT subscriptions through a credential broker,
whose upstream is the Headroom proxy. (The opt-in local-small tier, Nemotron on
mlbox through Headroom, was retired on 2026-10-12.)

## What is running

| | |
|---|---|
| Host | devhost, 192.168.1.154, Debian 12, 8 vCPU, 15 GiB RAM, Docker 29.4.3 |
| UI | Vapula, <http://192.168.1.154:8800>, user unit `vapula`, password set with `python3 -m vapula.passwd` |
| Scanner | `agent-fleet-scan.py`, user timer `agent-fleet-scan.timer` (every 15 min, `--max-spawn 1`) |
| Broker | `fleet-broker` user unit, 172.17.0.1:8790; sole holder of the frontier logins |
| Workers | `fleet-worker:latest`, built from `controller/worker-image/Dockerfile`; containers `fleet-worker-*`, verifiers `fleet-verifier-*` |
| Proxy | headroom 0.37.0, uv tool, systemd user unit `headroom-proxy` |
| Web search | Compose project `fleet-search`: mcp-searxng in front of the homelab SearXNG on webbox (192.168.1.112:7070), MCP at 172.17.0.1:8791/mcp |
| Gitea catalog | `fleet-catalog.service`, read-only Gitea search for workers at 172.17.0.1:8792 |
| Models | ollama 0.32.12 on mlbox, 192.168.1.210, RTX 4090 24 GiB |

```
Vapula (devhost:8800)    agent-fleet-scan.timer
              \                    /
               fleet/launch.py  (one worker container per task)
                 |-- local tier:        OpenCode --> llama.cpp (192.168.1.174:8080) --> ornith-1.5-q4
                 |-- codex tier:  OpenCode --> fleet-broker (172.17.0.1:8790) --> ChatGPT subscription
                 `-- claude tier: Claude Code CLI, headless --> fleet-broker --> Claude subscription
```

The worker image is plain `python:3.13-slim-trixie` with Node 22 copied in,
plus `opencode-ai` and `@anthropic-ai/claude-code` at pinned versions. Every
worker and verifier runs as uid 10001 with no capabilities, a tmpfs home and
only its own checkout mounted (`fleet/isolation.py`). Workers sit on the
`fleet-workers` bridge; verifiers have no network.

Controller code is deployed from `controller/` to `~/agent-fleet/controller`
by `controller/deploy.sh`, which also builds the worker image and pins the
units to it through `~/.config/agent-fleet/worker-image.env`.

| Installed path on devhost | Repo copy |
|---|---|
| `~/.config/headroom/proxy.env` | `docs/headroom-devhost/proxy.env` |
| `~/.config/systemd/user/headroom-proxy.service` | `docs/headroom-devhost/headroom-proxy.service` |
| `~/.config/systemd/user/headroom-proxy.service.d/passthrough.conf` | `docs/headroom-devhost/headroom-proxy-passthrough.conf` |
| `~/.config/systemd/user/headroom-loopback.{socket,service}` | `docs/headroom-devhost/` |
| `~/agent-fleet/search/` | `controller/search/` (`compose.yml`) |
| `~/agent-fleet/controller/` | `controller/` (scanner, `fleet/`, `broker/`, `vapula/`) |
| `~/.config/systemd/user/{agent-fleet-scan,agent-fleet-watchdog,fleet-broker,vapula}.*` | `controller/*.service`, `*.timer` |

## Verified, with the numbers

All four deployment gates were run end to end on 2026-09-09.

1. A request through the proxy returned a real completion from ollama: HTTP 200.
2. `headroom doctor`: proxy and version pass.
3. An agent conversation created a file in the scratch directory from a natural
   language instruction and reached `finished`.
4. `headroom savings` reported 3.8%, 550 of 14,458 tokens.

Then a real task — an actual Gitea issue, worked end to end — produced a result
that overturns point 4 entirely. See the next section.

## Compression is disabled, and why

**Headroom compression is turned off on this deployment.** The proxy runs with
`--no-optimize` via a systemd drop-in (`headroom-proxy-passthrough.conf`). This
was not a guess; it is the result of an A/B run.

The same Gitea issue was given to `qwen3-coder:30b` through OpenHands twice, with
identical prompts, model, condenser settings and iteration budget. The only
variable was Headroom compression.

| | Compression on | Compression off |
|---|---|---|
| Docstring prose in the edited file | rewritten, articles stripped | intact |
| Tests the issue required | none written | all four written, 5 pass |
| Prompt tokens consumed | 581,649 | 199,421 |
| Outcome | incomplete, wrong | correct |

Token-mode compression rewrote prose *inside file content the agent had already
read*. The model then wrote that mangled text back to disk — docstrings came out
as "Return number words in *text*" — noticed something was wrong, and spent its
remaining turns trying to repair damage it could not see, because the corrupted
version was the only version in its context.

The cost result is the important one: compression consumed **2.9x more tokens
than passthrough**, the exact opposite of its purpose. Compression saves tokens
per request and then loses far more to retry loops. A percentage saved per
request is the wrong measure; tokens per completed task is the right one.

This does not mean Headroom is useless here, only that plain `token` mode is
wrong for a coding agent that must reproduce file content exactly. Untested
alternatives worth an A/B before re-enabling:

- `--lossless`, which compacts tool output without lossy prose rewriting.
- `--protect-tool-results`, which also resets `protect_recent_reads_fraction`
  from 0.3 to 0.0, so older Read/Write/Edit results stop being silently
  compressed. In `token` mode only the most recent ~30% of read results are
  protected by default, which is exactly the hole this fell through.
- `--mode cache`, which freezes prior turns instead of rewriting them.

## The other failure: context overflow

The first attempt at the same issue failed differently, before compression was
suspected. It ended on `MaxIterationsReached (40)`.

`condenser.max_tokens` defaults to `None`, so condensation triggers only on event
count, at 240 events. That run ended at about 126 events, so it never condensed
once. Context grew to **43,945 tokens against ollama's 32,768 window** and ollama
truncated silently. The agent lost the file it had read and thrashed.

Set the condenser to trigger on tokens, well under the window (an OpenHands
agent setting; the lesson, keep context under the model window, carries over
to OpenCode workers):

```json
"condenser": {"condenser_kind": "llm_summarizing", "enabled": true,
              "max_tokens": 22000, "max_size": 80, "keep_first": 2}
```

Note also that Headroom saved nothing on the single largest request, the 43,945
token one, where it would have mattered most.

## Routine commands

```sh
# proxy
systemctl --user status headroom-proxy
journalctl --user -u headroom-proxy -f

# fleet
systemctl --user list-timers agent-fleet-scan.timer
journalctl --user -u agent-fleet-scan -f             # one scan per run
systemctl --user status vapula fleet-broker
docker ps --filter name=fleet-worker-                # running workers
cd ~/agent-fleet/controller && python3 -m broker.login claude   # or codex

# measurement
headroom doctor
headroom savings
tail -f ~/.headroom/logs/proxy-requests.jsonl
```

## Gotchas found while building this

**Worker files belong to uid 10001.** Workers run as uid 10001 with the
controller's group, so checkouts are made group-writable before a launch and
files a worker creates may need `sudo` to read from a shell. (This first bit
the Canvas container, which ran as the same uid.)

**`headroom doctor` probes 127.0.0.1 and has no host override.** The proxy binds
docker0 (172.17.0.1) so containers can reach it and the LAN cannot, which makes
doctor report the proxy as down. Rather than move the proxy onto the LAN, a
`systemd-socket-proxyd` unit provides a loopback entrance on 127.0.0.1:8787. That
also lets any agent running directly on devhost use the ordinary
`OPENAI_BASE_URL=http://127.0.0.1:8787/v1`.

**Headroom refuses RFC1918 upstreams by default.** Its OpenAI upstream (llmhost
llama-server since 2026-10-13, mlbox Ollama before) is a private address, so
without `HEADROOM_ALLOWED_BASE_URLS` every request fails closed as SSRF. This is
the single most important line in `proxy.env`.

**32K of context is a VRAM ceiling, not a setting.** `qwen3-coder:30b` at
ollama's default 32768 context occupies 20.7 GiB of the 4090's 24 GiB. Raising
the window pushes the KV cache into system RAM and throughput collapses. ollama
truncates silently when a request exceeds the window, so long agent sessions will
degrade rather than error. mlbox was deliberately left unchanged. This is the
strongest argument for the compression proxy on this path: it is what makes the
window usable, not a cost optimisation.

History: two Canvas-only gotchas (secrets injected only into commands that
named them, and automation runs executing inside the Canvas container) no
longer apply; the scanner reads its Gitea token on stdin from
`~/.config/agent-fleet/gitea-token`.

## Security

The existing devhost Vapula installation uses the `legacy-lan` profile and
listens on `0.0.0.0:8800` across the LAN behind a password
(`python3 -m vapula.passwd`). Workers never hold a subscription credential:
the broker issues each frontier worker a grant that is revoked when it stops.
Workers see only their own checkout and cannot reach each other.

The proxy and broker are not LAN-exposed; they listen on docker0 (and the proxy
on loopback) only.

Workers cannot reach Vapula's port 8800 at any host address; they get their
own listener on `172.17.0.1:8801`, which only the `fleet-workers` bridge may
reach. `vapula-firewall` (`/usr/local/sbin`, from
`controller/scripts/vapula-firewall.sh`) puts the rules in an `iptables` chain
`VAPULA-A` or `-B`, jumped to from one `INPUT` rule commented
`vapula`. Check them with
`sudo iptables -S INPUT | grep vapula` and
`sudo iptables -S VAPULA-A` (or `-B`).

- The rules are not saved across reboots. `vapula.service` reapplies
  them in `ExecStartPre=/usr/bin/sudo -n /usr/local/sbin/vapula-firewall`,
  which works because yalt has `NOPASSWD: ALL` sudo on devhost
  (`/etc/sudoers.d/99-yalt-nopasswd`). No sudoers entry is installed for it.
  If that sudo rule ever narrows, it must keep allowing that command.
- At boot Vapula starts with the other user units (linger). The scan timer
  fires 5 minutes after boot (`OnBootSec=5min`), and `agent-fleet-scan.service`
  is ordered `After=vapula.service`, so a scan that fires while
  Vapula is still starting waits for it. That is ordering only: if
  Vapula fails to start (its `ExecStartPre` included), scans still run and
  their workers can reach 8800 until Vapula starts. Vapula launches its
  own workers only after `ExecStartPre` has run.
- A missing `fleet-workers` network is created by the script with the same
  flags `deploy.sh` uses (the script is where they live), so a reboot that
  loses it does not stop Vapula.
- `deploy.sh` reapplies the rules only together with a Vapula restart, so a
  deploy that defers the restart for running workers does not change what
  they can reach mid-job.

## Persistence

`loginctl enable-linger yalt` is set, so the user units start at boot without a
login.

## Agent backends

A bead carries `tier:local` or `tier:frontier`. Frontier resolves at launch to
whichever subscription has more room (`fleet/usage.py`). Vapula's planner
sets no tier: every bead of a direct task runs on that thread's agent. Two
failures on a tier escalate to the next (`local`, then `frontier`), and failing
at the top marks the ticket `agent-stuck`.

The `local-small` tier (Nemotron on mlbox, ticket agent Pip) is retired.
`tier:local-small` labels stay on the repositories that have them, but the
scanner no longer creates the label, and an issue carrying it gets a
`tier:local` bead, with a line in the scan log. A bead, discovery or
`.fleet.json` tier or ladder that names `local-small` runs on `local`. A
`fleet-settings.json` that still has `fleet.local_small_endpoint` or a
local-small agent loads with both removed and a warning; Vapula saves the
result as the next version (and its `.last-good` copy) the first time it reads it.

A `tier:*` label added to an issue after its bead was synced takes effect only
while the bead has no attempts at any tier; once a worker has run it, the bead's
tier belongs to escalation and later label changes are ignored.
If an issue carries two tier labels, the first one Gitea lists wins. Removing a
tier label does not revert the bead; it keeps the tier it has.

| Tier | Runtime | Model path | Cost |
|---|---|---|---|
| local | OpenCode, detached container | llama.cpp server on 192.168.1.174:8080 (`fleet.local_endpoint`) | free |
| codex | OpenCode, detached container | broker to the ChatGPT subscription | subscription |
| claude | Claude Code CLI, headless (`claude -p`) | broker to the Claude subscription | subscription |

The Claude tier uses Claude Code itself because the Claude subscription serves
only Claude Code. Logins live in the broker store and are created there with
`python3 -m broker.login claude|codex`; they are never copied from another home,
so the broker is their only refresher.

History: under Canvas the frontier fleets were ACP profiles (`claude-fleet`,
`codex-fleet`) using `@agentclientprotocol/claude-agent-acp` and `codex-acp`
with credentials mounted from `~/agent-fleet/{claude,codex}-home`. Those
profiles, adapters and mounts are gone.

### Web search

OpenCode workers (local, and Vapula's direct workers) search
the web through the homelab's SearXNG, never OpenCode's built-in `websearch`,
which calls the hosted Exa service (`OPENCODE_ENABLE_EXA`; it has returned
HTTP 402). `deploy.sh` starts `search/compose.yml` as Compose project
`fleet-search`:
[mcp-searxng](https://github.com/ihor-sokoliuk/mcp-searxng) serving Streamable
HTTP at `http://172.17.0.1:8791/mcp`, the bridge address workers already use for
the broker and Headroom. It queries the SearXNG on webbox
(`http://192.168.1.112:7070`, JSON output enabled), the default of `SEARXNG_URL` in
`search/compose.yml`.

Only after `docker compose up --wait` succeeds does the deploy write
`FLEET_SEARXNG_MCP_URL` to `~/.config/agent-fleet/search.env`, which the scanner
and Vapula units load. `fleet/opencode_config.py` then adds a remote MCP
entry named `searxng` (tools `searxng_*`) to every local OpenCode config; with
the variable unset there is no entry and workers simply have no search.
`webfetch` stays enabled. Read-only workers deny `searxng_*` along with
`webfetch` and `websearch`. Checks on the host:

```bash
curl -s 'http://192.168.1.112:7070/search?q=searxng&format=json' | jq '.results | length'
curl -s http://172.17.0.1:8791/health
```

To turn search off without a redeploy: remove `search.env`, restart
`vapula` (the scanner reads it on its next run), then
`docker compose -p fleet-search down`.

### Gitea catalog (reusable repositories)

The `search-first` skill (in `yalt/fleet-skills`) looks in the owner's own
Gitea before package registries. Workers hold no credentials, so
`fleet-catalog.service` (`catalog/`) reads Gitea for them and serves GET-only
routes on `172.17.0.1:8792`: `/search?q=`, `/readme`, `/tree`, `/file` and
`/archive` (`curl http://172.17.0.1:8792/` lists them). Nothing a worker sends
is passed to Gitea as a path, header or method.

It reads with `~/.config/agent-fleet/catalog-token`: a token of the `yalt`
account with only the **Repository: Read** scope, so every repository of
yours, including ones created later, is in the catalog with no setup, and the
token can write nothing. `yalt` is a site admin and can read other users'
repositories, so only owners in `FLEET_CATALOG_OWNERS` (the unit sets `yalt`)
are listed or served. To create or rotate the token: Gitea, Settings,
Applications, Generate New Token, Repository: Read and nothing else. Then:

```bash
ssh -t devhost 'umask 077; cat > ~/.config/agent-fleet/catalog-token'   # paste, Enter, Ctrl-D
ssh devhost systemctl --user restart fleet-catalog.service
```

Without that file the service falls back to the scanner bot's `gitea-token`,
which reads only the repositories the bot was granted. Read access for the bot
never makes the scanner work a repository: it tracks only repositories the bot
can push to.

`deploy.sh` restarts the service and writes `FLEET_CATALOG_URL` to
`~/.config/agent-fleet/catalog.env` only once `/health` answers. The scanner
and Vapula load that file, and both worker types get the variable. Checks:

```bash
systemctl --user status fleet-catalog.service
curl -s 'http://172.17.0.1:8792/search?q=godot' | jq '.[].repo'
```

### GUI programs and games (Eyesol8)

Writing workers on every tier get the Eyesol8 MCP server
(`https://github.com/Yalton/Eyesol8`), which runs a program in a private
headless display and lets the agent screenshot it and send keyboard and mouse
input (`display_start`, `display_screenshot`, `display_input`, `display_stop`,
and so on). devhost's key cannot read that repository, so `deploy.sh` clones it
on the deploying machine at the commit pinned in `FLEET_EYESOL8_REV` and ships
it in the worker image's build context; a failed fetch stops the deploy.

Workers have no GPU and no capabilities, so only Eyesol8's `xvfb` backend works
(Mesa llvmpipe, software rendering). `display_start` defaults to `gamescope`,
which fails in a worker: agents must pass `backend="xvfb"`. A Godot game also
needs `--rendering-driver opengl3`. The image smoke opens an Xvfb session,
screenshots it and sends input. To bump Eyesol8, change the pinned commit in
`deploy.sh` and redeploy. Claude Code workers can drop it with
`FLEET_CLAUDE_MCP=serena,playwright`.

The image also carries the official standard Godot 4.6.3 as `godot`, so a
worker can run a GDScript game (not a C#/.NET one) and look at it. On a fresh
checkout, import first, then start it through Eyesol8:

```sh
godot --headless --path . --import
# display_start command:
#   ["godot", "--audio-driver", "Dummy", "--rendering-driver", "opengl3", "--path", "."]
#   backend "xvfb", ready_frame true
```

Forward+ projects fall back to the Compatibility renderer this way. Verified
with light-lag (`yalt/light-lag`), whose menu and nebula backdrop render
correctly on llvmpipe.

## Usage gating

The scanner asks the broker for each provider's measured windows before it
claims frontier work. A provider is usable while its seven-day window is under
the usage threshold (default 70%; `fleet.usage_threshold` in
`fleet-settings.json`, editable on the settings page; `FLEET_USAGE_THRESHOLD`
is only a test fallback), and Claude also needs its five-hour window under it. A broker that is down, or a provider that needs login, gives
that provider no capacity, so frontier work stays queued rather than running
blind. Each scan logs `usage: claude 5h ..% / 7d ..%` and the codex figures.

History: the original gate read Headroom's `/stats` per fleet
(`FLEET_BACKEND`, `FLEET_ON_UNKNOWN_USAGE`, `HEADROOM_STATS_URL`, a blind-run
marker). It was replaced by broker measurement and its code removed.

## Claude Code configuration on devhost

The workstation's global Claude Code configuration was copied to devhost on
2026-09-10, so an agent there behaves the way one here does:

- `~/.claude/settings.json` and `settings.local.json` — model, hooks, enabled
  plugins, known marketplaces, permissions.
- `~/.claude/skills/` — no longer copied; see Shared skills below. The copy
  made on 2026-09-10 holds symlinks into the workstation's
  `ObsidianKnowledgeGraph` checkout, which dangle on devhost.
- `~/.claude/plugins/` — the full 59 MB tree. `claude plugin list` on devhost
  reports `caveman`, `superpowers` and `typescript-lsp` enabled.
- The `mcpServers` block (`headroom`, `serena`) merged into `~/.claude.json`.
  Merged rather than replaced, so devhost's own account state survived.

Anything overwritten was backed up first to `~/.claude/config-backup-<timestamp>/`.

Two things deliberately not copied: conversation history and session state
(`projects/`, `history.jsonl`, `sessions/`, `file-history/` — about 2 GB of
transcripts that mean nothing on another host), and the workstation's Claude
credentials, which are a separate decision handled under Agent backends.

Re-sync after changing configuration here:

```sh
rsync -a --delete ~/.claude/plugins/ 192.168.1.154:~/.claude/plugins/
scp ~/.claude/settings.json ~/.claude/settings.local.json 192.168.1.154:~/.claude/
```

Note the `SessionStart` hook in `settings.json` calls `lore`, which is not
installed on devhost. It ends in `|| true`, so it fails silently rather than
breaking sessions.

## Shared skills

Fleet workers get skills from one versioned Gitea repository,
`yalt/fleet-skills` (one directory per skill, each with its `SKILL.md`, at the
repository root). `deploy.sh` clones it to `~/agent-fleet/skills` on devhost, or
fast-forwards an existing checkout, using devhost's own SSH key. Not the bot
token: any repository the bot can see becomes a tracked fleet repository.
`FLEET_SKILLS_REPO` overrides the clone URL for a deploy;
`FLEET_SKILLS_DIR` overrides the checkout path the controller mounts
(`fleet.settings.skills_dir`).

Every worker mounts the checkout read-only:

- Claude Code workers at `/fleet-skills/.claude/skills`, loaded with
  `--add-dir /fleet-skills`. Nothing is mounted under `~/.claude`: Docker would
  create that directory root-owned inside the tmpfs home, where Claude Code
  must write.
- OpenCode workers at `~/.agents/skills`, one of OpenCode's global skill
  locations.

A missing checkout (before the repository exists, or after a failed clone)
mounts nothing: each launch logs `skills: no shared skills checkout at ...`
and the worker starts without fleet skills. A failed clone or pull only warns,
so it never stops a deploy.

### Skills that come from AgentSkills

Seven fleet skills are copies: their source of truth is the private GitHub
repository `Citreum-LLC/AgentSkills`. They are `domain-modeling`,
`failure-recipes`, `pre-landing-review`, `search-first`, `shared-code-audit`,
`test-audit` and `writing-for-agents`, listed in `SKILLS` at the top of
`bin/sync-fleet-skills`. Never edit these in `fleet-skills`; the next sync
overwrites them. A change reaches workers this way:

1. Edit the skill in AgentSkills, commit, and push to GitHub.
2. From a clean, current AgentSkills checkout, run
   `bin/sync-fleet-skills ~/path/to/AgentSkills --dry-run` to see the change,
   then again without `--dry-run`. It clones `yalt/fleet-skills` into a
   temporary directory, replaces each listed skill's directory with the version
   committed at AgentSkills' HEAD (so deleted files go too), pushes a branch
   `sync/agentskills-<commit>` and opens a pull request with `tea`. If
   fleet-skills already matches it says so and opens nothing. It refuses when a
   listed skill is missing from HEAD or has uncommitted files; other skills in
   the checkout may be dirty and are never copied.
3. Merge the fleet-skills pull request.
4. Redeploy, or pull on devhost as below. `deploy.sh` fast-forwards
   `~/agent-fleet/skills`, and workers see the new files.

To send another AgentSkills skill to the fleet, check that it works headless
(no questions to a person), add it to `SKILLS`, and run the sync.
`FLEET_SKILLS_REPO` or `--fleet-skills` points the script at another clone URL.

Skills that live only in fleet-skills: commit them there, push, and redeploy.
To update the skills without a full deploy:

```sh
ssh 192.168.1.154 git -C agent-fleet/skills pull --ff-only
```

The mount is a live bind of the checkout, so running workers see the new
files too; Claude Code watches `--add-dir` skills and reloads them, while
OpenCode may only list a new skill to a worker started after the pull.

## The 32K ceiling was never a VRAM limit

Measured 2026-09-10, and it corrects an assumption this deployment was built on.

`qwen3-coder:30b` at 32,768 context was **already spilling 1.40 GB onto the CPU**
— `on_gpu=94%` — so every token had been crossing that boundary since the fleet
started. The cause was not the model. A separate container, SlopSuite speaker
inference (`/home/user/slop-suite/speaker-inference`), sat idle on mlbox holding
**2.87 GB of VRAM** with 0% GPU utilisation.

KV cache costs a measured **57 KB per token** at f16, derived from the difference
between an 8K and a 32K load (1.406 GB over 24,576 tokens).

That container is now behind the Traefik/Sablier gateway already running on mlbox
for the other GPU services, so it stops when idle and wakes on request. Measured
cold start: **15 seconds**, and 1 MiB of VRAM while stopped.

With the memory reclaimed:

| context | before | after |
|---|---|---|
| 32,768 | 94% on GPU, spilling 1.40 GB | **100% on GPU** |
| 49,152 | — | **100% on GPU** |
| 65,536 | 82% on GPU | 93%, spills 1.71 GB |

So **48K of fully resident context is available with no quantisation at all**, up
from a 32K window that was partly on the CPU. That is a throughput win and a 50%
context win from stopping an idle container, before any tuning.

KV quantisation is the next step rather than the first one. At `q8_0` the cache
costs roughly 28 KB per token instead of 57, which should bring 64K and beyond
inside the card. It needs root on mlbox:

```sh
sudo mkdir -p /etc/systemd/system/ollama.service.d
sudo tee /etc/systemd/system/ollama.service.d/kv-cache.conf <<'EOF'
[Service]
Environment="OLLAMA_FLASH_ATTENTION=1"
Environment="OLLAMA_KV_CACHE_TYPE=q8_0"
Environment="OLLAMA_CONTEXT_LENGTH=49152"
EOF
sudo systemctl daemon-reload && sudo systemctl restart ollama
```

Verify after any change to context or model with `/api/ps`: if `size_vram` is
less than `size`, the remainder is on the CPU and the setting is too aggressive.
Ollama reports no warning when this happens.

Once the window is larger, raise the context budget (under OpenHands this was
`condenser.max_tokens`, above 22,000).
Each condensation is an extra model call that summarises and discards detail, so
fewer of them is both cheaper and less lossy.

## Model choice, measured

The default is `qwen3-coder:30b`. It was chosen in the first design conversation
for being tool-capable without a thinking mode, and that choice went untested
until 2026-09-10.

Both models were given the identical issue — `title_case` mangling hyphens,
apostrophes and already-uppercase text, four acceptance criteria — with the same
prompt, condenser settings and iteration budget, run sequentially so they did not
contend for the GPU.

| | `qwen3-coder:30b` | `qwen3.6:27b` | `gpt-oss:20b` | `muse-glimmer` | `nemotron-3.5-lightning` |
|---|---|---|---|---|---|
| All four criteria met | yes | yes | yes | yes | yes |
| Prompt tokens | 425,594 | **170,051** | 239,503 | 519,996 | 183,079 |
| Completion tokens | 5,945 | 5,454 | **3,009** | 10,188 | 5,635 |
| Wall clock | 2m20s | 2m59s | 1m09s | 4m58s | **0m59s** |
| KV cache per token | 57 KB | not measured | ~2 KB | ~0 KB | ~7 KB |
| Max fully resident context | ~48K | not measured | 131,072 | 131,072 | **524,288** |
| VRAM at that context | 22.0 GB | — | **13.11 GB** | 16.70 GB | 22.40 GB |
| Implementation | 20 lines, split-and-rejoin, `import re` inside the function | one line, `re.sub` with a lambda | character loop, plainly written | 22-line loop, left the docstring describing old behaviour | extracted a `_title_case_word` helper, docstring updated |

`nemotron-3.5-lightning` (ggml-org Q4_0, 18 GB) is the pick: the fastest of the
five, second-lowest prompt tokens, the only one that factored out a helper and
kept its docstring honest, and **four times the resident context of anything
else**. `gpt-oss:20b` remains the efficiency choice when VRAM is contended — it
reaches 131K in 13.11 GB, where Nemotron needs 22.40 GB for 512K.

Nemotron's ceiling on this card, measured: 524,288 fully resident at 22.40 GB;
786,432 spills 1.94 GB; its full 1,048,576 spills 3.99 GB. Note 22.40 GB leaves
almost nothing spare, so the speaker-inference container must stay asleep for
that setting to hold.

Getting it here was the interesting part. Ollama's own library ships no q4 build
of this model — its smallest is 25.4 GB, which does not fit a 24 GB card — but
`ollama pull hf.co/ggml-org/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-GGUF:Q4_0`
takes the 18 GB community quant straight from Hugging Face into ollama, so no
second runtime is needed.

**Pull large models through ollama, not curl.** A `curl` of that same file
averaged 2.4 MB/s and once sampled 0.4 MB/s; ollama pulled it at 59 MB/s. Single
streams are not inherently slow here — four control samples ran 11-15 MB/s while
contended — but one stream is stuck with whichever CDN endpoint it lands on,
where a chunked download averages several. Check the rate of any large download
within the first minute rather than assuming it is slow because it is big.

`muse-glimmer` is the newest model here and carries the best published
benchmarks — Meta cite SWE-Bench Verified 76.0 — and it still finished last on
every efficiency measure in this loop while producing the same answer. Benchmarks
measure single-shot patch generation; this stack runs long multi-turn tool loops,
and the two do not rank models the same way. Worth retesting on harder issues,
where raw capability should matter more than it does on a four-criterion bug fix.

Correctness was verified independently against the four criteria rather than by
trusting each agent's own test suite.

Read it as a signal, not a verdict: one issue is one sample. But the direction is
interesting. `qwen3.6` used **2.5x fewer prompt tokens** — fewer, better-aimed
turns — and wrote the cleaner solution. It is slower per token, being dense where
`qwen3-coder` is a mixture of experts, which is why it wins on tokens and loses on
wall clock.

Token efficiency matters here more than it looks: fewer tokens per task means
less chance of hitting the 32K window that has already caused one silent
truncation failure. Wall clock matters least of all for work nobody is waiting on.

### Model architecture sets the context ceiling, not model size

Measured KV cost per token, which is what actually decides how much context fits:

| model | on disk | KV per token | max resident context |
|---|---|---|---|
| `qwen3-coder:30b` | 18.6 GB | 57 KB | ~48K |
| `qwen3:14b` | 9.3 GB | **166 KB** | ~80K |
| `gpt-oss:20b` | 13.8 GB | **2 KB** | **131,072** |

The obvious assumption — that a smaller model leaves more room for context — is
wrong. `qwen3:14b` is half the size of `qwen3-coder:30b` and its cache costs
three times more per token, because dense attention with many key/value heads is
what drives cache size, not parameter count.

`gpt-oss:20b` uses sliding-window attention, so its cache is nearly free. At its
full 131,072 context it occupies 13.11 GB and stays 100% on the GPU, leaving
about 10 GB of the card unused. On that model the KV-quantisation question is
moot, and so is the 32K ceiling that has caused every context failure here.

That spare VRAM is also the first credible answer to the concurrency problem.
With a cache this cheap, `OLLAMA_NUM_PARALLEL` can give several agent slots their
own context without exhausting the card — the GPU still shares compute between
them, so it is batching rather than true parallelism, but it is no longer the
hard queue that one 30B model imposes.

### qwen3.8:27b cannot run this loop

Not a capability judgement — it fails structurally.

```
InternalServerError: OpenAIException - system message must be at the beginning
```

`qwen3.8` ships `RENDERER qwen3.8`, a compiled renderer that permits a system
message only at position 0, and OpenHands inserts system reminders mid
conversation. Every turn returns 500. A four-message probe isolates it: only
`qwen3.8:27b` rejects a mid-conversation system message; `qwen3-coder:30b`,
`qwen3.6:27b`, `qwen3:32b`, `gpt-oss:20b` and `qwen3:14b` all accept it.

Known upstream: ollama issues
[#17754](https://github.com/ollama/ollama/issues/17754) and
[#17774](https://github.com/ollama/ollama/issues/17774). A Modelfile cannot fix
it, because the constraint is in the compiled renderer and `TEMPLATE` is only
`{{ .Prompt }}`. The known workaround is a proxy hop that merges every system
message into one at position 0.

## The Gitea testbed

`yalt/agent-testbed` on <https://gitea.example>, private, seeded with a small
Python package and three issues labelled `agent`.

The agent authenticates as **`vapula-bot`**, a dedicated Gitea account added
as a collaborator on that one repository. Its token lives on devhost at
`~/.config/agent-fleet/gitea-token`; workers never receive it, and the
controller pushes and opens pull requests itself.

Gitea token scopes are per-category, not per-repository: `write:repository`
grants access to every repo the account can see. A separate account added to one
repo is the only way to actually scope an agent's reach, which is why the bot
exists rather than a "repo-scoped" token.

devhost also has `tea` 0.15.1 at `~/.local/bin/tea`, logged in as the bot:

```sh
tea issues --login bot --repo yalt/agent-testbed
tea login add --name me --url https://gitea.example --token <your-token>
```

An ed25519 key for the devhost host user is at `~/.ssh/id_ed25519`, with
`~/.ssh/config` mapping `gitea.example` to `git@` with that key. It is a host
key, not available inside worker containers.

## The fleet scanner

`agent-fleet-scan.py` finds unclaimed issues across every repository the bot
collaborates on, claims them, and starts one worker per issue through
`fleet/launch.py`. The architecture and its reasoning are in
[design.md](design.md).

It runs from the user timer `agent-fleet-scan.timer` (every 15 minutes) as
`~/agent-fleet/controller/agent-fleet-scan.py --max-spawn 1 --token-stdin`.
Workers are detached containers, so they outlive the scan; later scans read
each worker's outcome, verify the candidate in a networkless verifier and open
the pull request. Each scan also reaps orphan workers and stale verifier
containers.

```sh
# by hand, on the host
cd ~/agent-fleet/controller
python3 agent-fleet-scan.py --dry-run --token-stdin < ~/.config/agent-fleet/gitea-token
```

History: from 2026-09-10 until the Canvas retirement the scan ran as a Canvas
automation ("Agent fleet scan", cron `*/15`), and idle runs deleted their own
conversations. The timer was the original implementation and is again the only
scheduler.

**Gitea's label filter is not a guarantee.** `GET /issues?labels=agent` returns
**every** open issue when the repository does not define that label. On
2026-09-10 that put all of Weltbon into scope the moment the bot was added, and
the scan claimed a real issue before it was caught. `open_issues()` now verifies
the repository defines the label and that each issue carries it; the server-side
filter is treated as an optimisation only.

First fleet run, 2026-09-10 (Canvas era): three issues claimed across two repositories and
worked concurrently, all three producing correct pull requests.

| Issue | Task | Result |
|---|---|---|
| `agent-testbed#2` | add `slugify` | implemented plus 9 assertions, 4 tests pass |
| `agent-testbed#3` | add `--json` to the CLI | correct output both with and without the flag, 3 tests pass |
| `agent-testbed-2#1` | `mean([])` raises | guarded, 3 tests pass |

Every one wrote the tests its issue asked for, none committed `__pycache__` once
a `.gitignore` existed, and a second scan run immediately afterwards claimed
nothing. Note what changed between this and the first failed attempt: compression
off, and the condenser triggering on tokens.

**To track another repository, add `vapula-bot` as a collaborator on it.**
There is no list to edit. Access and ownership are the same fact, so they cannot
drift apart. Removing the collaborator stops the tracking.

Issues are only picked up when labelled `agent`, so a repository being tracked
does not mean every issue in it gets worked.

The owner's own new repositories get that collaborator automatically each
scan; see [Bot access on the owner's new repositories](#bot-access-on-the-owners-new-repositories).

**Issue text is untrusted input to the worker**, which has a shell, so the
label only counts when a trusted user added it. The scanner reads the issue
timeline and takes the user who most recently added `agent`. Trusted users are
the repository owner when it is a user (an organisation repository has no
default human labeler), `vapula-bot` (which labels its own discoveries), anyone
in `fleet.trusted_labelers` in `~/.config/agent-fleet/fleet-settings.json`, and
for one repository, anyone listed under that repository in
`fleet.repo_trusted_labelers` in the same file (the `owner/repo` key matches
without case). Neither list can remove the defaults. The settings page does
not edit these lists yet; edit the file, and a later save from the page keeps
them:

```json
"fleet": {"max_direct_workers": 2, "usage_threshold": 70,
          "local_endpoint": "http://192.168.1.174:8080/v1",
          "trusted_labelers": ["purpleteam-bot"],
          "repo_trusted_labelers": {"acme/tools": ["dev-login"]}}
```

A bad entry (not a list of Gitea logins, a key that is not `owner/repo`, the
same repository twice) makes the file invalid: Vapula refuses the save and
the scanner falls back to the last good copy, as for any other settings error.

A repository's own `.fleet.json` can no longer add labelers, because anyone
who can push to the repository could add themselves. A `.fleet.json` that
still sets `trusted_labelers` is ignored, and each scan logs once
`<repo>: .fleet.json trusted_labelers is ignored; set it as fleet.repo_trusted_labelers in devhost's fleet-settings.json instead`.
Move those logins into `fleet.repo_trusted_labelers` and delete the key from
the repository.

An issue labelled by anyone else is skipped, never queued or claimed, and gets
one comment from the bot naming the labeler and the fix (the comment starts
with a hidden `<!-- fleet-untrusted-labeler:<event id> -->` marker, which is
what stops it repeating), and never more than one such comment per issue a
day. To accept it, a trusted user removes and re-applies `agent`, or the owner
adds the labeler to `fleet.trusted_labelers` or to the repository's entry in
`fleet.repo_trusted_labelers`. The scan log shows
`agent label applied by <user>, not a trusted labeler; skipped`. A timeline the
scanner cannot read in full logs `label timeline unreadable` and the issue waits
for a later scan; an issue list it cannot read in full logs
`issue list unreadable` and that repository's beads are left untouched.

**An issue edited after its label is not worked.** The worker runs the issue
text as it was when the scanner first saw the trusted label. That text is the
bead's own title and description. If the issue's title or body has changed
since then, dispatch does not launch it. The bead gets `hold:issue-edited`,
metadata `issue_edit_hold` says why, and the issue gets one comment starting
`<!-- fleet-issue-edited:<digest> -->`. The scan log shows `the issue was edited
after the trusted agent label; not launched, held for a trusted re-label`. To
have it worked as it now reads, a trusted user removes and re-applies `agent`.
The next scan logs `re-snapshotted after <user> re-applied the agent label; hold
released`. A label applied before the hold does not count.

**Nothing may change between the trusted label and the scan.** Gitea moves an
issue's `updated_at` on any edit, comment or label change, and a body edit
leaves no other trace. So the scanner takes text only when `updated_at` is
within 2 seconds of the trusted label event. This applies to a new pickup, a
re-snapshot, and a bead from before snapshots existed. Otherwise:

- a new issue is skipped with a comment starting
  `<!-- fleet-changed-after-label:<event id> -->`, and the log shows
  `changed after its agent label`;
- a held bead stays held, and the log shows `still held; the issue changed
  after <user> re-applied the agent label`.

Either way, re-apply `agent` and leave the issue alone until the next scan.
The fleet's own comments come before the re-label they ask for, so they never
block it.

**Known risk: grandfathered beads.** The check gates new pickups only. An issue
that already had a bead before 2026-10-12, whoever labelled it, keeps running
and is never re-checked. None was open when the check shipped, so there is no
sweep; if one turns up, close its bead by hand or remove its `agent` label.

The shared beads server intake is not covered: a repository enrolled for bead
intake runs whatever ready beads its database holds, so write access to that
database is the trust boundary there. The fleet only attaches to databases
`beads-enroll` made: a `.fleet.json` naming one the server lacks is skipped and
alerted each scan, never created (vap-uusz; see [beads.md](beads.md)). Design and limits:
[design.md](design.md#who-may-start-work-trusted-labelers).

The claim is the Gitea assignment. A second scan while agents are running skips
everything already assigned, which was verified by running the scan twice back to
back. Assigned issues with no pull request and no movement for 45 minutes are
treated as abandoned and released.

The spawn cap is 1 per scan (`--max-spawn 1`; it was 2 under Canvas), and that
is a hardware limit rather than caution: mlbox has one RTX 4090, `qwen3-coder:30b` fills 20.7 GiB of its 24 GiB, and ollama
serialises everything else. More agents produce a queue, not throughput. An
API-backed fleet has no such ceiling.

### Bot access on the owner's new repositories

Each scan adds the bot as a write collaborator on the owner's new
repositories, so a new repository is tracked without granting by hand. It runs
in the `bot-access` phase, after the bot's login is read and before the scan
lists tracked repositories, so a repository granted there is tracked by the
same scan. Gitea personal repositories share only through per-repository
collaborators and the bot cannot add itself, so this step uses a separate
**owner token** at `~/.config/agent-fleet/owner-gitea-token` on devhost. It
does nothing else.

What it does:

- Reads the owner's login (`GET /user`) with the owner token and the bot's
  login from the bot token. Neither is hard-coded.
- Lists the owner's repositories (`GET /user/repos`, every page, at most 20)
  and keeps those the owner owns that are not archived, not empty and not in
  `fleet.bot_grant_skip`.
- Grants only where the bot has no collaborator access at all:
  `GET /repos/{owner}/{repo}/collaborators/{bot}` returns 404, or, when that
  check is not decisive, `.../permission` says `none`. Then it sends
  `PUT /repos/{owner}/{repo}/collaborators/{bot}` with `{"permission": "write"}`.
  **It never changes an existing permission.** `yalt/Vapula` and
  `yalt/3D_Models` are deliberately read-only, and stay that way even when
  taken off the skip list.
- Logs each grant as `bot access: granted vapula-bot write on yalt/<repo>`. A
  dry run logs `would grant` and writes nothing.
- Has limits: at most 10 grants per scan, a 15 s timeout on each call, and a
  45 s budget for the whole step, checked between calls. Anything left over
  is picked up by the next scan.

A missing, empty or unreadable token, or one Gitea refuses (401/403, which
includes a token without `write:repository`), alerts once in Vapula's alerts
(`Bot access grants skipped: ...`) and the scan carries on. The last problem
is kept in the state directory as `owner-grant-alert`. A changed problem
alerts again, and a pass that works clears the marker. Other Gitea errors
only go to the scan log and are retried next scan. This step never fails a
scan.

The skip list is `fleet.bot_grant_skip` in
`~/.config/agent-fleet/fleet-settings.json`, a list of `owner/repo` names
matched without case. When it is absent, the default is
`["yalt/Vapula", "yalt/3D_Models"]`. A list in the file replaces the default,
so keep those two in it, and `[]` skips nothing. The settings page does not
edit it; edit the file, and a later save from the page keeps it:

```json
"fleet": {"max_direct_workers": 2, "usage_threshold": 70,
          "local_endpoint": "http://192.168.1.174:8080/v1",
          "bot_grant_skip": ["yalt/Vapula", "yalt/3D_Models", "yalt/private-notes"]}
```

**Creating the owner token.** The owner does this once; `deploy.sh` never
creates it. Signed in to Gitea as the owner, open Settings → Applications.
Generate a token with the scopes `write:repository` and `read:user`, then save
it on devhost:

```sh
ssh yalt@192.168.1.154 'umask 077; mkdir -p ~/.config/agent-fleet; \
    cat > ~/.config/agent-fleet/owner-gitea-token; chmod 600 ~/.config/agent-fleet/owner-gitea-token'
# paste the token, then Ctrl-D
```

The next scan uses it. Delete the file to turn the grants off; the scan then
alerts once and carries on.

### Owner decisions and the fork token

An abandoned dependency gets an owner-decision issue labelled
`maintenance-decision` and never `agent`. The owner answers it with exactly
one label: `maintenance-choice:swap`, `maintenance-choice:fork` or
`maintenance-choice:remove`. The scanner reads the issue timeline and acts only
when the repository owner added that label (not the bot, not a collaborator,
not a trusted labeler). It then adds `agent` itself, and the next sync creates
the bead with the choice after checking the timeline again. Two or more choice
labels get one comment asking for a single choice and nothing else. If someone
other than the bot adds `agent` before the owner has chosen, the scanner
removes it and says why, once. **Choices on organisation-owned repositories are
not acted on**: there is no single owner login, and the scan log says so.

For "remove", the worker records what users lose as `users_lose` in its
outcome file (status `removed`). The change is refused until it does. The list
is kept in bead metadata (`maintenance_users_lose`) and in the worker's final
report. It does not reach the PR body yet (vap-cxyn.21).

For "fork", the controller creates the fork on Forgejo under the owner's
account before the worker starts. It names it `<owner>/<upstream-repo>`, or
`<owner>/<upstream-repo>-fork` when that name is taken. It migrates it from
GitHub (`mirror: false`), gives the fleet bot write access, and then, as the
bot, opens an enrollment pull request on it adding `.fleet.json` with
maintenance on. The fleet never merges that PR: the owner protects the fork's
default branch and merges it. Running it again finds the fork and the PR and
creates neither again. An empty fork (a failed migration) stops the bead with
the reason, as do three failed attempts in a row.

Forgejo does not let one user create repositories in another user's namespace,
so this needs **the owner's own token** at `~/.config/vapula/fork-token` on
devhost. It does exactly two things: the migrate call, and adding the bot as a
write collaborator on the fork. Everything else uses the bot's token.
`deploy.sh` never creates it. With no token, the bead is marked `agent-stuck`
with a reason pointing here. The fleet never falls back to another token. The
owner mints it once, with repository write scope:

```sh
ssh 192.168.1.112 'docker exec -u git gitea gitea admin user generate-access-token \
    --username <owner> --token-name vapula-fork --scopes write:repository --raw' \
  | ssh yalt@192.168.1.154 'umask 077; mkdir -p ~/.config/vapula; cat > ~/.config/vapula/fork-token'
```

Then remove `agent-stuck` from the bead. The next scan creates the fork.

### Resuming a stuck bead

A stuck bead stays `in_progress` with its candidate kept. Removing
`agent-stuck` resumes it only for these holds (the bead's `publication_state`):

- `repair-stuck`: the retained candidate gets a fresh in-place repair, or a
  conflict repair goes back to waiting for CI.
- `ci-wait-stuck`: after the workflow or runner is fixed, the candidate waits
  for CI again with a fresh deadline.
- `merge-conflict`: after the conflict is resolved on the branch, the
  candidate waits for CI again. If it still conflicts it is marked again,
  with a fresh budget of conflict repairs.
- `test-tamper`: after the work is fixed or clarified, the refused
  candidate is dropped and the bead is queued from the start.

Every other hold ignores the label: failing at the top of the ladder,
exhausted CI remediation (the attempt count is kept in pull request comments),
and a closed pull request. Fix those by hand. A green, mergeable pull request
from the bot still merges while its bead is stuck. An enrollment hold clears
by itself once `.fleet.json` is fixed. The stall notice on the issue says
which of these applies.

### Red default-branch CI

Fleet merges are checked on the integration branch. The default branch's own
workflows, often upstream ones a fork inherits, run only after the owner merges
the review pull request, and nothing else reads them. So every maintenance
scan, due or not, reads the combined status of the default-branch head
(`fleet/maintenance_ci.py`). A `failure` or `error` starts an episode. The
episode files one issue, "Default branch `<branch>` CI is failing", labelled
`ci-failing` and never `agent`, so no worker takes it. The scan also records an
alert on every scan while the branch is red; the alert list counts the repeats.
Pending or missing statuses leave the episode open. The next green status
ends it (the owner closes the issue), and a later failure files a new issue
that links the previous one.
The episode is kept in the repository's maintenance scan state (`default_ci`).
If the status cannot be read, the scan log says `default-branch CI not read`
and the scan goes on.

## Team jobs

A team job lets several agents work one request across up to five
repositories. In Vapula, open Team jobs, then New team job, describe the
request and pick the repositories. A lead agent splits the request into
pieces; builders build them; a piece reviewer checks each one; a final reviewer
checks the whole. Everything runs through the same Vapula as chats and
direct tasks, so the usual usage gating and the fleet worker limit apply.

### The team

A team is a lead, one to eight builders, a piece reviewer, a final reviewer and
`max_parallel` (1 to 8), the number of pieces built at once. It is also capped
by the fleet's `max_direct_workers`, since every worker of every team job counts
against that limit. The default team is the **Default team** tab in Settings
(the `team` section of the fleet settings; `GET /api/settings` returns it, and
an old settings file gets one filled in on upgrade). A new job copies the
default team and keeps its own copy, so changing the default never touches jobs
already running.

To change one job's team, open the job and press **Change team**. That edits
only this job, can add or remove repositories, and wakes a job that needs you.
Every agent in a team must be unarchived and take direct tasks, or the job (or
the change) is refused. The lead is shown the team's builders cheapest tier first and picks a builder for each piece. Every model the fleet runs is an agent you can see in Fleet settings: nothing
reviews on a model that no agent has. If the piece reviewer would run the
same model that built the piece, another fleet agent reviews instead: the
first unarchived local agent that takes direct tasks and runs a model none of
the piece's builders used. That agent is the review's agent, so the piece's
note ("reviewed by Qwen (@qwen) instead of Forge: same model as the builder"),
the task map and the timeline name it. A different model is preferred, not
required: when no such agent exists, the team's piece reviewer reviews on the
builder's own model, and the piece's note, the review attempt's detail and the
job's timeline say it was a same-model review. If a piece's reviewer fails and
no other reviewer can replace it, the retry falls back once to the builder's
own local agent, unless the failed review already ran on its model; a second
failure waits for you. To avoid same-model reviews, add a local agent on
another model in Fleet settings. A leftover `review_models` key in
`config.json` is ignored.

### States

A job is in one of these states:

| State | Meaning |
|---|---|
| `queued` | Created, not started yet; the next tick starts it. |
| `leading` | The lead is running, or has been woken and will run next. |
| `running` | Pieces are building, in review, publishing or waiting for CI, or are ready to start. |
| `final-review` | The final reviewer is running over the integration branches. |
| `needs-you` | Nothing can move without you; the job's reason says why. |
| `merged` | The lead said done after an approving final review. |
| `failed` | Accepted by the store but not set by the team engine today. |

The cases that put a job in `needs-you`, each with its reason on the job: the
lead, piece reviewer or final reviewer is archived, deleted or cannot take
direct tasks ("change the team to continue"); the lead ran `lead_runs` times
without a piece merging; the lead's plan was refused too many times in a row; the final review found gaps
too many times; the lead finished with nothing left to run; or a step raised
repeated errors for 30 minutes. A message to the job, **Retry**, or **Change
team** resumes it, and resuming resets the lead-run, refused-plan and
final-round counters to zero. A removed builder is milder: its pending pieces
get a note and wait for the lead to reassign them.

A piece goes `pending`, `building`, `reviewing`, `publishing`, `awaiting-ci`,
`merged`; or ends `stuck` or `cancelled`. A builder or reviewer that fails once
is retried once; a second failure sticks the piece. If the piece reviewer fails
twice in a round, the piece is approved without review and its note says so.

### Limits

The caps live in `config.json` under `"team"`, an object of positive
integers. They let a job run for days while it keeps making progress: they
bound unfinished work and stalls, not the job's lifetime. Any key you leave out
keeps its default. A bad key or value stops Vapula starting with a
config error that lists the valid names. The service reads the file at start,
so restart `vapula` after a change.

| Key | Default | What it caps |
|---|---|---|
| `pieces` | 12 | Unfinished pieces (pending, building, reviewing, publishing or awaiting CI) at once. Merged, stuck and cancelled pieces do not count, so a job may keep adding pieces in batches (piece ids run to `p999`). |
| `lead_runs` | 25 | Lead runs in a row without a piece merging before the job needs you. Every merged piece resets the count. |
| `invalid_batches` | 2 | Refused lead plans in a row before the job needs you. |
| `review_rounds` | 2 | Times a piece reviewer may ask for changes before the piece is stuck. |
| `final_rounds` | 2 | Final reviews before the job needs you. |
| `worker_budget` | none | Ceiling on the credential broker budget of a frontier (Claude or Codex) lead or piece reviewer. Left out, they get the repository's `broker_budget` (3000000 by default). Builders always get the repository's `broker_budget`; local workers are unaffected. The old name `budget` is still read as `worker_budget`; setting both is a config error. |
| `final_review_budget` | 800000 | Ceiling on the final reviewer's broker budget when it runs on a frontier tier. |

```json
{ "team": { "pieces": 20, "worker_budget": 300000 } }
```

A worker that stops because the broker refused it with `budget exhausted`
says so: a builder's piece note reads `the builder ended ERROR: budget
exhausted`, and a final reviewer's `final-review-failed` checkpoint carries the
same text, so the lead sees it.

Resuming a job also resets `lead_runs`, `invalid_batches` and
`final_rounds`. The lead sees what is left in its state file as `pieces_left` (unfinished
pieces it may still add) and `lead_runs_left` (runs left before it must merge
something).

### What the workers see

Each worker gets its own workspace directory under `FLEET_WORKSPACE_ROOT`,
named `<job>-lead<n>`, `<job>-<piece>-build<n>`, `<job>-<piece>-review<n>` and
`<job>-final<n>`. What is inside depends on the role:

- The lead's workspace holds `.fleet-lead-state.json`, which the lead reads:
  the request, your messages, the repositories, the builders (cheapest first),
  every piece with its state, note, PR and review notes, earlier final reviews,
  the checkpoints that woke it and the limits left. The lead writes
  `.fleet-lead.json`, a list of actions (`say`, `read_repos`, `ask_repo`,
  `add_pieces`, `reassign`, `cancel_pieces`, `final_review`, `done`). The
  Vapula validates the whole batch and removes the file; an invalid batch is
  refused whole and the lead is told why. `done` is refused unless a final
  review approved after the last merge. The first repository is the workspace
  itself; the job's other repositories, and any the lead asked to read with
  `read_repos`, are checked out read-only under
  `.fleet-repos/<owner>__<name>/`.
- A piece reviewer's workspace holds `.fleet-review.json`, its verdict
  (`approve` or `changes`, with notes).
- A final reviewer's workspace holds `.fleet-final-review.json`, its verdict
  (`approve` or `gaps`), and the job's other repositories under `.fleet-repos/`.
- A builder gets only the piece's repository.

Once an hour Vapula removes the workspaces, trusted `-controller` copies and
side files (`.pr-body.md`, `.bead*.json`, ...) of every chat and team job that
ended `merged` or `failed` more than 7 days ago (`engine.WORKSPACE_RETENTION`,
vap-nf4a). The chat or job, its messages and its history stay; Delete still
forgets it. A `stalled` or `stopped` one can be retried, so its workspaces stay
until it is deleted. Nothing is removed while one of its workers runs, a
verification runs in one of its checkouts, or the controller still owes it
follow-through (review pulls, closing beads, undelivered callbacks).
One sweep clears at most 10 threads; a backlog is cleared a minute apart. The scanner's own
workspaces (`<owner>-<repo>-issue-<n>`, `-bead-`, `-pr-`) are not touched.

### Pieces and pull requests

Each repository has an integration branch (`integration` unless its settings
say otherwise), created from the default branch when the job first needs it.
A piece's builder works on its own branch cut from that branch. After the
piece reviewer approves, Vapula pushes the branch and opens a pull
request into the integration branch, then waits for CI. A green PR is merged
by Vapula (or by the scanner, which may get there first). A PR whose
merge conflicts is closed and the piece rebuilt on the new integration branch,
once; a second conflict sticks it. Nothing reaches the default branch from a
team job; merging integration into it is yours. When the job finishes, the
Vapula opens a pull request from each repository's integration branch into
its default branch, if the integration branch is ahead, listing the job's
epics, pieces and their pull requests with the completion summary. An open one
(the scanner's, or an earlier job's) is reused and its description replaced.
The finished job's message links them, the job's header the job repository's
one; the fleet never merges them.
If Gitea fails, Vapula retries every minute until it opens.

### Reading a stuck piece

A `stuck` piece is shown in the job's graph with its note. The lead wakes on
it and decides: reassign it to another builder, cancel it, or add pieces around it.
If the lead leaves it, the job parks in `needs-you` once nothing else is left to run.
To see why it stuck, read in this order:

1. The piece's note: the reason (the builder ended with a bad status, the
   reviewer still asked for changes after the allowed rounds, CI failed, no CI
   checks after 30 minutes, the PR was closed unmerged, or a second conflict).
2. Its last review: the piece reviewer's verdict and notes are listed under the
   piece in the job.
3. Its PR, linked from the piece. A stuck piece has its open PR closed with the
   reason, so look at the closed PR and its CI run, and the builder's events
   under `Builder · <piece>`.

### Using it from the job API

A client with a bearer token creates a team job with `POST /api/v1/jobs` and
`"kind": "team"`, an `instruction`, `repos` (one to five `owner/name`) and
optionally a `team` (all five fields, or omitted for the default team). The
rest, `GET /api/v1/jobs/<id>`, messages and callbacks, work as for a direct
job. The client's `repos` globs must allow every repository and its `contacts`
must include every agent in the team, the default team's agents too, or the
request is refused naming the field. A team job counts toward the client's
`max_open_jobs` with its direct jobs.

### Beads mirror

Each team job gets an epic, and each piece a child bead with its dependencies,
in Vapula's own bd workspace (`~/agent-fleet/beads/messenger`, or
`VAPULA_BEADS_DIR`), closed as pieces merge or are cancelled and when
the job is done. It is a view only. If `bd` fails, Vapula logs
`beads mirror failed` and the job carries on, so a missing mirror never means a
lost piece.

### Known gaps

- There is no Stop or Delete for chats or jobs yet (bead vap-9ci). A job you no
  longer want can only be left in `needs-you` or `merged`; archiving its lead
  parks it in `needs-you`, and open PRs and branches must be closed by hand.
- A restart keeps merged pieces. Fleet workers keep running and are watched
  again, but OpenCode workers are interrupted: their pieces restart, and an
  interrupted lead run is run again.

## Live-check sandbox (Sysbox)

Live checks (maintenance upkeep spec, "The live check") run a repository's
scenario inside a Docker-in-Docker container with its own engine, never
against devhost's real Docker socket. That container runs under the Sysbox
runtime, so the inner `dockerd` works without `--privileged`. Sysbox is
registered as an extra runtime, `sysbox-runc`. Docker's default runtime stays
`runc`, so workers and every other container run as before.

`deploy.sh` installs it as its last step with `scripts/sysbox-install.sh`
(sysbox-ce 0.7.1, the `.deb` from the GitHub release, checked against a
pinned sha256). Once `docker info` lists `sysbox-runc`, the step does nothing.
It skips with a warning, and leaves the deploy and devhost as they were, when
less than 5 GB is free under `/var/lib/docker` (vap-74wp) or the download
fails. A failed install or verification fails the deploy.

The package's own installer would add `"bip": "172.20.0.1/16"` and a
172.25.0.0/16 address pool to `/etc/docker/daemon.json` and restart Docker,
and it refuses while any container exists. That would move docker0 off
172.17.0.1, where search, the catalog and Vapula's worker listener live, onto
fleet-workers' 172.20.0.0/16. So the script first writes both keys with
the values Docker already uses: docker0's current address and Docker's
built-in pools. The installer then only adds the runtime and reloads `dockerd`
with SIGHUP, which stops no container. The `daemon.json` from before is kept
as `/etc/docker/daemon.json.pre-sysbox`. A `bip` or pool list that is already
set is never changed.

The installer also starts `sysbox-mgr.service` and `sysbox-fs.service`, adds a
`sysbox` user and raises inotify, keyring and `pid_max` sysctls.

Checks:

```bash
docker info --format '{{json .Runtimes}}' | jq 'keys'   # includes "sysbox-runc"
docker info --format '{{.DefaultRuntime}}'               # runc
systemctl status sysbox-mgr sysbox-fs --no-pager
docker run --rm --runtime=sysbox-runc docker:29-dind dockerd --version
# a nested engine, no --privileged:
docker run -d --name sysbox-smoke --runtime=sysbox-runc docker:29-dind
docker exec sysbox-smoke sh -c 'until docker info >/dev/null 2>&1; do sleep 1; done; docker run --rm hello-world'
docker rm -f sysbox-smoke
```

To remove it: `sudo apt-get purge sysbox-ce`, then take `sysbox-runc` out of
`runtimes` in `daemon.json` and `sudo kill -HUP $(pidof dockerd)`. Leave `bip`
and `default-address-pools` in place, since they match Docker's defaults.

### Where the scenario lives

A repository's scenario script (`maintenance.scenario.path` in `.fleet.json`)
lives in a directory of its own, such as `live-check/scenario.sh`, next to its
own helper files and any Dockerfile it builds. A maintenance fix may not change
anything in that directory, so a candidate cannot prove itself with a scenario
it rewrote. A script in `src/` would therefore refuse every fix to the program
there, and a script at the repository root would protect only itself.

The controller refuses a scenario candidate whose script is at the repository
root or in a directory that already holds other repository files, and sends it back
to the worker for repair with the reason. An owner writing the scenario by hand
should follow the same rule.

## Open items

- A/B `--lossless` and `--protect-tool-results` against passthrough on the same
  issue, and re-enable compression only if a mode measurably beats 199,421
  prompt tokens per completed task.
- Confirm both services come back after an actual devhost reboot.
- Teach the agent to add a `.gitignore` habit: both runs committed `__pycache__`
  until one was added to the repo.
- Work issues 2 and 3 to see whether the local model handles a feature request as
  well as it handled a one-line bug fix.
- Consider adding the Anthropic path as a second backend. `OPENAI_TARGET_API_URL`
  and one allowlist entry are all that separates the two.
