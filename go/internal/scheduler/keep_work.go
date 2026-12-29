package scheduler

import (
	"context"
	"fmt"
	"os"
	"path/filepath"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// A job whose agent ran and that then goes back to the queue (its provider
// ran out of usage, refused the model or the sign-in, or the model server
// kept failing) used to lose the agent's uncommitted edits with its job
// directory: the next provider started over from the base branch
// (vap-ozfn, d-55583a55bd25 on 2026-12-28). keepWork saves them first.
//
// The edits are committed with vapulad's own git directory, never the
// worker's .git, after the same credential and tamper guards a publish runs,
// and pushed to the job's branch. The commit is recorded on the work item
// (store.SavedWorkKey), so the next attempt continues from it
// (checkoutJobBranch) and is told so (continuedBranchNote). When a guard
// stops the change or the push fails, the checkout is kept on the host
// (holdCheckout) and nothing is pushed.

// savedWorkMessage heads the commit that saves a job's unfinished work.
const savedWorkMessage = "WIP: unfinished work of %s, saved when the job went back to the queue (not verified)"

// keepsWork reports whether out leaves work to save: the job goes back to
// the queue after its agent ran, it is not a benchmark or a walk, and it has
// no pull request (a job with one already continues from its branch).
func keepsWork(item *store.WorkItem, js *jobState, out ExecutionOutcome) bool {
	return out.FinalState == store.WorkStateQueued && js != nil && js.AgentResult != nil &&
		item.PRNumber <= 0 && itemBench(item) == nil && itemWalk(item) == nil
}

// keepWork saves the job's work in dir as described above. It returns a note
// for the job's record ("" when there was nothing to save) and whether the
// checkout must be kept on the host instead.
func (g GitPipelineExecutor) keepWork(ctx context.Context, item *store.WorkItem, js *jobState, dir string, target adapters.RepoTarget) (note string, hold bool) {
	repoDir := filepath.Join(dir, "repo")
	if hostGitEnv(repoDir) == nil {
		return "", false
	}
	// vapulad's own git may have been killed mid-command (runJob does the same).
	_ = os.Remove(filepath.Join(hostGitDir(repoDir), "index.lock"))
	askpass, err := writeAskPass(dir, target.GitUser, target.GitToken)
	if err != nil {
		return "", false
	}
	_ = os.Remove(filepath.Join(repoDir, reviewResultFile))
	dropCoreDumps(ctx, repoDir, askpass) // stages every change
	dropNestedRepos(ctx, repoDir, askpass)
	if out, err := runGit(ctx, repoDir, askpass, "add", "-A"); err != nil {
		return "The job's unfinished work could not be saved (git add: " + out + ").", true
	}
	_, diffErr := runGit(ctx, repoDir, askpass, "diff", "--cached", "--quiet", "HEAD")
	staged := diffErr != nil
	ahead, _ := runGit(ctx, repoDir, askpass, "rev-list", "--count", "origin/"+js.BaseBranch+"..HEAD")
	if !staged && (ahead == "" || ahead == "0") {
		return "", false
	}
	if staged {
		if stop, ok := publicationGuard(ctx, repoDir, []string{js.BrokerToken}); !ok {
			return "The job's unfinished work was not pushed: " + stop.ErrorDetail, true
		}
		if out, err := runGit(ctx, repoDir, askpass, "commit", "-q", "-m", fmt.Sprintf(savedWorkMessage, item.ExternalID)); err != nil {
			return "The job's unfinished work could not be saved (git commit: " + out + ").", true
		}
	}
	err = retryWhileForgeDown(ctx, g.publishRetryWindow(), func() error {
		return gitOp(runGit(ctx, repoDir, askpass, "push", "--force", "-q", "origin", "HEAD:refs/heads/"+js.Branch))
	})
	if err != nil {
		return "The job's unfinished work could not be pushed (" + err.Error() + ").", true
	}
	sha, err := runGit(ctx, repoDir, askpass, "rev-parse", "HEAD")
	if err != nil {
		return "", true
	}
	if g.Store != nil {
		if err := g.Store.SetSavedWork(ctx, item.ID, sha); err != nil {
			return "The job's unfinished work was pushed to " + js.Branch + " but could not be recorded: " + err.Error(), true
		}
	}
	return fmt.Sprintf("Its unfinished work is saved on branch %s (%s); the next attempt continues from it.", js.Branch, shortSHA(sha)), false
}
