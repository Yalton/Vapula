package scheduler

import (
	"context"
	"fmt"
	"path/filepath"
	"time"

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
// stops the change or the push fails, the work is held on the host
// (holdWork) and nothing is pushed.

// savedWorkMessage heads the commit that saves a job's unfinished work.
const savedWorkMessage = "WIP: unfinished work of %s, saved when the job went back to the queue (not verified)"

// keepsWork reports whether out leaves work to save: the job goes back to
// the queue after its agent ran, it is not a benchmark or a walk, and it has
// no pull request (a job with one already continues from its branch).
func keepsWork(item *store.WorkItem, js *jobState, out ExecutionOutcome) bool {
	return out.FinalState == store.WorkStateQueued && js != nil && js.AgentResult != nil &&
		item.PRNumber <= 0 && itemBench(item) == nil && itemWalk(item) == nil
}

// keepForNextAttempt saves the work of a job that ended as out but was stored
// as queued, and reports whether its checkout must be kept on the host: when
// the work could not be pushed, or a pull request already holds its branch.
// A change a guard stopped is stopped again by keepWork's guards.
func (g GitPipelineExecutor) keepForNextAttempt(ctx context.Context, item *store.WorkItem, js *jobState, dir string, target adapters.RepoTarget, out ExecutionOutcome) (hold bool) {
	if out.FinalState == store.WorkStateDone || js.AgentResult == nil {
		return false
	}
	queued := out
	queued.FinalState = store.WorkStateQueued
	if out.PRNumber <= 0 && keepsWork(item, js, queued) {
		var note string
		// No stop and no lease reaches a cleanup, and a restart removes the
		// folder: a forge that stays away gets the work held instead.
		note, hold = g.keepWork(withForgeWaitEnding(ctx), item, js, dir, target)
		fmt.Printf("vapulad kept work item=%s held=%v %s\n", item.ID, hold, note)
		return hold
	}
	return g.hasCheckout(dir)
}

// keepWork saves the job's work in dir as described above. It returns a note
// for the job's record ("" when there was nothing to save) and whether the
// checkout must be kept on the host instead.
func (g GitPipelineExecutor) keepWork(ctx context.Context, item *store.WorkItem, js *jobState, dir string, target adapters.RepoTarget) (note string, hold bool) {
	defer func() { note = redact(note, jobSecrets(js)) }() // git names files
	repoDir := filepath.Join(dir, "repo")
	if hostGitEnv(repoDir) == nil {
		return "", false
	}
	askpass, err := writeAskPass(dir, target.GitUser, target.GitToken)
	if err != nil {
		return "", false
	}
	// What the forge does not have goes out as one commit: a credential in an
	// earlier local commit would otherwise be pushed with it.
	secrets := jobSecrets(js)
	_, leftOut, err := stageWork(ctx, repoDir, askpass, 0, secrets)
	if err != nil {
		return "The job's unfinished work could not be saved (" + err.Error() + ").", true
	}
	if leftOut != "" {
		g.recordKept(ctx, item.ID, leftOut) // a held bundle's record replaces it
	}
	_, diffErr := runGit(ctx, repoDir, askpass, "diff", "--cached", "--quiet", "HEAD")
	staged := diffErr != nil
	ahead, _ := runGit(ctx, repoDir, askpass, "rev-list", "--count", "origin/"+js.BaseBranch+"..HEAD")
	if !staged && (ahead == "" || ahead == "0") {
		return "", false
	}
	if staged {
		if stop, ok := publicationGuard(ctx, repoDir, jobSecrets(js)); !ok {
			return "The job's unfinished work was not pushed: " + stop.ErrorDetail, true
		}
		if out, err := runGit(ctx, repoDir, askpass, "commit", "-q", "-m", fmt.Sprintf(savedWorkMessage, item.ExternalID)); err != nil {
			return "The job's unfinished work could not be saved (git commit: " + out + ").", true
		}
	}
	// The branch may hold what an earlier attempt published, perhaps with a
	// pull request: replace only what was saved on it, or nothing.
	saved := store.SavedWork(item.PayloadJSON)
	if saved != "" { // a branch deleted since has nothing left to protect
		if out, err := runGit(ctx, repoDir, askpass, "ls-remote", "--heads", "origin", "refs/heads/"+js.Branch); err == nil && out == "" {
			saved = ""
		}
	}
	ours := "--force-with-lease=refs/heads/" + js.Branch + ":" + saved
	err = retryWhileForgeDown(ctx, g.publishRetryWindow(), func() error {
		return gitOp(runGit(ctx, repoDir, askpass, "push", ours, "-q", "origin", "HEAD:refs/heads/"+js.Branch))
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

// restartSaveDeadline is how long startup spends saving one cut-off job's
// work to its branch before it is held instead.
var restartSaveDeadline = 30 * time.Second

// SaveInterrupted saves the work of item's job, which a restart cut off and
// whose folder is about to be removed, and returns what became of a push to its
// branch ("" for none); what is held or left out goes on the attempt's record.
func (g GitPipelineExecutor) SaveInterrupted(ctx context.Context, item *store.WorkItem) string {
	dir := g.namedJobDir(item)
	js, err := loadJobState(dir)
	if err != nil || !g.hasCheckout(dir) || itemBench(item) != nil || itemWalk(item) != nil {
		return ""
	}
	g.containers().Remove(js.WorkerName) // nothing may write the tree while it is saved
	note, hold := "", true
	target, err := adapters.ParseRepoTarget(item.Repo, g.ForgeURL, g.ForgeToken, g.GitHubToken)
	// The item gets its PR number only when the job ends: a cut-off job's PR
	// is in its own state, and one cut off while publishing may have one too.
	early := js.Stage == "" || js.Stage == stageAgent || js.Stage == stageAgentDone || js.Stage == stageVerify
	if err == nil && item.PRNumber <= 0 && early && js.Verify.PR == nil {
		g.ForgeRetryWindow = -1 // startup does not wait for a forge that is down
		push, cancel := context.WithTimeout(ctx, restartSaveDeadline)
		defer cancel()
		note, hold = g.keepWork(push, item, js, dir, target)
	}
	if hold {
		g.holdWork(ctx, item, dir, js)
	}
	return note
}
