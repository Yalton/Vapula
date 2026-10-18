# Opt-in repository maintenance

Date: 2026-10-14
Status: implemented (commits 03fc865, 51e01ce, 6b8e95e, 51b2cc5, 22ef404). Extended by
[2026-10-17-maintenance-upkeep-design.md](2026-10-17-maintenance-upkeep-design.md).
Pilot example: [containrrr/watchtower](https://github.com/containrrr/watchtower)

## Purpose and boundary

Keep the **source code of explicitly enrolled repositories** maintainable and
responsive to known security findings. The system discovers potential work,
records it, lets the fleet investigate and patch it, and preserves evidence for
human review. It may build candidates for verification, but does not publish
artifacts, release, deploy, or replace a user's running binary or image. A
merged source patch makes no claim about a running instance.

The first useful result is one opted-in fork receiving a deduplicated maintenance
issue from a known advisory, followed by an agent PR that explains applicability
and passes the project's independent verifier. A second result is a scheduled,
bounded upkeep PR even when there is no new advisory. Neither result requires a
live vulnerability to appear during testing.

## Existing interfaces to reuse

- Gitea issues labelled `agent` are the human-facing work intake. The scanner
  projects them into Beads, which owns claims and runtime state. Maintenance
  discovery creates Gitea issues; it does not create a second worker queue.
- `.fleet.json` supplies project settings. The controller prepares isolated
  workers, independently runs `verify_command`, opens PRs into `integration`,
  and may merge green PRs there. The integration-to-default PR remains for human
  review. Security work uses this path rather than a privileged patching agent.
- Upstream GitHub repositories are read-only evidence sources. The maintained
  fork must be an explicitly enrolled repository the fleet may write to. This
  design does not require a GitHub worker or merge adapter.

## Enrollment and authority

Maintenance is off by default, including for repositories already in the fleet.
An operator enrolls a maintained fork explicitly and commits a maintenance
section to its protected default branch's `.fleet.json`, for example:

```json
{
  "verify_command": "go test ./...",
  "maintenance": {
    "enabled": true,
    "upstream": "https://github.com/containrrr/watchtower",
    "ecosystems": ["go"],
    "security_scan": "daily",
    "upkeep_scan": "monthly"
  }
}
```

This schema is implemented and supported. The scanner must
read this opt-in from the protected default branch, validate the URL and
supported ecosystem, and reject malformed policy before discovery or dispatch.
An agent's unreviewed change to `integration` must not enable maintenance, add
an upstream, or widen scanner access. Removing the opt-in stops new discovery;
existing findings remain visible for a human to settle. Enrollment does not
enroll the fork in the shared Beads server automatically.

## Discovery and inventory

On enrollment, record the exact default-branch commit and an inventory of
manifest and lockfile dependencies, the Go toolchain requirement, build inputs,
and available verification commands. Refresh the inventory when the reviewed
branch changes. For Go, resolved module versions matter more than a declared
range; toolchain and standard-library findings need the actual build toolchain
as evidence. An unknown version is an assessment gap, never a clean bill of
health.

Run security discovery daily and upkeep discovery monthly by default, with
per-repository overrides. Security inputs for the first slice are package
advisories keyed to ecosystem, module and version (for example OSV), the
project's published upstream advisories, and advisory aliases such as CVE and
GHSA IDs. An application-focused scan also checks upstream's security notices
and new, source-backed reports about the project. A free-text product-name hit
is a lead for research, not proof of applicability. Feed failures and stale
inventories are recorded as scan failures; they cannot become “no findings.”

The deterministic scanner performs version matching, pagination, source-link
capture, and deduplication. An agent investigates reachability, configuration,
affected code paths, and fixes when those require code judgment. The scanner
never asks an LLM to decide whether to open an issue from a matched advisory.
Each candidate carries its provenance and the uncertainty that remains.

## Finding record and lifecycle

Create one Gitea issue labelled `agent` for each actionable candidate. Include
the source URL and advisory ID, affected module or application area, observed
version and commit, affected and fixed ranges when known, why it matched, and
the requested applicability check. A stable hidden marker based on repository,
source ID, component and manifest path prevents duplicate issues across scans
and retries. Search all pages of open **and closed** findings before creation.
If an advisory changes or the fork's dependency/version changes, update and
reassess its record; do not silently suppress it because an old issue closed.

The finding has these evidence states, recorded in the Gitea issue and mirrored
into Beads only for runtime scheduling:

| State | Meaning | Exit evidence |
| --- | --- | --- |
| Candidate | Version or project identity matches a credible source | Agent assesses actual fork and usage |
| Confirmed affected | Affected code or dependency is present and relevant | Verified patch or explicit unresolved result |
| Not applicable proposed | Agent found contrary evidence | Human accepts rationale; recheck if source or fork changes |
| Patch proposed | PR contains a proposed remedy | Independent checks, then existing review path |
| Resolved | Reviewed fork contains the remedy | Link to merged default-branch commit and check result |
| Unresolved | No adequate fix or verification exists | Remains visible; revisit on new evidence |

The current fleet assumes a worker produces a changed candidate. Add a narrow
maintenance outcome contract so `not applicable` and `unresolved` can return
evidence without a fake patch. The controller posts that evidence to the issue.
It must not auto-close either outcome on an agent's assertion alone. Existing
retry and `agent-stuck` behavior still bounds failed attempts. A finding is not
resolved merely because its PR reached `integration`; the default-branch review
is the source maintenance acceptance point.

## Agent work and verification

For a dependency finding, the agent identifies the dependency path, selects a
non-vulnerable compatible version, updates manifests and lockfiles, and verifies
the resolved graph. If no compatible fixed version exists, it investigates a
parent upgrade, a narrow code change, or records the obstacle. For an
application finding, it adds a focused regression check that fails on the old
behavior and passes with the fix. The PR body links the finding and lists the
affected conditions, exact verification commands and results, remaining risk,
and any assumptions. It must distinguish “package reported vulnerable” from
“this fork was confirmed affected.”

The controller's existing independent verifier and CI gate remain mandatory.
Maintenance-specific checks supplement them: re-evaluate the original advisory
against the resulting dependency graph, or run the application regression check
against the candidate. A passing general test suite by itself is insufficient
to claim a security finding fixed. Changes to privileged interfaces require
focused integration checks in an isolated test environment; tests must not
mount or manipulate the host's production Docker socket.

Scheduled upkeep creates small, bounded tasks for toolchain, dependency, and
compatibility updates even with no advisory. Avoid a single PR that upgrades an
entire neglected stack at once. Upkeep tasks use the same verifier and review
path, and report whether behavior was actually exercised or only compiled.
Discovery should cap new tasks per scan and defer excess work visibly so one
archived repository cannot monopolize the fleet.

## Watchtower pilot

Upstream [announced retirement](https://github.com/containrrr/watchtower/discussions/2135)
and archived the repository in December 2025. As checked on 2026-10-14, its
[advisory page](https://github.com/containrrr/watchtower/security/advisories)
has no published project advisories. Its checked-in
[`go.mod`](https://github.com/containrrr/watchtower/blob/main/go.mod)
declares Go 1.20 and Docker CLI/engine modules at 24.0.7. These are inventory
facts and candidates for compatibility assessment, not claims that those exact
versions have a particular vulnerability. Watchtower's documented quick start
mounts the Docker socket, which makes Docker API behavior a high-consequence
verification area.

Pilot proof, after an operator explicitly provides an owned fork and enrolls it:

1. Baseline that fork at a pinned commit. Show its resolved modules, toolchain,
   verification status, and any gaps. Do not alter upstream or running services.
2. In an isolated pilot, feed a controlled advisory fixture for an affected
   module/version. One scan creates exactly one candidate issue; replay and
   restart create no duplicate. A changed advisory or resolved version triggers
   reassessment. Fixture data must never enter the production advisory feed.
3. Run the fleet from issue intake through agent investigation, independent
   verification, CI and a PR. Demonstrate both a confirmed fix and a separate
   not-applicable or unresolved finding without falsely marking either patched.
4. Schedule one bounded Go/toolchain or Docker-library upkeep task. Verify the
   normal build/tests plus core Docker inspection/update behavior against an
   isolated Docker fixture, then report the result in a reviewable PR.
5. Confirm that only a human can accept the integration-to-default PR and that
   source findings resolve only against the accepted default-branch commit.

The controlled advisory proves the workflow without waiting for a new CVE. A
real advisory, if present at pilot time, still requires its own applicability
assessment. Watchtower remains an example until the owner authorizes and
identifies the fork; this spec does not enroll it.

## Failure and scope limits

- No source or feed response means “scan incomplete,” with a visible error and
  retry. No agent starts from fabricated advisory facts.
- Advisory text and upstream repository content are untrusted input to the
  worker. They cannot change the controller's policy, credentials or merge gate.
- If the current tests cannot exercise a relevant security or Docker behavior,
  leave that gap explicit and keep the finding unresolved or the PR unaccepted.
- V1 supports a Go fork on Gitea with read-only GitHub upstream evidence. More
  ecosystems, generic CVE product matching, GitHub-hosted writable forks,
  releases, image publication, deployment and automatic default-branch merge
  require separate work.

## Implementation slices

1. Add protected opt-in policy validation and a read-only inventory/scan report
   for one Go repository. Prove that unenrolled repositories are untouched and
   failed feeds are visible.
2. Add deterministic advisory matching, durable issue deduplication and the
   maintenance outcome contract. Prove replay, stale-record and no-fix paths.
3. Add maintenance-specific verification and bounded upkeep creation, then run
   the Watchtower fork pilot through the existing fleet and review gate.

Each slice is useful on its own; completing this design does not authorize
forking, enrolling, or implementing a slice.
