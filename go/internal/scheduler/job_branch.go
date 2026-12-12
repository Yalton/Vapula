package scheduler

import (
	"context"
	"errors"
	"os/exec"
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
