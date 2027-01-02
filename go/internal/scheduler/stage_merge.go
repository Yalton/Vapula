package scheduler

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/store"
)

// canAutoMerge reports whether .fleet.json explicitly authorizes Vapula to
// auto-merge green PRs (merge: "agent" or "auto"). Repos with merge: "pr" or
// "owner" stop at pr_opened for human review.
func canAutoMerge(auth adapters.GitAuthority) bool {
	mode := strings.ToLower(strings.TrimSpace(auth.Merge))
	return (mode == "agent" || mode == "auto") && auth.CanMergePR(auth.DefaultBranch, true)
}

// repairAuthority decides alone about a watcher's repair: merge into a listed
// default branch unless the .fleet.json there says "owner"; else owner merges.
func (g GitPipelineExecutor) repairAuthority(item *store.WorkItem, vs *verifySession, baseBranch string) (adapters.GitAuthority, bool) {
	var job map[string]any
	_ = json.Unmarshal([]byte(item.PayloadJSON), &job)
	fleet := baseBranchFleetJSON(vs.repoDir, baseBranch)
	there, err := runGit(context.Background(), vs.repoDir, "", "ls-tree", "--name-only", "refs/remotes/origin/"+baseBranch, "--", ".fleet.json")
	unread := err != nil || (there != "" && fleet == "") // only a missing file is no file
	policy := ReadRepoPolicy([]byte(fleet), func(string) bool { return false })
	listed := func() bool { return g.RepairListed != nil && g.RepairListed(item.Repo) }
	auth := adapters.GitAuthority{Merge: "agent", DefaultBranch: baseBranch, OnlyIf: listed}
	if vs.integrationBranch != "" || g.ReviewAgent == nil || g.Driver == nil || !listed() ||
		unread || (fleet != "" && policy.Invalid) || strings.EqualFold(strings.TrimSpace(policy.GitAuthority.Merge), "owner") {
		auth.Merge = "owner"
	}
	return auth, job["red_repair"] == true
}

func loadGitAuthority(repoDir string) adapters.GitAuthority {
	return readRepoPolicyFromDir(repoDir).GitAuthority
}

// errNotMergeable is the forge refusing a merge that a rebase may make possible.
var errNotMergeable = errors.New("the pull request conflicts with its base, or cannot merge as it is")

