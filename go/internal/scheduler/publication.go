package scheduler

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
	"vapula.dev/vapula/internal/verify"
)

const (
	defaultCIPollInterval = 15 * time.Second
	defaultCIWaitTimeout  = 15 * time.Minute
	defaultMaxRebases     = 2
)

func loadGitAuthority(repoDir string) adapters.GitAuthority {
	raw, err := os.ReadFile(filepath.Join(repoDir, ".fleet.json"))
	if err != nil {
		return adapters.GitAuthority{}
	}
	var fj struct {
		GitAuthority adapters.GitAuthority `json:"git_authority"`
	}
	if err := json.Unmarshal(raw, &fj); err != nil {
		return adapters.GitAuthority{}
	}
	return fj.GitAuthority
}

// canAutoMerge reports whether .fleet.json explicitly authorizes Vapula to
// auto-merge green PRs (merge: "agent" or "auto"). Repos with merge: "pr" or
// "owner" stop at pr_opened for human review.
func canAutoMerge(auth adapters.GitAuthority) bool {
	mode := strings.ToLower(strings.TrimSpace(auth.Merge))
	return (mode == "agent" || mode == "auto") && auth.CanMergePR(auth.DefaultBranch, true)
}

func isMergeConflictErr(err error) bool {
	if err == nil {
		return false
	}
	s := strings.ToLower(err.Error())
	return strings.Contains(s, "405") ||
		strings.Contains(s, "409") ||
		strings.Contains(s, "conflict") ||
		strings.Contains(s, "not mergeable") ||
		strings.Contains(s, "already")
}

// publishAndMergePR waits for CI and auto-merges the PR while the scheduler
// still holds resource_locks, preventing sibling beads from branching off an
// unmerged base and conflicting (vap-cwb8). On conflict it rebases onto the
// updated base, re-verifies, force-pushes, and retries merge.
func (g GitPipelineExecutor) publishAndMergePR(
	ctx context.Context,
	item *store.WorkItem,
	repoDir, askpass, owner, repoName, branch, baseBranch string,
	pr adapters.PullRequest,
) ExecutionOutcome {
	auth := loadGitAuthority(repoDir)
	if auth.Merge == "" && strings.EqualFold(strings.TrimSpace(owner), "vapula-bot") {
		auth = adapters.GitAuthority{
			Commit:        "agent",
			PushBranch:    "agent",
			PushMain:      "owner",
			Merge:         "agent",
			DefaultBranch: baseBranch,
		}
	}
	if !canAutoMerge(auth) {
		return ExecutionOutcome{
			FinalState: store.WorkStateDone,
			Phase:      "pr_opened",
			PRNumber:   pr.Number,
			PRURL:      pr.URL,
		}
	}

	pollInterval := g.CIPollInterval
	if pollInterval <= 0 {
		pollInterval = defaultCIPollInterval
	}
	waitTimeout := g.CIWaitTimeout
	if waitTimeout <= 0 {
		waitTimeout = defaultCIWaitTimeout
	}

	headSHA := pr.HeadSHA
	if headSHA == "" {
		if sha, err := runGit(ctx, repoDir, askpass, "rev-parse", "HEAD"); err == nil {
			headSHA = strings.TrimSpace(sha)
		}
	}

	hasCI, _ := g.Forge.HasCIWorkflows(ctx, owner, repoName, baseBranch)
	for rebaseAttempt := 0; rebaseAttempt <= defaultMaxRebases; rebaseAttempt++ {
		ciState, ciErr := g.waitForCI(ctx, owner, repoName, headSHA, hasCI, pollInterval, waitTimeout)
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
			return ExecutionOutcome{
				FinalState:  store.WorkStateFailed,
				Phase:       "ci_failed",
				ErrorKind:   "ci_failed",
				ErrorDetail: fmt.Sprintf("CI failed on PR #%d (%s)", pr.Number, pr.URL),
				PRNumber:    pr.Number,
				PRURL:       pr.URL,
			}
		}

		mergeErr := g.Forge.MergePR(ctx, owner, repoName, adapters.MergeRequest{
			PRNumber:      pr.Number,
			HeadSHA:       headSHA,
			SourceBranch:  branch,
			TargetBranch:  baseBranch,
			IsDefaultBase: true,
			Method:        "merge",
			Authority:     auth,
		})
		if mergeErr == nil {
			return ExecutionOutcome{
				FinalState: store.WorkStateDone,
				Phase:      "merged",
				PRNumber:   pr.Number,
				PRURL:      pr.URL,
			}
		}
		if !isMergeConflictErr(mergeErr) || rebaseAttempt == defaultMaxRebases {
			return ExecutionOutcome{
				FinalState:  store.WorkStateNeedsOwner,
				Phase:       "merge_failed",
				ErrorKind:   "merge_conflict",
				ErrorDetail: fmt.Sprintf("merge PR #%d failed: %v", pr.Number, mergeErr),
				PRNumber:    pr.Number,
				PRURL:       pr.URL,
			}
		}

		newSHA, rerr := g.rebaseAndReverify(ctx, item, repoDir, askpass, branch, baseBranch)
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
		headSHA = newSHA
	}
	return ExecutionOutcome{
		FinalState: store.WorkStateNeedsOwner,
		Phase:      "merge_failed",
		PRNumber:   pr.Number,
		PRURL:      pr.URL,
	}
}

