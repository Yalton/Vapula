# devhost agent stack — OpenHands and Headroom

> **Retired 2026-10-04.** The OpenHands Canvas container, its compose files and the
> Canvas integration were removed from devhost. The fleet now runs workers through
> `OpenHands/devhost/fleet/launch.py` (OpenCode and the Claude Code CLI) and Fleet
> Messenger replaces the Canvas UI. Canvas sections below are historical.

Built 2026-09-09. Operational.

OpenHands Agent Canvas runs on devhost and drives the local models on mlbox, with
the Headroom compression proxy between them. Nothing on this path reaches a paid
API, so agent behaviour can be exercised at no cost per token.

## What is running

| | |
|---|---|
| Host | devhost, 192.168.1.154, Debian 12, 8 vCPU, 15 GiB RAM, Docker 29.4.3 |
| Canvas | `ghcr.io/openhands/agent-canvas:1.17.0`, container `openhands-agent-canvas` |
| UI | <http://192.168.1.154:8000/canvas> — LAN-reachable |
| Proxy | headroom 0.37.0, uv tool, systemd user unit `headroom-proxy` |
| Models | ollama 0.32.12 on mlbox, 192.168.1.210, RTX 4090 24 GiB |
| Agent model | `openai/qwen3-coder:30b` |

```
Canvas container (devhost, 0.0.0.0:8000)
   └─ base URL http://172.17.0.1:8787/v1
        └─ headroom proxy (devhost host, docker0 bind)
             └─ http://192.168.1.210:11434/v1  (ollama on mlbox)
```

Repo copies of every file installed: `Headroom/devhost/` and `OpenHands/devhost/`.
Design rationale: `docs/superpowers/specs/2026-09-09-devhost-openhands-headroom-design.md`.

| Installed path on devhost | Repo copy |
|---|---|
| `~/.config/headroom/proxy.env` | `Headroom/devhost/proxy.env` |
| `~/.config/systemd/user/headroom-proxy.service` | `Headroom/devhost/headroom-proxy.service` |
| `~/.config/systemd/user/headroom-proxy.service.d/passthrough.conf` | `Headroom/devhost/headroom-proxy-passthrough.conf` |
| `~/openhands/agent-sandbox-setup.sh` | `OpenHands/devhost/agent-sandbox-setup.sh` |
| `~/.config/systemd/user/headroom-loopback.{socket,service}` | `Headroom/devhost/` |
| `~/openhands/compose.yaml` | `OpenHands/devhost/compose.yaml` |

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

Set the condenser to trigger on tokens, well under the window:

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
systemctl --user restart headroom-proxy
journalctl --user -u headroom-proxy -f

# canvas
cd ~/openhands && docker compose ps
cd ~/openhands && docker compose restart
docker logs -f openhands-agent-canvas

# measurement
headroom doctor
headroom savings
headroom inspect            # original vs compressed for recent traffic
tail -f ~/.headroom/logs/proxy-requests.jsonl
```

The Canvas API key lives at `~/.openhands/agent-canvas/api-key.txt`, mode 0600
and owned by uid 10001, so reading it needs `sudo`:

```sh
K=$(sudo cat ~/.openhands/agent-canvas/api-key.txt)
curl -H "X-Session-API-Key: $K" http://127.0.0.1:8000/api/settings
```

## Gotchas found while building this

**The mounted directories must be owned by uid 10001.** The container runs as
`openhands`, uid 10001. With host directories owned by uid 1000 the agent server
dies at startup with `sqlite3.OperationalError: unable to open database file`,
buried under a long SQLAlchemy traceback. Upstream's quickstart does not mention
this because Docker Desktop maps ownership and Linux does not. Both `~/.openhands`
and the projects directory are `chown 10001:1000`, group-writable and setgid, so
the container owns them and your own user can still get in through the group.

Files the agent creates still land as mode 0600 owned by 10001, so reading them
from a shell needs `sudo`.

**Canvas ignores `LLM_*` and `OPENAI_*` environment variables.** They were in the
first version of the compose file and did nothing; the model stayed at the
default `gpt-5.5` with a null base URL. Configuration lives in Canvas's own
settings store under `~/.openhands`, set through the UI or a PATCH to
`/api/settings`. The store survives `docker compose up --force-recreate`, which
was verified. The working PATCH body is in the compose file's comments; note the
field is `agent_settings_diff`, and a request built around `agent_settings` is
rejected.

**`headroom doctor` probes 127.0.0.1 and has no host override.** The proxy binds
docker0 (172.17.0.1) so containers can reach it and the LAN cannot, which makes
doctor report the proxy as down. Rather than move the proxy onto the LAN, a
`systemd-socket-proxyd` unit provides a loopback entrance on 127.0.0.1:8787. That
also lets any agent running directly on devhost use the ordinary
`OPENAI_BASE_URL=http://127.0.0.1:8787/v1`.

