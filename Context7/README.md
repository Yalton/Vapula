# Context7

Documentation retrieval for coding agents. **Tabled on 2026-09-10** — assessed
and deliberately not deployed. This file records why, so the decision can be
revisited rather than rediscovered.

## What it is

Context7 injects current, version-specific library documentation into an agent's
prompt, so the agent works from the library as it is now rather than as it was in
training data. It runs either as an MCP server or as a CLI plus a skill that
teaches the agent to call `ctx7`.

Verified against the GitHub API on 2026-09-10:

| | |
|---|---|
| Repo | <https://github.com/upstash/context7> |
| License | MIT |
| Stars / forks | 61,843 / 2,978 |
| Language | TypeScript |
| Created | 2025-03-26 |
| Activity | pushed the same day it was reviewed |
| Site | <https://context7.com> |

## Cost and limits

From <https://context7.com/plans>, read 2026-09-10:

| | Free | Pro | Enterprise |
|---|---|---|---|
| Price | $0 | $10 per seat / month | custom |
| API calls | 1,000 / month | 5,000 / seat, then $10 per 1,000 | custom |
| Private repositories | no | yes, $5 per 1M tokens parsed | yes |
| **Self-hosted (on-premise)** | no | no | **yes, only here** |

Exhausting the free allowance **blocks** further calls, with 20 bonus calls a day
until the month resets. Pro never blocks; it bills the overage. Allowances are per
seat and do not pool across a team.

Without an API key at all, the docs say only "low rate limits", unquantified.
Rate-limited responses return 429 with `Retry-After` and `RateLimit-*` headers.

## The thing to understand before deploying it

**Context7 is a hosted service with open-source clients.** The repository holds
`packages/{cli,mcp,sdk,opencode,pi,tools-ai-sdk}` — all clients. `.env.example`
points at `CONTEXT7_API_URL=https://context7.com/api`, and there is no server
package that builds the documentation index. Nothing in the README describes
self-hosting, Docker, or an on-premise deployment.

So adding it means:

- An Upstash account and API key (free tier exists; the key raises rate limits).
- Every documentation query — library names, and the surrounding prompt text the
  agent chooses to send — leaves the network.

That is a real departure from the rest of this stack, which runs entirely on
devhost and mlbox. It is not a reason to reject it, but it is a reason to decide
deliberately rather than by momentum.

## What deploying it would give us

The failure it fixes is specific and real for us. `qwen3-coder:30b` is a 30B
model quantised to Q4 with a training cutoff; it is exactly the kind of model
that confidently writes an API that no longer exists. The autonomous fleet makes
that worse, because nobody is watching when it happens — a plausible-looking
wrong call gets committed to a branch and opened as a pull request.

Concretely it would help most with fast-moving APIs: Godot, JavaScript
frameworks, cloud SDKs, and infrastructure tooling.

## Why this is deferred

Four limitations, in the order they matter here.

**Self-hosting is Enterprise-only.** At any tier one would actually buy, this is
SaaS. Every other component of this stack runs on devhost and mlbox with no
external dependency, and adding this one changes that property.

**1,000 calls a month is roughly 33 a day, against an autonomous fleet.** Scans
do not call it, but each issue an agent works may make several lookups, and a
confused agent retries. A backlog run could consume a month's allowance in an
afternoon.

**The failure mode is silent, and this stack has been bitten by that shape
before.** Quota exhaustion returns 429 mid-run to an agent nobody is watching.
That is the same class of problem as ollama truncating silently at 32K: the agent
does not fail, it just gets worse, and the evidence arrives as a bad pull request.
Any deployment wants a gate like the subscription one the fleet scanner already
has.

**Queries leave the network** — library identifiers, plus whatever surrounding
prompt text the agent chooses to send.

Private repositories are mostly a red herring: Context7 indexes library
documentation, so the Gitea repositories being private only matters if we wanted
our own code indexed, which needs Pro plus parsing charges.

## The interaction that needs thinking about

Context7 **adds** tokens to the context. This stack's binding constraint is that
ollama serves `qwen3-coder:30b` in a 32,768-token window on a 24 GiB card, and
that window is already the reason condensation had to be tuned. Injecting
documentation competes for the same space, and ollama truncates silently when it
runs out.

So Context7 and Headroom pull in opposite directions on the local fleet, and the
local fleet is the one that can least afford it. It is a better fit for the
Claude and Codex fleets, which have far larger windows and current model
knowledge to begin with — though those are also the models least likely to need
it.

Worth measuring rather than assuming: whether documentation injection improves
issue outcomes enough on the local fleet to pay for the context it consumes.

## If we deploy it

```sh
npx ctx7 setup --claude     # OAuth, generates an API key, installs the skill
```

MCP mode registers `https://mcp.context7.com/mcp` with an
`Authorization: Bearer <key>` header. Either mode is per-agent configuration, so
it can be enabled for one fleet and not another — which is how the comparison
above should be run.

## Links

- Repo: <https://github.com/upstash/context7>
- Clients: <https://context7.com/docs/resources/all-clients>
