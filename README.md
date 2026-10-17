# Vapula

A self-hosted AI software-development stack running on devhost
(192.168.1.154), with inference on mlbox (192.168.1.210).

The premise is that no single coding agent is the system. The stack is assembled
from layers that can be swapped independently: agent runtimes, context
management, semantic retrieval, documentation retrieval, persistent task state,
and development methodology.

## Contents

| | Layer | Status |
|---|---|---|
| [docs/runbook.md](docs/runbook.md) | **Start here.** The running deployment: what is up, routine commands, gotchas | operational |
| [docs/design.md](docs/design.md) | Multiple agent fleets tracking many repos, claiming issues without collision | built; local, codex and claude tiers |
| [controller/](controller/) | Fleet controller: scanner, Fleet Messenger, broker, worker image (moved from `OpenHands/devhost/`; Canvas retired 2026-10-04) | running |
| [bin/](bin/) | Workstation tools: `beads-enroll`, `beads-doctor`, `beads-migrate`, `fleet-handoff`, `fleet-handoff-mcp` | in use |
| [docs/headroom.md](docs/headroom.md) | Context compression proxy | running, compression disabled — see below |
| [docs/context7.md](docs/context7.md) | Documentation retrieval | **tabled** — hosted service, 1,000 free calls/month, spends context |
| [docs/beads.md](docs/beads.md) | Persistent task graph | the fleet's queue and per-repo agent memory |
| [docs/superpowers/specs/](docs/superpowers/specs/) | Design records | — |

## What is actually running

```text
                        DEVELOPER
                            |
     Fleet Messenger (devhost:8800)    agent-fleet-scan.timer
                     \                  /
                  fleet/launch.py (one worker container per task)
              +-------------+-------------+
              |             |             |
         local tier     codex tier     claude tier
          OpenCode       OpenCode      Claude Code CLI
              |             \             /
     Headroom proxy       credential broker (devhost:8790)
      (devhost:8787)        ChatGPT / Claude subscriptions
              |
     ollama on mlbox -- RTX 4090, 24 GiB
```

The scanner runs every 15 minutes, claims unclaimed `agent` issues in Gitea by
assignment, and starts one worker per issue. The controller verifies each result
and opens the pull request; nothing merges without a human. OpenHands Agent
Canvas, the original runtime and UI, was retired on 2026-10-04.

## What has been learned so far

These are measured results from this hardware, not expectations. Each is written
up where it belongs; collected here because they shape what to build next.

**Compression can cost more than it saves.** Headroom's token mode rewrote prose
inside file content an agent had already read. The agent wrote the mangled text
back to disk and spent its remaining turns repairing damage it could not see. The
same issue, same model, same prompt: 581,649 prompt tokens and a wrong result
with compression on, 199,421 and a correct one with it off. Percent saved per
request is the wrong metric; tokens per completed task is the right one.
Compression is disabled.

**Benchmarks did not predict which model works here.** Four models, one issue,
identical harness: all four correct, but `gpt-oss:20b` finished in 1m09s against
`muse-glimmer`'s 4m58s, using a third of the completion tokens — despite
muse-glimmer being newer, Apache 2.0, and carrying a far better published
SWE-Bench score. Single-shot benchmark ability and long multi-turn tool-loop
efficiency are not the same measurement.

**Context capacity is an attention-architecture property.** Measured KV cost per
token: `qwen3:14b` 166 KB, `qwen3-coder:30b` 57 KB, `gpt-oss:20b` ~2 KB,
`muse-glimmer` ~0. The two newest models hold their full 131,072 window fully
resident on a 24 GiB card; the coder model manages about 48K. Model choice buys
far more context here than KV quantisation would.

**An idle container was eating the context budget.** `qwen3-coder:30b` at 32K was
spilling 1.40 GB to the CPU because a dormant speaker-inference service held
2.87 GB of VRAM at 0% utilisation. Putting it behind the Sablier gateway already
running on that box freed it: 48K context now fits fully on the GPU, up from a
32K window that did not. Check `size_vram` against `size` in ollama's `/api/ps`
after any change; it reports nothing when it offloads.

