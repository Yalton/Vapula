# OpenHands and Headroom on devhost — design

Date: 2026-09-09
Status: implemented and verified 2026-09-09. Operational detail lives in
`devhost-agents-runbook.md`; this file is the design record.

## Goal

Run the OpenHands Agent Canvas on devhost (192.168.1.154) against the local
models on mlbox (192.168.1.210), with the Headroom compression proxy between
them, so agent work can be tested without sending anything to a paid API.

## Correction to the original premise

The request was framed as "reduced token usage". Against local models, tokens
cost no money, so Headroom does not save anything billable on this path. What it
buys here is context headroom and prefill speed.

That turns out to matter more than the cost framing would have. mlbox has a
single RTX 4090 with 24 GiB. Loading `qwen3-coder:30b` at ollama's default 32768
context already consumes 20.7 GiB of it, leaving roughly 3 GiB. Raising the
context window would push the KV cache into system RAM and collapse throughput,
so 32K is a hard ceiling set by VRAM, not a setting to be tuned. OpenHands system
prompts plus tool output exceed 32K readily, and ollama truncates silently when
they do. Compression is therefore the mechanism that makes the window usable, not
an optimisation layered on top of a working system.

Real cost savings remain available on the Anthropic path. The design keeps that
one line away.

## Topology

```
Canvas container (devhost, 0.0.0.0:8000)
   └─ LLM base URL http://172.17.0.1:8787/v1
        └─ headroom proxy (devhost host, bound to docker0 only)
             └─ OPENAI_TARGET_API_URL=http://192.168.1.210:11434/v1 (ollama)
```

Headroom binds the docker0 host address rather than `0.0.0.0`, so containers
reach it and the LAN does not.

## Component decisions

**Headroom runs on the host as a uv tool under a systemd user unit**, not in a
container. There is no official image, and the CLI subcommands that make the
proxy worth running — `savings`, `inspect`, `doctor` — are wanted on the host.

**OpenHands runs under Docker Compose**, the sandboxed option upstream
documents. The npm and from-source installs give the agent the whole filesystem;
upstream's own README warns about this twice.

**Model:** `qwen3-coder:30b`, which advertises `tools` and not `thinking` — the
right shape for an agent loop. `qwen3.8:27b` is the fallback.

## Configuration facts, verified against the installed build

These were read out of headroom 0.37.0 rather than the documentation.

- The proxy's upstream comes from `OPENAI_TARGET_API_URL` (`settings_store.py:686`).
- Upstreams that resolve to RFC1918 addresses are rejected as SSRF unless listed
  in `HEADROOM_ALLOWED_BASE_URLS` (`proxy/upstream_guard.py:31`). mlbox is
  192.168.1.210, so without that variable every request fails closed.
- `headroom wrap openhands` exists (`cli/wrap.py:7380`) but wraps the OpenHands
  CLI, not the Canvas container. It is not usable here.
- Setting the target to `.../v1` does not produce a doubled `/v1`. Confirmed by
  a live request through a local proxy: HTTP 200, correct completion.

`HEADROOM_MODE=token` is chosen over the `cache` default. Cache mode freezes
prior turns to protect a provider's prefix cache; ollama has no such billing
surface, and context headroom is the objective, so the more aggressive mode is
correct here.

## Security boundary

Canvas binds `0.0.0.0:8000` with no authentication in front of it. Any host on
the LAN can open the UI and drive an agent with write access to everything
mounted into the container. This is a deliberate choice made for convenience on
a trusted LAN.

The containment is scope rather than authentication: only an empty scratch
directory, `~/openhands/projects`, is mounted, and Docker keeps the agent out of
the rest of the box. Before `PROJECTS_PATH` is pointed at real code, the
exposure decision should be revisited — authentication in front of the UI, or a
loopback binding reached over an SSH tunnel.

No API key is stored: the ollama path needs none.

## Verification gates

1. `curl` the proxy's `/v1/chat/completions` and get a real completion from
   ollama, before Canvas is started at all.
2. `headroom doctor`.
3. Canvas end to end, with one trivial agent task against the scratch directory.
4. `headroom savings` for a figure measured on this traffic, replacing the
   vendor benchmark numbers currently quoted in `Headroom/README.md`.

## Out of scope

Automation Server, Slack and GitHub triggers, the Anthropic backend, and giving
the agent a real project. Each is a deliberate follow-up.
