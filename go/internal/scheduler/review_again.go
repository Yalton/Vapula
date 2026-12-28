package scheduler

import (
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

// reviewOnlyStart sets up a fresh Review again run to start at the publish
// stage on the job's open PR: publishWork reads the PR from the forge
// (resumeOpenedPR) and takes it through CI, the review and the merge, as it
// would after the agent. The branch checked out at the start is the PR's
// (checkoutJobBranch continues it), and the merge rules come from the base
// branch, not from the PR's tree. It returns false for an ordinary run.
func reviewOnlyStart(item *store.WorkItem, js *jobState, vs *verifySession) bool {
	if !itemReviewOnly(item) {
		return false
	}
	vs.baseAuthority = baseBranchAuthority(vs.repoDir, js.BaseBranch)
	vs.baseFleet = baseBranchFleetJSON(vs.repoDir, js.BaseBranch)
	vs.baseCommand = ReadRepoPolicy([]byte(vs.baseFleet), func(string) bool { return false }).VerifyCommand
	vs.state = verifyPassed
	vs.pr = &adapters.PullRequest{Number: item.PRNumber, URL: item.PRURL}
	js.Stage = stagePublish
	return true
}
