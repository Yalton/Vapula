# Maintenance upkeep: keep enrolled repositories working, not just patched

Status: design, approved for planning once the owner signs off. Extends
`2026-10-14-repository-maintenance-design.md` (the "maintenance spec"); where
the two disagree, this document wins.

## Why

The Watchtower pilot (vap-8j8z) showed that security maintenance alone does not
make a fork safe to deploy. After two weeks of patches the fork scanned clean,
yet it would most likely fail on start against devhost's Docker Engine 29.9.1:
Watchtower defaults to Docker API 1.25 (`internal/flags/flags.go:20`) and
Docker 29 accepts 1.40 at minimum. Nothing in the system could notice that,
because nothing looks at what the program runs against, and nothing ever runs
the program.

The owner wants enrolled repositories kept working with no human watching:
abandoned upstream forks they deploy, and their own open-source repositories
that other people run on machines the owner does not control. Maintenance means
every kind of upkeep work that is not fixing a user-reported bug or adding a
feature. If a CVE is filed, it gets fixed. If something the repository depends
on retires the version in use, or a routine update of the host system would
break the program, the repository gets updated.

Success: an enrolled repository stays deployable on a current, updated system
without the owner tracking its dependencies, and the owner hears about a
problem as an issue with a fix attached, not from a broken deployment.

## Goals

1. Security advisories keep working as today (maintenance spec), across
   languages.
2. Detect and fix dependencies whose version in use has reached end of
   support, including dependencies that were silently abandoned.
3. Detect and fix breakage caused by the host environment the program runs on
   (container engine, language runtime and toolchain, base images, OS and
   system packages, engines such as Godot), before users hit it.
4. Prove fixes by running the program, not only by compiling and unit testing
   it.
5. Language-neutral core with per-language adapters. First release: Go (exists)
   and Python. JavaScript/TypeScript, C#, and Rust follow as separate work, each
   its own adapter.

## Non-goals

- Fixing user-reported bugs or adding features.
- Releasing, publishing images, deploying, or replacing a running instance
  (unchanged from the maintenance spec).
- Rewriting an abandoned library's functionality inside the repository.

## Anti-goals (a failure even if it technically works)

- **Churn.** Updating a dependency only because a newer version exists. Every
  change must trace to one of the triggers below.
- **Pre-releases.** Moving to a nightly, beta, release candidate, or any
  version its publisher does not mark stable.
- **Dependency growth.** Adding a dependency the product does not build or run,
  as fixes #26 and #34 did in the pilot (test-only imports of grpc and
  klauspost/compress). Rule (our call): a fix may add a new **direct**
  dependency only when it replaces one the owner chose to swap (see abandoned
  dependencies). New **transitive** dependencies that come with a moved version
  are allowed. A dependency used only by tests the fix itself added is never
  allowed.
- **Silent big decisions.** Swapping, forking, or removing a dependency without
  the owner choosing.

## The update rule (owner's decision)

A change is allowed only for one of these triggers:

1. **Security advisory** that affects the repository. Fixed even if the
   version in use is still supported. Unchanged from the maintenance spec.
2. **End of support** of the version in use: its publisher declares it
   deprecated, end-of-life, retracted or yanked, or no longer maintained. Move
   to the **oldest stable version that is still supported**, not the newest.
   Example: using kiloton 2.5; 2.6 ships while 2.5 is supported, so nothing
   happens. 2.5 is retired, so move to 2.6, even if 2.7 is out; a 2.7 beta is
   never a target.
3. **Host breakage**: it can reasonably be inferred that updating the host
   system to current stable versions would break the program. Upgrade the
   repository so it works on the newest stable host versions. The Docker API
   1.25 default is the reference case.
4. **Abandonment** counts as end of support, inferred instead of announced
   (see below), but is handled as an owner decision.

**What "still supported" means (our call).** When the publisher has release
lines with published support (Go, Python, Node.js, Docker Engine), a version is
supported while its line is. Otherwise a version is supported unless it is
itself retracted, yanked or deprecated; the target is then the oldest later
stable version that is not, within the same major version when one exists. A
new major version (including a Go `/vN` module path) is allowed only when no
supported version remains in the current major. When the whole project is
retired rather than one version (Go module-level `Deprecated`, PyPI "Inactive"),
there is no supported version to move to: that is handled exactly like an
abandoned dependency, as an owner decision.

Nothing else triggers a change. This replaces the current monthly upkeep
behaviour ("choose one outdated component and update it",
`fleet/maintenance.py` `upkeep_issue`), which must be removed.

**Tradeoffs are allowed.** If staying current on a supported host means
dropping very old setups (for example Docker Engines past end of life), the
worker makes that call and explains it in the pull request. The supported range
is defined below; dropping something outside it needs no owner decision.

