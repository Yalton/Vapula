package scheduler

import (
	"context"
	"errors"
	"fmt"
	"strings"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// A repository that allows only fast-forward merges takes a PR only when its
// branch holds the newest base. A branch that is behind is rebased, pushed and
// checked by CI again before the merge.
//
// An earlier review stands after such a rebase. The rebase stops on any
// conflict (only arc's generated blocks are regenerated, vap-h959), so the
// change is the reviewed commits replayed; what is new under them was landed
// on the base by its own PR; and the verify command and CI run again on the
// result. This is what a rebase after a merge conflict already does. A CI
// repair round after the rebase makes a new commit, which is reviewed.

// mergeStyle is the style to merge owner/repo's PRs with. A forge that cannot
// say gets a merge commit, and refuses it itself if it does not allow one.
func (g GitPipelineExecutor) mergeStyle(ctx context.Context, owner, repoName string) string {
	reader, ok := g.Forge.(adapters.MergeStyleReader)
	if !ok {
		return adapters.MergeCommit
	}
	style := adapters.MergeCommit
	_ = retryWhileForgeDown(ctx, g.publishRetryWindow(), func() error {
		s, err := reader.MergeStyle(ctx, owner, repoName)
		if err == nil {
			style = s
		}
		return err
	})
	return style
}

// behindBase fetches baseBranch and reports whether headSHA lacks its newest
// commit. When git cannot say, the forge is asked to merge and enforces it.
func (g GitPipelineExecutor) behindBase(ctx context.Context, repoDir, askpass, baseBranch, headSHA string) bool {
	if g.fetchBase(ctx, repoDir, askpass, baseBranch) != nil {
		return false
	}
	base, err := runGit(ctx, repoDir, askpass, "rev-parse", "--verify", "-q", "origin/"+baseBranch)
	if err != nil {
		return false
	}
	common, err := runGit(ctx, repoDir, askpass, "merge-base", base, headSHA)
	return err == nil && common != base
}

func (g GitPipelineExecutor) fetchBase(ctx context.Context, repoDir, askpass, baseBranch string) error {
	return retryWhileForgeDown(ctx, g.publishRetryWindow(), func() error {
		return gitOp(runGit(ctx, repoDir, askpass, "fetch", "origin", baseBranch))
	})
}

// mergesCleanly reports whether git merges headSHA into the newest baseBranch
// without a conflict; false also when git cannot say.
func (g GitPipelineExecutor) mergesCleanly(ctx context.Context, repoDir, askpass, baseBranch, headSHA string) bool {
	if g.fetchBase(ctx, repoDir, askpass, baseBranch) != nil {
		return false
	}
	_, err := runGit(ctx, repoDir, askpass, "merge-tree", "--write-tree", "origin/"+baseBranch, headSHA)
	return err == nil
}

// clearForRebase drops what a vapulad killed during an earlier rebase left in
// the checkout (a half-finished rebase, files its verify command changed), any
// of which git would refuse to rebase over; the job's work is all committed by
// now. It returns HEAD.
func clearForRebase(ctx context.Context, repoDir, askpass string) string {
	_, _ = runGit(ctx, repoDir, askpass, "rebase", "--abort")
	_, _ = runGit(ctx, repoDir, askpass, "reset", "-q", "--hard")
	head, _ := runGit(ctx, repoDir, askpass, "rev-parse", "HEAD")
	return head
}

// leaseHead is the commit the rebase's push may replace: pushed, or head when
// the forge already has this checkout's own head, which a vapulad killed
// between a push and saving it does not know.
func leaseHead(ctx context.Context, repoDir, askpass, branch, pushed, head string) string {
	out, err := runGit(ctx, repoDir, askpass, "ls-remote", "origin", "refs/heads/"+branch)
	if err == nil && head != "" && strings.HasPrefix(out, head+"\t") {
		return head
	}
	return pushed
}

// landing is the PR publishAndMergePR wants merged.
type landing struct {
	repoDir, askpass, owner, repoName, branch, baseBranch string

	pr   adapters.PullRequest
	auth adapters.GitAuthority
}

// landPR merges the PR at headSHA. rebase is true when the branch has to be
// rebased onto the base first; otherwise out is how the job ends. lastTry
// says no rebase is left.
func (g GitPipelineExecutor) landPR(ctx context.Context, l landing, headSHA string, lastTry bool) (out ExecutionOutcome, rebase bool) {
	method := g.mergeStyle(ctx, l.owner, l.repoName)
	fastForward := method == adapters.FastForwardOnly
	behind := func() bool { return g.behindBase(ctx, l.repoDir, l.askpass, l.baseBranch, headSHA) }
	var mergeErr error
	if fastForward && behind() {
		mergeErr = fmt.Errorf("the branch is still behind %s after the allowed rebases", l.baseBranch)
		rebase = !lastTry
	} else {
		mergeErr = g.mergePR(ctx, l.owner, l.repoName, l.branch, l.baseBranch, l.pr.Number, headSHA, method, l.auth,
			func() bool { return g.mergesCleanly(ctx, l.repoDir, l.askpass, l.baseBranch, headSHA) })
		if mergeErr == nil {
			return ExecutionOutcome{FinalState: store.WorkStateDone, Phase: "merged", PRNumber: l.pr.Number, PRURL: l.pr.URL}, false
		}
		// A fast-forward refused for a branch that is not behind will not
		// pass after a rebase that changes nothing.
		if fastForward {
			rebase = !lastTry && behind()
		} else {
			rebase = !lastTry && errors.Is(mergeErr, errNotMergeable)
		}
	}
	if rebase {
		return ExecutionOutcome{}, true
	}
	return ExecutionOutcome{
		FinalState:  store.WorkStateNeedsOwner,
		Phase:       "merge_failed",
		ErrorKind:   "merge_conflict",
		ErrorDetail: fmt.Sprintf("merge PR #%d failed: %v", l.pr.Number, mergeErr),
		PRNumber:    l.pr.Number,
		PRURL:       l.pr.URL,
	}, false
}

// headMover records that vapulad rebased the PR's head without changing what
// it does (verifySession).
type headMover interface{ movedHead(from, to string) }

// movedHead makes a restart carry on from the rebased head, and keeps an
// approval of the head it replaces.
func (v *verifySession) movedHead(from, to string) {
	if v.pr != nil {
		v.pr.HeadSHA = to
	}
	if v.keepApproval != nil {
		v.keepApproval(from, to)
	}
	v.setStage(v.stage)
}
