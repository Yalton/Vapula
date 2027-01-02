package scheduler

import (
	"context"
	"encoding/json"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// itemReviewOnly says the owner asked for Review again (store/review_again.go):
// this run reviews the item's open PR as it stands, without the agent.
func itemReviewOnly(item *store.WorkItem) bool {
	if item == nil || item.PRNumber <= 0 {
		return false
	}
	var m map[string]any
	_ = json.Unmarshal([]byte(item.PayloadJSON), &m)
	on, _ := m[store.ReviewOnlyKey].(bool)
	return on
}

// writer is the provider and model that wrote the job's work: this run's,
// unless a Review again run recorded the earlier writer.
func (js *jobState) writer() (provider, model string) {
	if js.WriterProvider != "" {
		return js.WriterProvider, js.WriterModel
	}
	return js.Provider, js.Model
}

// reviewOnlyStart sets up a fresh Review again run to start at the publish
// stage on the job's open PR: publishWork reads the PR from the forge
// (resumeOpenedPR) and takes it through CI, the review and the merge, as it
// would after the agent; red CI or requested changes still go to the author.
// The branch checked out at the start is the PR's (checkoutJobBranch
// continues it), and the merge rules come from the base branch, not from the
// PR's tree. The writer is the provider and model of the job's last run, so
// the review skips the model that wrote the work and a local writer's PR is
// still held. Once the stage is saved the flag is taken off the item: a
// message or a hand-off afterwards runs the agent again. It returns false
// for an ordinary run.
func (g GitPipelineExecutor) reviewOnlyStart(ctx context.Context, item *store.WorkItem, js *jobState, vs *verifySession, dir string) bool {
	if !itemReviewOnly(item) {
		return false
	}
	vs.baseAuthority = baseBranchAuthority(vs.repoDir, js.BaseBranch)
	vs.baseFleet = baseBranchFleetJSON(vs.repoDir, js.BaseBranch)
	vs.baseCommand = ReadRepoPolicy([]byte(vs.baseFleet), func(string) bool { return false }).VerifyCommand
	vs.state = verifyPassed
	vs.pr = &adapters.PullRequest{Number: item.PRNumber, URL: item.PRURL}
	if head, err := runGit(ctx, vs.repoDir, "", "rev-parse", "HEAD"); err == nil {
		vs.pr.HeadSHA = head
	}
	if g.Store != nil && js.ThreadID != "" {
		if last, err := g.Store.LatestAttempt(ctx, js.ThreadID); err == nil && last != nil && last.Provider != "" {
			js.WriterProvider, js.WriterModel = last.Provider, last.Model
		}
	}
	js.Stage, js.Verify = stagePublish, vs.snapshot()
	if err := js.save(dir); err == nil && g.Store != nil {
		_ = g.Store.ClearReviewOnly(ctx, item.ID)
	}
	return true
}