func (g GitPipelineExecutor) waitForCI(
	ctx context.Context,
	owner, repoName, headSHA string,
	hasCI bool,
	pollInterval, waitTimeout time.Duration,
) (adapters.CIState, error) {
	if headSHA == "" {
		return adapters.CINone, nil
	}
	deadline := time.Now().Add(waitTimeout)
	noneSince := time.Time{}
	for {
		state, err := g.Forge.GetCIStatus(ctx, owner, repoName, headSHA)
		if err != nil {
			return adapters.CINone, fmt.Errorf("poll CI status: %w", err)
		}
		switch state {
		case adapters.CISuccess, adapters.CIFailure:
			return state, nil
		case adapters.CINone:
			if !hasCI {
				return adapters.CINone, nil
			}
			if noneSince.IsZero() {
				noneSince = time.Now()
			} else if time.Since(noneSince) >= 4*pollInterval {
				return adapters.CINone, nil
			}
		}
		if time.Now().After(deadline) {
			return adapters.CIPending, fmt.Errorf("CI did not finish within %s", waitTimeout)
		}
		select {
		case <-ctx.Done():
			return adapters.CIPending, ctx.Err()
		case <-time.After(pollInterval):
		}
	}
}

func (g GitPipelineExecutor) rebaseAndReverify(
	ctx context.Context,
	item *store.WorkItem,
	repoDir, askpass, branch, baseBranch string,
) (string, error) {
	if out, err := runGit(ctx, repoDir, askpass, "fetch", "origin", baseBranch); err != nil {
		return "", fmt.Errorf("git fetch origin %s: %s", baseBranch, out)
	}
	if out, err := runGit(ctx, repoDir, askpass, "rebase", "origin/"+baseBranch); err != nil {
		_, _ = runGit(ctx, repoDir, askpass, "rebase", "--abort")
		return "", fmt.Errorf("git rebase onto origin/%s conflicted: %s", baseBranch, out)
	}
	changedOut, _ := runGit(ctx, repoDir, askpass, "diff", "--name-only", "origin/"+baseBranch+"..HEAD")
	var changed []string
	for _, f := range strings.Split(changedOut, "\n") {
		if t := strings.TrimSpace(f); t != "" {
			changed = append(changed, t)
		}
	}
	verifyCmd, requires := detectVerifyCommand(repoDir)
	if len(verifyCmd) > 0 && g.Verifier.Executor != nil {
		vRes := g.Verifier.Verify(ctx, verify.Candidate{
			RunID:                  sanitizeName(item.ExternalID) + "-rebase",
			Repo:                   item.Repo,
			WorkspaceDir:           repoDir,
			VerifyCommand:          verifyCmd,
			Requires:               requires,
			ChangedFiles:           changed,
			AllowStaticArcFastPath: true,
		})
		if vRes.Outcome != verify.OutcomePass {
			return "", fmt.Errorf("post-rebase verify failed (%s): %s", vRes.Outcome, vRes.Detail)
		}
	}
	if out, err := runGit(ctx, repoDir, askpass, "push", "--force-with-lease", "origin", branch); err != nil {
		return "", fmt.Errorf("git push --force-with-lease: %s", out)
	}
	sha, err := runGit(ctx, repoDir, askpass, "rev-parse", "HEAD")
	if err != nil {
		return "", err
	}
	return strings.TrimSpace(sha), nil
}