**Context is the binding constraint, and it is set by VRAM.** `qwen3-coder:30b`
fills 20.7 GiB of the 4090's 24 GiB at a 32,768-token window. That window cannot
be raised without pushing the KV cache into system RAM. Ollama truncates silently
when a request exceeds it, which presents as an agent losing track rather than as
an error. Condensation must be tuned to trigger on tokens, not event counts.

**Local concurrency is a fiction.** One GPU serves one 30B model; ollama
serialises the rest. Twenty local agents is twenty agents queueing. Fleets backed
by an API have no such ceiling, which is the real argument for pointing them at
the work that matters and leaving the local model the rest.

**The local model does real work when the plumbing is right.** Five Gitea issues
across two repositories, worked unattended, each producing a correct pull request
with the tests the issue asked for.

**A weak model should not be allowed to write memory.** Given a step to record
what it learned, the first agent to try it wrote pytest's output as if it were
the test command — while the correct command was already in the store and had
been read that same run. Wrong memory is worse than none: it is a plausible
instruction every later run reads first. Agents read memory; humans write it.

## Layers, and where each stands

**Agent runtime — OpenCode and Claude Code.** Running. Local and codex workers
run OpenCode; claude workers run the Claude Code CLI headless, because the Claude
subscription serves only Claude Code. Subscription logins are held by a
credential broker, never by workers. OpenHands Agent Canvas, with its native
agent and ACP backends, was retired on 2026-10-04.

**Context management — Headroom.** Running as a proxy, compression off pending an
A/B of its lossless modes. Local-tier traffic goes through it; the subscription
usage the scanner gates on now comes from the broker instead.

**Semantic retrieval — Serena.** Registered as an MCP server on devhost but not
yet exercised by the fleet. The pairing worth testing is retrieve-less plus
compress-better; so far only the second half has been measured, and it lost.

**Documentation retrieval — Context7.** Assessed and deferred. It is a hosted
service — self-hosting exists only on the Enterprise tier — the free tier allows
1,000 API calls a month, and it spends context rather than saving it. See
[docs/context7.md](docs/context7.md).

**Persistent task state — Beads.** Installed on devhost and verified. Its atomic
claim is the primitive the fleet's claim protocol had to work around: two actors
racing one issue, and the second is refused by name. `bd ready` also understands
blocked work, which the scanner does not. Not yet wired into the fleet, because
that forces a decision about whether Gitea or Beads is the source of truth. See
[docs/beads.md](docs/beads.md).

**Methodology — Superpowers.** Installed as a plugin on devhost, alongside the
skills and configuration copied from the workstation.

**Verification.** Tests run inside the agent's workspace, and a pull request is
the gate. Nothing merges automatically. Worth remembering that a green suite
proved little in the failed runs — one agent skipped every test the issue
required and still passed, because it had written none.

## What this is missing

- **Model routing.** Deliberately out of scope for now. There is a real version
  of the idea — a failed local attempt escalating to a stronger model — and the
  fleet already has the raw material for it, since a run that ends in
  `agent-stuck` is exactly an escalation signal.
- **A knowledge base.** Architecture notes, known pitfalls, previous failed
  attempts. Beads' memory is the closest candidate.
- **Observability beyond token counts.** Headroom logs tokens and latency per
  request. Issue outcomes, human corrections and retries are not tracked
  anywhere, which is what would let this be tuned empirically instead of by feel.

## Next experiment worth running

Give the fleet a real backlog on a real repository and measure: issues completed
without intervention, tokens per completed issue, test pass rate, and incorrect
changes that reached a pull request. Then change exactly one layer — Serena on,
or Context7 on, or a stronger backend — and measure again.

The infrastructure to do that is now in place. The measurements are not.