// publishAndMergePR waits for CI and merges only when auth, the base
// branch's git_authority read before the agent ran (verifySession.
// baseAuthority), allows it: the job's own .fleet.json cannot grant its PR
// auto-merge (vap-ygek.26). A PR no check ran on at all is never merged by
// Vapula whatever the authority says: it waits for the owner with why
// (CIT-762), as one whose base declares no verify_command does (vap-yk2y.4).
//
// It waits for CI and auto-merges the PR while the scheduler
// still holds resource_locks, preventing sibling beads from branching off an
// unmerged base and conflicting (vap-cwb8). On conflict, or when the branch
// is behind a fast-forward-only base (merge_style.go), it rebases onto the
// updated base, re-verifies, force-pushes, waits for CI and retries merge.
func (g GitPipelineExecutor) publishAndMergePR(
	ctx context.Context,
	item *store.WorkItem,
	repoDir, askpass, owner, repoName, branch, baseBranch string,
	auth adapters.GitAuthority,
	pr adapters.PullRequest,
	checks rebaseChecks,
	ciRepair func(context.Context, adapters.PullRequest, string) (ExecutionOutcome, bool),
	// review reviews the PR at a head commit once CI is green (stage_review.go)
	// and, when it returns true, has carried the job to its end; nil: none.
	review func(context.Context, string) (ExecutionOutcome, bool),
	// hold says why a PR git authority lets Vapula merge must still wait for
	// a review (local_hold.go); "" or nil: it may merge.
	hold func() string,
	// integrationBranch is the integration branch the job chose at its start,
	// from the default branch's .fleet.json; "" when it has none. It is not
	// read from the checkout, which the job's own commits may change.
	integrationBranch string,
) ExecutionOutcome {
	auth = resolveMergeAuth(auth, owner, integrationBranch, baseBranch)
	// A PR left for the owner to merge still waits for CI, and a red one gets
	// the same repair rounds, so the owner is handed a green PR or told why
	// it is not (vap-ygek.21).
	ownerMerges := !canAutoMerge(auth)
	handOver := ExecutionOutcome{
		FinalState: store.WorkStateDone,
		Phase:      store.PhasePROpened,
		PRNumber:   pr.Number,
		PRURL:      pr.URL,
	}

	headSHA := pr.HeadSHA

	maxRebases := g.MaxRebases
	if maxRebases <= 0 {
		maxRebases = config.DefaultLimits().MaxRebases
	}
	hasCI := g.hasCIWorkflows(ctx, owner, repoName, baseBranch)
	// Every PR is reviewed once its CI is green, whoever merges it
	// (vap-fx5p). A rebase onto the base after a merge conflict is not
	// reviewed again: it brings in only the base's commits, and at most a
	// commit in which arc regenerated its architecture blocks (vap-h959).
	reviewed := review == nil
	gate := func() (ExecutionOutcome, bool) {
		if reviewed {
			return ExecutionOutcome{}, false
		}
		out, stop := review(ctx, headSHA)
		reviewed = !stop
		return out, stop
	}
	for rebaseAttempt := 0; rebaseAttempt <= maxRebases; rebaseAttempt++ {
		ciState, ciErr := g.waitForCI(ctx, owner, repoName, headSHA, hasCI, auth.OnlyIf != nil)
		if vs, ok := checks.(*verifySession); ok && vs.ciJudges() && (ciErr != nil || ciState == adapters.CINone) && ctx.Err() == nil {
			return g.notJudged(ctx, vs, repoDir, askpass, owner, repoName, branch, baseBranch, pr, ciErr)
		}
		if ciErr != nil && ownerMerges && ctx.Err() == nil {
			// CI that has not finished is the owner's to watch; the PR is
			// still reviewed first.
			if out, stop := gate(); stop {
				return out
			}
			return g.ownerHandOver(ctx, hold, owner, repoName, handOver)
		}
		if ciErr != nil {
			return ExecutionOutcome{
				FinalState:  store.WorkStateNeedsOwner,
				Phase:       "ci_wait_failed",
				ErrorKind:   "ci_error",
				ErrorDetail: ciErr.Error(),
				PRNumber:    pr.Number,
				PRURL:       pr.URL,
			}
		}
		if ciState == adapters.CIFailure {
			return g.ciFailedOutcome(ctx, pr, owner, repoName, headSHA, ownerMerges, ciRepair)
		}
		if out, stop := gate(); stop {
			return out
		}
		if ownerMerges || auth.OnlyIf != nil && (ciState != adapters.CISuccess || !auth.OnlyIf()) {
			return g.ownerHandOver(ctx, hold, owner, repoName, handOver)
		}
		if held, ok := g.heldForReview(ctx, hold, owner, repoName, handOver); ok {
			return held
		}
		if ciState == adapters.CINone {
			// No check ran at all on this head — the repository has no CI
			// workflow, or none reported a status for it — so nothing here
			// verified the change. Vapula merges only work a check passed
			// (CIT-762): the PR waits for the owner with why instead of going
			// in unverified. A hold above still gets its say first: a held PR
			// is queued for a frontier review, which is more than the note.
			out := handOver
			out.ErrorDetail = ciNoneNote(hasCI)
			return out
		}

		out, rebase := g.landPR(ctx, landing{repoDir: repoDir, askpass: askpass, owner: owner, repoName: repoName,
			branch: branch, baseBranch: baseBranch, pr: pr, auth: auth}, headSHA, rebaseAttempt == maxRebases)
		if !rebase {
			return out
		}

		newSHA, rerr := g.rebaseAndReverify(ctx, repoDir, askpass, branch, baseBranch, headSHA, checks)
		if rerr != nil {
			return ExecutionOutcome{
				FinalState:  store.WorkStateNeedsOwner,
				Phase:       "rebase_conflict",
				ErrorKind:   "merge_conflict",
				ErrorDetail: rerr.Error(),
				PRNumber:    pr.Number,
				PRURL:       pr.URL,
			}
		}
		if m, ok := checks.(headMover); ok {
			m.movedHead(headSHA, newSHA)
		}
		headSHA = newSHA
	}
	return ExecutionOutcome{
		FinalState: store.WorkStateNeedsOwner,
		Phase:      "merge_failed",
		PRNumber:   pr.Number,
		PRURL:      pr.URL,
	}
}