**Headroom refuses RFC1918 upstreams by default.** mlbox is a private address, so
without `HEADROOM_ALLOWED_BASE_URLS` every request fails closed as SSRF. This is
the single most important line in `proxy.env`.

**32K of context is a VRAM ceiling, not a setting.** `qwen3-coder:30b` at
ollama's default 32768 context occupies 20.7 GiB of the 4090's 24 GiB. Raising
the window pushes the KV cache into system RAM and throughput collapses. ollama
truncates silently when a request exceeds the window, so long agent sessions will
degrade rather than error. mlbox was deliberately left unchanged. This is the
strongest argument for the compression proxy on this path: it is what makes the
window usable, not a cost optimisation.

**Secrets reach a command only if the command names them.** This one costs an
hour if you do not know it. The SDK's secret registry scans each bash command for
secret keys and injects only the ones it finds
(`sdk/conversation/secret_registry.py`: "scans the command for any secret keys
and injects the corresponding" values). So this gets nothing:

```sh
python3 /home/openhands/.openhands/agent-fleet-scan.py        # no secrets injected
```

and this gets both:

```sh
GITEA_TOKEN="$GITEA_TOKEN" CANVAS_API_KEY="$CANVAS_API_KEY" \
  python3 /home/openhands/.openhands/agent-fleet-scan.py
```

The first version failed with a `FileNotFoundError` on the token file, because
the script fell through to its on-disk fallback. Worker agents were unaffected
throughout, since their `git clone` and `curl` lines mention `$GITEA_TOKEN`
naturally.

**Automation runs execute inside the Canvas container**, under
`~/.openhands/workspaces/automation-runs/<id>`, not in a separate sandbox. So
`http://127.0.0.1:8000` reaches Canvas from inside a run, anything under
`~/.openhands` is readable, and `host.docker.internal` does not resolve. Verified
by a probe run: `127.0.0.1:8000`, `172.17.0.1:8000` and `192.168.1.154:8000` all
returned 200.

## Security

The UI is on `0.0.0.0:8000` across the LAN. It is not open, as first assumed:
Canvas generates an API key at first start and `/api/*` returns `Unauthorized`
without it.

Containment is still mostly scope. Only `~/openhands/projects` is mounted, so the
agent sees nothing else on the box, and the ollama path stores no provider
credentials. Before `PROJECTS_PATH` is pointed at real code, revisit this: an
agent with write access to a real tree, reachable from the whole LAN, is a
different proposition from an empty scratch directory.

The proxy is not LAN-exposed; it listens on docker0 and loopback only.

## Persistence

`loginctl enable-linger yalt` is set, so the proxy user unit starts at boot
without a login. Canvas has `restart: unless-stopped`. Neither has been through a
real reboot yet — devhost was left running because other containers are on it.

## Agent backends

Three are configured and each has been run end to end.

| Profile | Kind | Backend | Cost |
|---|---|---|---|
| `default` | `openhands` | `qwen3-coder:30b` via Headroom to ollama | free |
| `claude-fleet` | `acp` | `claude-code`, model `sonnet` | Claude subscription |
| `codex-fleet` | `acp` | `codex` | ChatGPT subscription |

Verified 2026-09-10: `claude-fleet` returned `CLAUDE ACP OK.` and `codex-fleet`
returned `CODEX ACP OK`, both authenticating from mounted credentials.

**ACP does not launch the `claude` or `codex` CLIs.** It `npx`-launches adapter
packages — `@agentclientprotocol/claude-agent-acp` and
`@agentclientprotocol/codex-acp` — so what matters is where those adapters look
for credentials, not which CLI is on `PATH`. Installing the CLIs is not what
makes a fleet work.

Credentials are mounted from the host at the adapters' default lookup paths:

| Host | Container | Holds |
|---|---|---|
| `~/agent-fleet/claude-home` | `/home/openhands/.claude` | `.credentials.json` |
| `~/agent-fleet/codex-home` | `/home/openhands/.codex` | `auth.json`, `config.toml` |

Both are mode 600 owned by uid 10001, and being mounted they survive a container
recreate. Revoking a fleet is deleting one directory.

The SDK prefers a file-backed subscription login and falls back to an API key
(`CODEX_API_KEY` / `OPENAI_API_KEY`, or `ANTHROPIC_API_KEY`). That preference
matters for cost control: **an API key has no utilization window**, so the usage
gate below has nothing to read on that path.

These are OAuth tokens and they refresh. A copied credential can go stale, and
that surfaces as an authentication failure rather than a wrong answer. Re-copy
from the workstation when it happens.

The first spawn of each is slow because the adapter is fetched through `npx`.
`acp_startup_timeout` covers spawn, handshake and session creation.

## Usage gating

`agent-fleet-scan.py` refuses to start work once a fleet's subscription window is
mostly spent. It reads Headroom's `/stats`, checked **before** any claim, so a
closed gate leaves issues unclaimed for the next cycle rather than parking them
assigned but unworked.

| Variable | Default | Meaning |
|---|---|---|
| `FLEET_BACKEND` | `local` | `local`, `claude` or `codex`; `local` disables the gate |
| `FLEET_USAGE_THRESHOLD` | `75` | percent of the window at which work stops |
| `FLEET_ON_UNKNOWN_USAGE` | `allow-once` | `allow-once`, `allow` or `block` |
| `HEADROOM_STATS_URL` | `http://172.17.0.1:8787/stats` | where the figures come from |

Claude reads `seven_day.utilization_pct`, Codex reads
`rate_limit.primary_window.used_percent`. Both are the vendors' own 0-100
figures, and both carry a reset time, so a blocked run says when it will lift.

Headroom has no figure until traffic has flowed through it, which is why
`allow-once` exists: it spends exactly one blind run per backend to prime the
poller, records that in `~/.local/state/agent-fleet/blind-run-<backend>`, and
blocks afterwards until a real figure appears. `--ignore-usage-gate` overrides it
for a manual run.

## Claude Code configuration on devhost

The workstation's global Claude Code configuration was copied to devhost on
2026-09-10, so an agent there behaves the way one here does:

- `~/.claude/settings.json` and `settings.local.json` — model, hooks, enabled
  plugins, known marketplaces, permissions.
- `~/.claude/skills/` — `project-notes`, `notes-to-repo`, `notes-from-repo`.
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
rsync -a --delete ~/.claude/skills/  192.168.1.154:~/.claude/skills/
rsync -a --delete ~/.claude/plugins/ 192.168.1.154:~/.claude/plugins/
scp ~/.claude/settings.json ~/.claude/settings.local.json 192.168.1.154:~/.claude/
```

Note the `SessionStart` hook in `settings.json` calls `lore`, which is not
installed on devhost. It ends in `|| true`, so it fails silently rather than
breaking sessions.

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

Once the window is larger, raise the fleet's `condenser.max_tokens` above 22,000.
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

The agent authenticates as **`openhands-bot`**, a dedicated Gitea account added
as a collaborator on that one repository. Its token is stored as the Canvas
secret `GITEA_TOKEN` and reaches the agent as an environment variable.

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
key, not available inside the agent container; the agent pushes over HTTPS with
the bot token.

## The fleet scanner

`agent-fleet-scan.py` finds unclaimed issues across every repository the bot
collaborates on, claims them, and starts one agent per issue. The architecture
and its reasoning are in [agent-fleet-design.md](agent-fleet-design.md).

It runs as a **Canvas automation** ("Agent fleet scan", cron `*/15 * * * *`,
America/Chicago), so its schedule, run history and failures appear on the
Automations dashboard at <http://192.168.1.154:8000/canvas/automations>.

The automation's prompt does not contain the logic. Its entire job is to run one
command; the scan itself stays deterministic Python. Claiming issues is
bookkeeping, and handing it to a 30B model buys unreliability for tokens — the
same model, left to interpret a task, previously talked itself out of a bug it
had been asked to fix.

The script lives at `~/.openhands/agent-fleet-scan.py` on the host, which is
`/home/openhands/.openhands/agent-fleet-scan.py` inside the container. That
directory is a mounted volume, so it survives container recreation, and
automation runs execute inside the Canvas container itself and can read it
directly. The copy in `~/openhands/` is for running by hand.

```sh
# by hand, on the host
python3 ~/openhands/agent-fleet-scan.py --dry-run     # decide nothing, report everything
python3 ~/openhands/agent-fleet-scan.py --max-spawn 3 # run once

# the automation
K=$(sudo cat ~/.openhands/agent-canvas/api-key.txt)
A=427816ee-7f48-40cd-a5c7-a283780d7661
curl -s -X POST -H "X-Session-API-Key: $K" -H 'Content-Type: application/json' \
  -d '{}' http://127.0.0.1:8000/api/automation/v1/$A/dispatch     # run now
curl -s -H "X-Session-API-Key: $K" http://127.0.0.1:8000/api/automation/v1/$A/runs
```

**Idle scans delete their own conversations.** Every automation run creates a
conversation, and at four an hour the ones that found nothing bury the ones that
matter. A run that spawns no agents deletes the conversations queued by earlier
idle runs, then queues its own — deferred by one cycle, because a run cannot
delete the conversation it is still executing inside. Runs that spawned work are
never queued, and worker conversations are never touched.

The queue is `pending-delete.json` in the state directory, which defaults to
`/home/openhands/.openhands/agent-fleet-state` inside the container (mounted, so
it survives a recreate) and `~/.local/state/agent-fleet` on the host.

Steady state is one idle scan conversation visible at a time. Verified by
dispatching twice: the first run queued itself, the second deleted it (the
conversation then returns 404) and queued its own.

Automation-run conversations are identifiable by a `working_dir` under
`~/.openhands/workspaces/automation-runs/<run_id>`, which is also how a run finds
its own conversation id. Worker conversations have `/projects` instead. To prune
a backlog by hand, filter on that and DELETE each id.

Note `GET /api/conversations/search` silently returns **zero items** for
`limit=200` rather than reporting the limit as invalid. 100 works.

**Gitea's label filter is not a guarantee.** `GET /issues?labels=agent` returns
**every** open issue when the repository does not define that label. On
2026-09-10 that put all of Weltbon into scope the moment the bot was added, and
the scan claimed a real issue before it was caught. `open_issues()` now verifies
the repository defines the label and that each issue carries it; the server-side
filter is treated as an optimisation only.

A `agent-fleet-scan.timer` systemd unit also exists and is **disabled**. It was
the original implementation; two scanners running at once is exactly the race the
claim protocol should not have to absorb. Keep only one enabled.

First fleet run, 2026-09-10: three issues claimed across two repositories and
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

**To track another repository, add `openhands-bot` as a collaborator on it.**
There is no list to edit. Access and ownership are the same fact, so they cannot
drift apart. Removing the collaborator stops the tracking.

Issues are only picked up when labelled `agent`, so a repository being tracked
does not mean every issue in it gets worked.

The claim is the Gitea assignment. A second scan while agents are running skips
everything already assigned, which was verified by running the scan twice back to
back. Assigned issues with no pull request and no movement for 45 minutes are
treated as abandoned and released.

The spawn cap is 2 per cycle, and that is a hardware limit rather than caution:
mlbox has one RTX 4090, `qwen3-coder:30b` fills 20.7 GiB of its 24 GiB, and ollama
serialises everything else. More agents produce a queue, not throughput. An
API-backed fleet has no such ceiling.

## Open items

- A/B `--lossless` and `--protect-tool-results` against passthrough on the same
  issue, and re-enable compression only if a mode measurably beats 199,421
  prompt tokens per completed task.
- Confirm both services come back after an actual devhost reboot.
- Decide the first real project to mount, and settle authentication in front of
  the UI at the same time.
- Teach the agent to add a `.gitignore` habit: both runs committed `__pycache__`
  until one was added to the repo.
- Work issues 2 and 3 to see whether the local model handles a feature request as
  well as it handled a one-line bug fix.
- Consider adding the Anthropic path as a second backend. `OPENAI_TARGET_API_URL`
  and one allowlist entry are all that separates the two.