## Abandoned dependencies (owner's decision)

A dependency is **abandoned** when its source repository is archived, or it has
had no release and no commits for 18 months (the 18 months is our call; make it
a setting). Unanswered issues and pull requests on it strengthen the case but
are not required.

Abandonment never triggers an automatic change. The system files an
**owner-decision issue** and waits. The issue recommends one of three options,
in this order of preference, and gives the cost of each:

1. **Swap** to a maintained fork of the same library, or an equivalent library.
   Cost: size of the code change, health of the replacement.
2. **Fork and maintain**: create the fork under the owner's account, enroll it
   in this same maintenance, point the repository at it. Cost: a new repository
   the owner owns, plus its own dependencies to maintain.
3. **Remove the feature** the library provides. Cost: what users lose
   (options, behaviour, documented features). Treated as the heaviest option.

The issue must include a judgement of how integral the feature is: how many
files and options use the library, whether the repository's documentation
presents the feature as core, and how likely users depend on it. Rewriting the
library inside the repository is never an option.

When the owner answers (the mechanism is left to the builder; a reply comment or
a label naming the option are both acceptable), a worker carries it out through
the normal flow. For the pilot, the owner has already said they would fork
`containrrr/shoutrrr` for Watchtower; that fork is done through this flow once
it exists, not as separate work.

**Creating forks (owner's decision: the system does it).** Forks are created on
Forgejo (gitea.example) under the owner's account. Forgejo does not let one
user create repositories in another user's namespace, so this needs an owner
token with repository-write scope, kept by Vapula next to its other tokens and
used only to create forks. The owner choosing "fork" on the issue authorises
creating the fork; enrolling the new fork in maintenance is still an owner-
reviewed enrollment pull request, as for any repository.

## Authority (owner's decision)

| Situation | Who decides |
|---|---|
| Security advisory fix | Automatic |
| End-of-support move to the oldest supported stable version | Automatic |
| Host-breakage fix, including dropping setups outside the supported range | Automatic, explained in the PR |
| Abandoned dependency: swap, fork, or remove | Owner chooses from an issue |
| Promotion from `integration` to the default branch | Owner (unchanged) |

## Noticing problems

A scheduled **upkeep check** runs per enrolled repository, alongside the
existing security scan. The schedule setting `upkeep_scan` keeps its meaning
(weekly or monthly). It produces issues of these kinds, each deduplicated the
way advisory issues are today (stable identity marker, new issue only when the
context changes):

- **End-of-support issue** for a dependency or host component whose version in
  use is retired.
- **Host-breakage issue** when the live check fails against the newest stable
  version of a host component.
- **Abandoned-dependency issue** (owner decision, above).

Sources, all machine-readable; an LLM never decides whether to open an issue
(maintenance spec rule, kept):

- **Package registries' own signals.** Go: `go list -m -u -json` `Deprecated`
  and `Retracted` fields. Python: PyPI yanked releases and the project's
  "Development Status :: 7 - Inactive" classifier. Later adapters: npm
  `deprecated`, crates.io yanked, NuGet deprecation metadata.
- **Published end-of-life dates** for host components and runtimes. The
  endoflife.date API is the default source; it covers Go, Python, Node.js,
  .NET, Docker Engine, Alpine, Debian, Ubuntu and Godot among others.
- **Abandonment signals** from the dependency's source host (archived flag,
  last release, last commit).
- **The live check** (below), run against the newest stable host versions.
- **Leads, not proof:** the repository's upstream issue tracker and its most
  active forks. A matching report (for example "client version 1.25 is too
  old") raises the priority of a live check; it never opens an issue by itself.

A feed that fails to answer is recorded as a gap and surfaced, never treated as
"nothing found" (maintenance spec rule, kept).

## The supported range

Each enrolled repository has a **host manifest**: the outside things it runs
against and the range it supports. Example for Watchtower:

```json
{
  "host": [
    {"component": "docker-engine", "range": "supported"}
  ]
}
```

`"supported"` means every version its publisher still supports, per the
end-of-life source, from the oldest supported to the newest stable. A
repository may narrow the range with explicit bounds when its documentation
says so.

The manifest is written by the system when the repository is enrolled,
**derived from the repository's own documentation** (README, docs, install and
usage instructions), and reaches the owner as a pull request for review, the
same way enrollment pull requests do today. It lives in `.fleet.json` as
`maintenance.host` (see "Scenario format" below).

## The live check

The live check runs the program and checks that it does what its
documentation says. It is how host breakage is noticed and how fixes are
proven.

- **Scenario.** A short, per-repository script of what "working" means, written
  by the system at enrollment **from the repository's own documentation**, with
  each step citing the documentation it comes from, and reviewed by the owner as
  a pull request together with the host manifest. Watchtower's: start a
  labelled test container from a local registry image, publish a newer image
  tag, run Watchtower once, confirm the container was replaced with the new
  image and kept its configuration.
