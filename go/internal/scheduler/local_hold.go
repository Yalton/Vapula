package scheduler

import (
	"context"
	"fmt"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// Local-model pull requests wait for a review (vap-vvgh; the owner's
// decision of 2026-12-13 in yalt/map decisions/2026-12-13-survive-a-
// frontier-outage.md). A job whose agent ran on the local model never has
// its PR merged by Vapula on its own, whatever the repository's merge
// setting: the PR is labelled (HeldReviewLabel) and left open. Only an
// approval by a reviewer on a frontier provider lets it merge in the job.
// Once a frontier agent has usage again (Scheduler.HeldReviewAgent),
// ReviewHeldPRs runs each held job once more on that agent, on the same
// branch, told to review and fix the local model's work; that run is a
// frontier job, so its PR merges as any other does. Without a frontier
// agent the PRs wait for the owner.

// DefaultHeldReviewLabel is the label a held PR gets when settings name none.
const DefaultHeldReviewLabel = "fleet:needs-review"

// maxFrontierReviews is how many frontier runs one held job gets; past that
// its PR waits for the owner.
const maxFrontierReviews = 2

// heldReviewNote is the job's note on a held PR.
const heldReviewNote = "Held for review: the local model wrote this change, so Vapula does not merge it on its own. " +
	"A frontier reviewer reviews it and merges it when one has usage; until then it waits for the owner."

// isFrontierProvider reports whether provider is a frontier one; "" is the
// local model, as harnesses.ResolveRuntime resolves it.
func isFrontierProvider(provider string) bool {
	p := strings.ToLower(strings.TrimSpace(provider))
	return p != "" && p != "local"
}

// localHoldReason says why the job's PR must wait although git authority
// lets Vapula merge it: its agent ran on the local model and no frontier
// reviewer approved it. "" when it may merge.
func localHoldReason(js *jobState) string {
	if wp, _ := js.writer(); isFrontierProvider(wp) {
		return ""
	}
	// At the merge the review gate has passed: the PR's head (or the head
	// a conflict rebase brought in from the base) is the approved one, and
	// rs.Provider is where that approving review ran.
	if rs := js.Review; rs != nil && rs.Approved != "" && isFrontierProvider(rs.Provider) {
		return ""
	}
	return heldReviewNote
}

// heldForReview is handOver held for review, with the PR labelled, when
// hold says the PR must wait (ok); hold nil never holds.
func (g GitPipelineExecutor) heldForReview(ctx context.Context, hold func() string, owner, repoName string, handOver ExecutionOutcome) (ExecutionOutcome, bool) {
	if hold == nil {
		return handOver, false
	}
	why := hold()
	if why == "" {
		return handOver, false
	}
	g.labelHeld(ctx, owner, repoName, handOver.PRNumber)
	handOver.ErrorKind, handOver.ErrorDetail = store.ErrorKindHeldForReview, why
	return handOver, true
}

// ownerHandOver is handOver for a repository whose owner merges: a PR the
// local model wrote gets the held-review label too, so the owner sees it,
// but it is not queued for a frontier review (the owner reviews it anyway).
func (g GitPipelineExecutor) ownerHandOver(ctx context.Context, hold func() string, owner, repoName string, handOver ExecutionOutcome) ExecutionOutcome {
	if hold != nil && hold() != "" {
		g.labelHeld(ctx, owner, repoName, handOver.PRNumber)
	}
	return handOver
}

// labelHeld puts the held-review label on the PR, once and best effort: the
// hold is the job's outcome, not the label.
func (g GitPipelineExecutor) labelHeld(ctx context.Context, owner, repoName string, number int) {
	label := DefaultHeldReviewLabel
	if g.HeldReviewLabel != nil {
		label = strings.TrimSpace(g.HeldReviewLabel())
	}
	l, ok := g.Forge.(adapters.PRLabeler)
	if !ok || label == "" || number <= 0 {
		return
	}
	if err := l.LabelPR(ctx, owner, repoName, number, label); err != nil {
		fmt.Printf("vapulad: label held PR %s/%s#%d failed: %v\n", owner, repoName, number, err)
	}
}

// frontierReviewPrompt is the instruction of the frontier run on a held PR.
func frontierReviewPrompt(prNumber int, prURL string) string {
	return fmt.Sprintf("The local model did this task, and its pull request #%d (%s) is held for a frontier review: "+
		"this branch holds its work. Review that work against the task as a careful reviewer would: wrong behaviour, missed parts "+
		"of the task, broken edge cases, weakened or hollow tests, security problems. Fix every defect you find on this branch and "+
		"run the tests. When the work is right, change nothing and say so in your final message.", prNumber, prURL)
}

// ReviewHeldPRs queues each held job (store.HeldForReview) again on the
// agent HeldReviewAgent names, when it names one, and says so in the job's
// thread. A job that has had maxFrontierReviews runs stays for the owner.
func (s *Scheduler) ReviewHeldPRs(ctx context.Context) (queued int, err error) {
	if s.HeldReviewAgent == nil {
		return 0, nil
	}
	items, err := s.Store.HeldForReview(ctx)
	if err != nil || len(items) == 0 {
		return 0, err
	}
	agent := s.HeldReviewAgent()
	if agent == "" {
		return 0, nil // no frontier agent has usage: the PRs wait
	}
	nowFn := s.Now
	if nowFn == nil {
		nowFn = time.Now
	}
	for i := range items {
		item := &items[i]
		if store.FrontierReviews(item.PayloadJSON) >= maxFrontierReviews {
			continue
		}
		now := nowFn()
		ok, qerr := s.Store.QueueFrontierReview(ctx, item.ID, agent, frontierReviewPrompt(item.PRNumber, item.PRURL), now)
		if qerr != nil {
			err = qerr
			continue
		}
		if !ok {
			continue
		}
		queued++
		threadID := itemThreadID(item)
		if threadID != "" {
			_ = s.Store.ReassignThread(ctx, threadID, agent, "queued", "")
		}
		s.threadNotice(ctx, threadID, item, now, store.PhaseFrontierReview,
			fmt.Sprintf("A frontier agent has usage again: %s reviews PR #%d, which the local model wrote, and merges it when it is right.", agent, item.PRNumber))
	}
	return queued, err
}
