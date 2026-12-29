package scheduler

import (
	"context"
	"errors"
	"os/exec"
	"strings"

	"vapula.dev/vapula/internal/store"
)

// continuedBranchNote tells the agent that its branch already holds this job's earlier work.
const continuedBranchNote = "\n\nThis branch already holds the earlier work of this job (see `git log` since the base branch); continue from it rather than starting over."

// checkoutJobBranch puts the checkout on the job's work branch. Unless fresh (a new
// job, one that never opened a pull request, or a bench task), when that branch is
// already on the forge from an earlier attempt the job continues from it, so a rerun (a retry, or an owner's follow-up message) adds to
// that work instead of force-pushing a fresh branch over it (vap-ygek.36). continued
// says whether it did; an error means the forge could not say whether the branch is
// there.
func checkoutJobBranch(ctx context.Context, repoDir, askpass, branch string, fresh bool) (continued bool, out string, err error) {
	if !fresh {
		out, err = runGit(ctx, repoDir, askpass, "ls-remote", "--exit-code", "--heads", "origin", "refs/heads/"+branch)
		var exit *exec.ExitError
		switch {
		case err == nil:
			if out, err = runGit(ctx, repoDir, askpass, "fetch", "-q", "origin", "+refs/heads/"+branch+":refs/remotes/origin/"+branch); err != nil {
				return false, out, err
			}
			out, err = runGit(ctx, repoDir, askpass, "checkout", "-q", "-b", branch, "origin/"+branch)
			return err == nil, out, err
		case errors.As(err, &exit) && exit.ExitCode() == 2:
			// no such branch: a new job
		default:
			return false, out, err
		}
	}
	out, err = runGit(ctx, repoDir, askpass, "checkout", "-b", branch)
	return false, out, err
}

// branchAt reports whether the checkout's HEAD is commit sha.
func branchAt(ctx context.Context, repoDir, askpass, sha string) bool {
	head, err := runGit(ctx, repoDir, askpass, "rev-parse", "HEAD")
	return err == nil && sha != "" && strings.TrimSpace(head) == sha
}

// restartFromBase puts the job's branch back on the base branch, for a job
// that must start over.
func restartFromBase(ctx context.Context, repoDir, askpass, branch, baseBranch string) error {
	return gitOp(runGit(ctx, repoDir, askpass, "checkout", "-q", "-B", branch, "origin/"+baseBranch))
}

// checkoutItemBranch is checkoutJobBranch for item: a job continues its
// branch when it has a pull request, or when an earlier attempt saved its
// unfinished work there (keep_work.go) and the branch still points at that
// commit; a benchmark never does.
func checkoutItemBranch(ctx context.Context, item *store.WorkItem, repoDir, askpass, branch, baseBranch string) (bool, string, error) {
	saved := store.SavedWork(item.PayloadJSON)
	continued, out, err := checkoutJobBranch(ctx, repoDir, askpass, branch, itemBench(item) != nil || (item.PRNumber <= 0 && saved == ""))
	if err == nil && continued && item.PRNumber <= 0 && !branchAt(ctx, repoDir, askpass, saved) {
		// The branch moved since the work was saved: start over from the
		// base rather than continue from someone else's commit.
		return false, "", restartFromBase(ctx, repoDir, askpass, branch, baseBranch)
	}
	return continued, out, err
}