- **Isolation (owner's decision: Sysbox).** Runs in a throwaway sandbox with
  its own engine, never the host's real Docker socket (maintenance spec rule,
  kept). For Docker hosts the sandbox is a Docker-in-Docker container run under
  the Sysbox runtime, installed on devhost once, so the inner engine works
  without `--privileged`. Privileged containers and per-check VMs were
  rejected. The sandbox has a setup phase that may use the network to build
  the program and pull the pinned engine images (the same pattern as today's
  networked `go mod vendor` step before the networkless test run), then runs
  the scenario with no outside network: images and registries the scenario uses
  are local to the sandbox.
- **Matrix.** For noticing: the newest stable version of each host component.
  For proving a fix: both the oldest supported and the newest stable version.
  A fix passes only if the scenario passes at both ends.
- **Where it runs.** devhost (which has Docker and the worker image), not
  ci-box.

## Scenario format

The host manifest and the scenario are two optional fields of the `maintenance`
section of `.fleet.json`. A repository with neither gets no live check. A
`host` without a `scenario` is valid and is used only for end-of-support
checks. A `scenario` without a `host` is rejected, since there is nothing to
vary. The controller checks only the shape (`controller/fleet/project.py`);
whether the script exists and runs is the live-check runner's concern.

- **`host`**: a non-empty list of `{"component", "range"}`, each component at
  most once. `component` is an endoflife.date product the controller knows
  (`HOST_PRODUCTS` in `controller/fleet/maintenance_host.py`: `alpine-linux`,
  `debian`, `docker-engine`, `go`, `nodejs`, `python`, `ubuntu`). `range` is
  `"supported"` or `{"min": "<cycle>", "max": "<cycle>"}`. Either bound may be
  left out, and a missing bound means the edge of the supported range. Cycles
  are strings, written the way endoflife.date names them (`"1.22"`, `"24.04"`).
- **`scenario`**: `{"path", "steps"}`, optionally with `"images"` and `"dockerfile"`. `path` is
  the repository-relative path of a shell script. `steps` is a non-empty list
  of `{"name", "source"}`. Every step must cite the documentation it comes
  from: a repository-relative document or an `http(s)` URL, optionally ending
  in `#anchor`. A scenario a worker generates must cite documents in the
  repository; URL citations are left to the owner. `images` lists at most 4 pinned image references (for example
  `"alpine:3.20"`) that the sandbox's engine pulls during the setup phase, so
  the script can use them with no network. Each is at most 255 characters,
  starts with a letter or digit, and contains no spaces. The cap keeps the
  live check's worst-case time below the limit after which a leftover sandbox
  is removed. `dockerfile` is a repository-relative recipe for building the
  checked-out program before the network cut. Without it, the runner uses a
  root `Dockerfile` when present. The recipe must build this checkout, not
  clone an upstream repository.

The script runs inside the sandbox after the setup phase, with no outside
network, and receives:

- `ENGINE_VERSION`: the host version under test, for example `27.3`.
- `REGISTRY`: the address of a registry local to the sandbox.
- `/work`: the built program, as the repository's files and (when it has a
  Dockerfile) as the image `PROGRAM_IMAGE` in that registry.

Exit status 0 is a pass and anything else is a failure. A failure counts only
when the script really ran and the sandbox survived it. Docker's own exit 125,
a script that never started, or a sandbox that stopped or ran out of memory is
an infrastructure failure, never host breakage. The steps in
`.fleet.json` list the script's checks in order, so the owner can review each
against its source. The runner does not enforce that pairing.

Example, for Watchtower:

```json
{
  "maintenance": {
    "enabled": true,
    "ecosystems": ["go"],
    "host": [
      {"component": "docker-engine", "range": "supported"}
    ],
    "scenario": {
      "path": "scripts/live-check.sh",
      "steps": [
        {"name": "Start a labelled container from an image in $REGISTRY",
         "source": "README.md#quick-start"},
        {"name": "Push a newer tag and run Watchtower once with --run-once",
         "source": "docs/arguments.md#run-once"},
        {"name": "Confirm the container runs the new image with its old configuration",
         "source": "README.md#how-it-works"}
      ]
    }
  }
}
```

## Proving fixes

Every maintenance pull request, of any trigger, must pass:

1. The existing checks: the repository's `verify_command` in the isolated
   verifier, the tamper check, and re-verification of refreshed heads before
   merge (maintenance spec, kept).
2. For security and end-of-support fixes: the advisory or retirement no longer
   matches the candidate's resolved dependencies (as `verify_dependency_candidate`
   does today for Go).