// resolveMergeAuth is the git authority the job merges its PR under: the
// base branch's authority read before the agent ran (verifySession.
// baseAuthority), lifted to the integration branch where it names no merge
// mode (vap-ygek.26). The vapula-bot's own PRs default to agent merge when
// nothing says otherwise; its push to the default branch stays with the owner.
func resolveMergeAuth(auth adapters.GitAuthority, owner, integrationBranch, baseBranch string) adapters.GitAuthority {
	auth = mergeAuthority(auth, integrationBranch, baseBranch)
	if auth.Merge == "" && strings.EqualFold(strings.TrimSpace(owner), "vapula-bot") {
		return adapters.GitAuthority{
			Commit:        "agent",
			PushBranch:    "agent",
			PushMain:      "owner",
			Merge:         "agent",
			DefaultBranch: baseBranch,
		}
	}
	return auth
}

// hasCIWorkflows reports whether the base branch has CI of its own. An error
// counts as none: the PR then waits for the owner.
func (g GitPipelineExecutor) hasCIWorkflows(ctx context.Context, owner, repoName, baseBranch string) (has bool) {
	_ = retryWhileForgeDown(ctx, g.publishRetryWindow(), func() (e error) {
		has, e = g.Forge.HasCIWorkflows(ctx, owner, repoName, baseBranch)
		return e
	})
	return has
}

// ciWaitWindow says how often the job polls CI on its PR, how long one check
// may run, and how long the checks may wait for a runner; what the executor
// leaves unset falls back to the default limits.
func (g GitPipelineExecutor) ciWaitWindow() (poll, run, queue time.Duration) {
	def := config.DefaultLimits()
	return cmp.Or(g.CIPollInterval, def.CIPollInterval), cmp.Or(g.CIWaitTimeout, def.CIWaitTimeout), cmp.Or(g.CIQueueTimeout, def.CIQueueTimeout)
}

// ciNoneNote says why a PR no check ran on waits for the owner: Vapula does
// not merge work nothing verified (CIT-762). hasCI tells the two ways a PR
// comes back CINone — the repository has no CI workflow at all, or one exists
// but reported no status on this head in time.
func ciNoneNote(hasCI bool) string {
	if hasCI {
		return "Left for the owner to merge: no CI check reported a status on this PR's commit, so nothing verified the change and Vapula will not merge it."
	}
	return "Left for the owner to merge: the repository has no CI workflow, so no check ran on this PR and Vapula will not merge unverified work."
}

// mergePR merges the PR at headSHA, riding out a forge that is down; a merge
// whose reply was lost counts as done. The error is errNotMergeable when the
// branch conflicts with its base, which clean knows while the forge only says
// "try again later".
func (g GitPipelineExecutor) mergePR(ctx context.Context, owner, repoName, branch, baseBranch string, number int, headSHA, method string, auth adapters.GitAuthority, clean func() bool) error {
	tries := 0
	mergeErr := retryWhileForgeDown(ctx, g.publishRetryWindow(), func() error {
		// A lost reply may hide a merge that went through: ask before merging again.
		if tries++; tries > 1 {
			if merged, known := g.prMergedNow(ctx, owner, repoName, number); known && merged {
				return nil
			}
		}
		err := g.Forge.MergePR(ctx, owner, repoName, adapters.MergeRequest{
			PRNumber:      number,
			HeadSHA:       headSHA,
			SourceBranch:  branch,
			TargetBranch:  baseBranch,
			IsDefaultBase: true,
			Method:        method,
			Authority:     auth,
		})
		if err != nil && adapters.ReadAnswer(nil, err, clean) == adapters.CIConflict {
			return fmt.Errorf("%w: %v", errNotMergeable, err)
		}
		return err
	})
	if mergeErr != nil {
		// The reply was lost (a timeout or a proxy error) but the merge may have gone
		// through. Asked once: the retries above already waited out the forge.
		if merged, _ := g.prMergedNow(ctx, owner, repoName, number); merged {
			mergeErr = nil
		}
	}
	return mergeErr
}

// waitForCI polls the checks of headSHA until they pass or fail. Only a check
// that runs uses up its time; waiting for a runner has its own, longer limit,
// and a forge that is away counts against neither. CINone: no check reported
// in time, which a repair gives as long as a runner (vap-3eods).
func (g GitPipelineExecutor) waitForCI(ctx context.Context, owner, repoName, headSHA string, hasCI, repair bool) (adapters.CIState, error) {
	if headSHA == "" {
		return adapters.CINone, nil
	}
	poll, runLimit, queueLimit := g.ciWaitWindow()
	ran := map[string]time.Duration{}
	var queued, longest time.Duration
	var wait forgeWait
	polled := time.Now()
	for {
		checks, err := g.Forge.CommitStatuses(ctx, owner, repoName, headSHA)
		took := time.Since(polled)
		polled = polled.Add(took)
		state := adapters.ReadAnswer(checks, err, nil)
		if state != adapters.CIAway {
			wait.since = time.Time{}
		}
		switch state {
		case adapters.CISuccess, adapters.CIFailure:
			if err != nil {
				return adapters.CINone, fmt.Errorf("poll CI status: %w", err)
			}
			return state, nil
		case adapters.CIAway:
			wait.note(ctx, err)
		case adapters.CINone, adapters.CINotStarted:
			clear(ran)
			queued += took
			if state == adapters.CINone && (!repair && (!hasCI || queued >= runLimit) || queued >= queueLimit) {
				return state, nil
			}
			if queued >= queueLimit {
				return state, fmt.Errorf("CI did not start within %s: the runners are busy", queueLimit)
			}
		case adapters.CIPending:
			if ran, longest = runningFor(ran, checks, err, took); longest < runLimit {
				break
			}
			if err != nil {
				return state, fmt.Errorf("CI did not finish within %s; last poll: %w", runLimit, err)
			}
			return state, fmt.Errorf("CI did not finish within %s", runLimit)
		}
		select {
		case <-ctx.Done():
			return adapters.CIPending, ctx.Err()
		case <-time.After(poll):
		}
	}
}

// runningFor adds took to how long each check has run, which starts again for
// a check that no longer runs, and returns the longest. While the forge answers
// with errors (err), the known checks run on, and so does the forge itself, "".
func runningFor(ran map[string]time.Duration, checks []adapters.CommitStatus, err error, took time.Duration) (now map[string]time.Duration, longest time.Duration) {
	if err != nil {
		checks = []adapters.CommitStatus{{}}
		for name := range ran {
			checks = append(checks, adapters.CommitStatus{Context: name})
		}
	}
	now = map[string]time.Duration{}
	for _, c := range checks {
		if adapters.ReadAnswer([]adapters.CommitStatus{c}, nil, nil) == adapters.CIPending {
			now[c.Context] = ran[c.Context] + took
			longest = max(longest, now[c.Context])
		}
	}
	return now, longest
}

// rebaseChecks is what a rebase after a merge conflict runs in the job's
// worker (verifySession): the verify command, and arc to rewrite its
// generated architecture blocks. nil: neither.
type rebaseChecks interface {
	reverify(context.Context) error
	canRegenerateArch() bool
	regenerateArch(context.Context) error
}

func (g GitPipelineExecutor) rebaseAndReverify(
	ctx context.Context,
	repoDir, askpass, branch, baseBranch, pushed string, // the head the forge has
	checks rebaseChecks,
) (string, error) {
	if err := g.fetchBase(ctx, repoDir, askpass, baseBranch); err != nil {
		return "", fmt.Errorf("git fetch origin %s: %v", baseBranch, err)
	}
	before := clearForRebase(ctx, repoDir, askpass)
	pushed = leaseHead(ctx, repoDir, askpass, branch, pushed, before)
	if out, err := runGit(ctx, repoDir, askpass, "rebase", "origin/"+baseBranch); err != nil {
		// A conflict only in arc's generated blocks is resolved, and arc
		// rewrites them from the rebased tree (vap-h959); only a job with a
		// worker container can run arc.
		if checks == nil || !checks.canRegenerateArch() {
			_, _ = runGit(ctx, repoDir, askpass, "rebase", "--abort")
			return "", fmt.Errorf("git rebase onto origin/%s conflicted: %s", baseBranch, out)
		}
		if rerr := resolveArcOnlyRebase(ctx, repoDir, askpass); rerr != nil {
			_, _ = runGit(ctx, repoDir, askpass, "rebase", "--abort")
			return "", fmt.Errorf("git rebase onto origin/%s conflicted: %s (%v)", baseBranch, out, rerr)
		}
		// On failure the checkout goes back to the unrebased branch, clean,
		// as an aborted rebase leaves it.
		undo := func(err error) (string, error) {
			_, _ = runGit(ctx, repoDir, askpass, "reset", "-q", "--hard", before)
			_, _ = runGit(ctx, repoDir, askpass, "clean", "-fdq", "--", "architecture")
			return "", err
		}
		if err := checks.regenerateArch(ctx); err != nil {
			return undo(fmt.Errorf("regenerate the architecture map after the rebase: %v", err))
		}
		if err := commitRegeneratedArch(ctx, repoDir, askpass, baseBranch); err != nil {
			return undo(err)
		}
	}
	if checks != nil {
		if err := checks.reverify(ctx); err != nil {
			return "", fmt.Errorf("post-rebase %v", err)
		}
	}
	if err := retryWhileForgeDown(ctx, g.publishRetryWindow(), func() error {
		// The lease names the commit the forge has: the clone has one
		// branch, so git keeps no record of the job branch there.
		lease := "--force-with-lease=" + branch + ":" + pushed
		return gitOp(runGit(ctx, repoDir, askpass, "push", lease, "origin", branch))
	}); err != nil {
		return "", fmt.Errorf("git push --force-with-lease: %v", err)
	}
	sha, err := runGit(ctx, repoDir, askpass, "rev-parse", "HEAD")
	if err != nil {
		return "", err
	}
	return strings.TrimSpace(sha), nil
}