3. The live check at both ends of the supported range, when the repository has
   a scenario. Host-breakage fixes require one.
4. The dependency-growth rule above.

**What a fix may change (our call).** Security and end-of-support fixes may
change only dependency manifests, lockfiles and tests, as today. Host-breakage
fixes may also change program source, build files (Dockerfiles, toolchain
directives) and CI configuration, because the reference case (Watchtower's API
default) lives in source. To balance that, a host-breakage fix must pass the
live check at both ends of the range, and its pull request must name the host
change it answers and list every behaviour change, including any dropped
setups. One end-of-support case reaches past the dependency files: when the
retired component is a host component declared in a Dockerfile, such as a
`python:3.9-slim` base image, the fix may also change the base image in the
Dockerfile's FROM lines. It may change only the tag or digest of an image
that is the retired component, and the new reference must still carry a tag,
since a digest alone does not say which version it is. The image name, any
`--platform` flag and the stage name stay, the rest of the Dockerfile stays
byte for byte, and no Dockerfile may be added, deleted or renamed. Only
Dockerfiles where the host components are read (the repository root,
`docker/` and `dockerfiles/`) may change. The retired cycle must be gone from
the host components, every FROM line that could name the component must be
readable, and the new cycle must be a released cycle that is still supported.
When the repository has a scenario, such a fix must pass the live check at
both ends of the range, as a host-breakage fix does. Without one it publishes
on that proof and the usual verify, and its pull request says that no live
check ran. Its pull request names each image that moved and the tags it moved
between.

## Per-language adapters

The core (scheduling, issues, deduplication, end-of-life and abandonment
checks, live check, owner decisions, promotion) is language-neutral. Each
language supplies an adapter with:

- **Inventory:** read the dependency manifest and lockfile into a resolved list
  of components and versions.
- **Advisories:** the OSV ecosystem name (OSV covers PyPI, npm, NuGet,
  crates.io; today's OSV query is reused).
- **Retirement signals:** the registry-specific deprecated, yanked or retracted
  data.
- **Reachability, when available:** Go has govulncheck (symbol level). Other
  languages have no equivalent; their workers argue applicability by hand and
  the controller records the finding level as unknown.
- **Verification sandbox:** a toolchain image, and a way to fetch dependencies
  before the networkless test run (Go: `go mod vendor`, as today).
- **Allowed changes:** which files a dependency fix may touch (Go today:
  `go.mod`, `go.sum`, tests).

The enrollment setting `ecosystems` (today it must be exactly `["go"]`)
accepts any language that has an adapter.

## Rollout (our call)

Already-enrolled repositories (Watchtower) get a host manifest and scenario
through a new owner-reviewed pull request. Until it merges they get the new
end-of-support and abandonment checks but no host-breakage detection. Existing
open monthly-upkeep issues are left alone; no new "outdated component" upkeep
issues are created once this ships.

The Python pilot is `yalt/MassTranscribeGradio` (our pick; the owner can
change it). It exercises every trigger: its Dockerfile uses `python:3.9-slim`
(Python 3.9 reached end of life in October 2025), it pins `gradio==3.50.0`
from the 3.x line, it leaves `requests` and `configparser` unpinned (an
inventory gap), and its README describes a web app concrete enough to write a
live-check scenario from.

For Python, the version in use comes from a lockfile (`uv.lock`,
`poetry.lock`, `Pipfile.lock`) or a fully pinned `requirements*.txt`. A Python
repository without resolved versions is recorded as an inventory gap and its
first upkeep issue proposes adding a lockfile.

## Constraints

- Everything in the maintenance spec not changed here stays: opt-in enrollment
  on the protected default branch, issues as `agent` work, one maintenance
  worker per repository at a time, results land on `integration`, the owner
  promotes, issues close on promotion.
- Enrolling or changing the host manifest or scenario is always an owner-
  reviewed pull request; an agent's change to `integration` cannot enable or
  widen maintenance.
- The current Watchtower findings and integration branch stay as they are;
  this work changes what the next scans do.

## Left to the builder

- Module layout for the core and adapters, and how today's Go-specific code in
  `fleet/maintenance.py` is split.
- The format of the scenario (shell script, Python, or a small declarative
  file) and of the host manifest, and where each lives.
- How the owner answers an owner-decision issue.
- How end-of-life data maps host components in the manifest to
  endoflife.date product names, and how the oldest supported version is chosen
  when a publisher supports several lines.
- Cache and rate-limit handling for registries and endoflife.date.
- How much of the 2026-10-17 follow-ups vap-qwm9 (dependency growth),
  vap-vpbh (govulncheck finding levels in issues) and vap-9hqo (toolchain and
  base image) are absorbed; this design covers all three.
- Splitting the work into beads that each fit one session.