// resumeOpenedPR reads the PR a job opened before a vapulad restart. A PR
// that was merged or closed in the meantime settles the job (settled true);
// an open one is returned as the forge has it now.
func (g GitPipelineExecutor) resumeOpenedPR(ctx context.Context, pr adapters.PullRequest, owner, repoName string) (adapters.PullRequest, ExecutionOutcome, bool) {
	reader, ok := g.Forge.(adapters.PRReader)
	if !ok {
		return pr, ExecutionOutcome{}, false
	}
	cur, err := g.readPR(ctx, reader, owner, repoName, pr.Number)
	if err != nil {
		return pr, ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "pr_check", ErrorKind: "env_error",
			ErrorDetail: fmt.Sprintf("read PR #%d after a restart: %v", pr.Number, err), PRNumber: pr.Number, PRURL: pr.URL}, true
	}
	if cur.URL == "" {
		cur.URL = pr.URL
	}
	switch {
	case cur.Merged:
		return cur, ExecutionOutcome{FinalState: store.WorkStateDone, Phase: "merged", PRNumber: cur.Number, PRURL: cur.URL}, true
	case cur.State == "closed":
		return cur, ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "pr_closed", ErrorKind: "pr_closed",
			ErrorDetail: fmt.Sprintf("PR #%d was closed without merging", cur.Number), PRNumber: cur.Number, PRURL: cur.URL}, true
	}
	return cur, ExecutionOutcome{}, false
}

// prMergedNow asks the forge once whether PR number is merged; known is
// false when it cannot say.
func (g GitPipelineExecutor) prMergedNow(ctx context.Context, owner, repoName string, number int) (merged, known bool) {
	reader, ok := g.Forge.(adapters.PRReader)
	if !ok {
		return false, false
	}
	cur, err := reader.GetPR(ctx, owner, repoName, number)
	return err == nil && cur.Merged, err == nil
}

// readPR reads PR number, retrying while the forge is down.
func (g GitPipelineExecutor) readPR(ctx context.Context, reader adapters.PRReader, owner, repoName string, number int) (adapters.PullRequest, error) {
	var cur adapters.PullRequest
	err := retryWhileForgeDown(ctx, g.publishRetryWindow(), func() (e error) {
		cur, e = reader.GetPR(ctx, owner, repoName, number)
		return e
	})
	return cur, err
}

// ciFailedOutcome is what follows red CI on the job's PR: a repair round
// while rounds are left (vap-ygek.3), else a failed job, or, when the owner
// merges the PR, the owner told why it is red (vap-ygek.21).
func (g GitPipelineExecutor) ciFailedOutcome(ctx context.Context, pr adapters.PullRequest, owner, repoName, headSHA string,
	ownerMerges bool, ciRepair func(context.Context, adapters.PullRequest, string) (ExecutionOutcome, bool)) ExecutionOutcome {
	// An agent round fixes it while rounds are left (vap-ygek.3).
	if ciRepair != nil {
		if out, ok := ciRepair(ctx, pr, headSHA); ok {
			return out
		}
	}
	if ownerMerges {
		return ExecutionOutcome{
			FinalState: store.WorkStateNeedsOwner,
			Phase:      "ci_failed",
			ErrorKind:  "ci_failed",
			ErrorDetail: fmt.Sprintf("CI failed on PR #%d (%s) and the repair rounds did not fix it. %s",
				pr.Number, pr.URL, g.ciFailureText(ctx, owner, repoName, headSHA)),
			PRNumber: pr.Number,
			PRURL:    pr.URL,
		}
	}
	return ExecutionOutcome{
		FinalState:  store.WorkStateFailed,
		Phase:       "ci_failed",
		ErrorKind:   "ci_failed",
		ErrorDetail: fmt.Sprintf("CI failed on PR #%d (%s)", pr.Number, pr.URL),
		PRNumber:    pr.Number,
		PRURL:       pr.URL,
	}
}
