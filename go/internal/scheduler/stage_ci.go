package scheduler

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"strings"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// stageCIRepair: the PR's CI failed and an agent run in the same worker is
// repairing it (js.CIRounds counts the rounds started).
const stageCIRepair = "ci_repair"

// ciLogNote heads the failing lines the agent is given: the links in the
// check statuses need a forge login the worker does not have.
const ciLogNote = "The CI job pages need a forge login you do not have; Vapula read the failing lines for you:"

// startCIRepair begins a CI repair round for the job's PR, whose CI failed
// on failedSHA, and carries the job on to its end (vap-ygek.3). It returns
// false when no round is left, so the caller fails the job.
func (g GitPipelineExecutor) startCIRepair(ctx context.Context, run *jobRun, pr adapters.PullRequest, failedSHA string) (ExecutionOutcome, bool) {
	js := run.js
	max := g.MaxCIRepairs
	if max <= 0 {
		max = config.DefaultLimits().MaxCIRepairs
	}
	if g.Driver == nil || js.CIRounds >= max || failedSHA == "" {
		return ExecutionOutcome{}, false
	}
	logs := g.ciFailureText(ctx, js.ForgeOwner, js.RepoName, failedSHA)
	js.CIRounds++
	js.RepairKind = ""
	js.CIFailedSHA = failedSHA
	js.CIPrompt = ciRepairPrompt(js.Prompt, pr, js.CIRounds, max, logs)
	js.CIResult = nil
	// Each round gets the verify repairs a first run gets.
	run.vs.repairs, run.vs.state = 0, verifyNotRun
	run.vs.setStage(stageCIRepair) // saves the round before the agent starts
	return g.ciRepairStage(ctx, run), true
}

// ciFailureText is the failing CI lines for the prompt, or what to do when
// they cannot be read.
func (g GitPipelineExecutor) ciFailureText(ctx context.Context, owner, repo, sha string) string {
	return ciFailureTextFrom(ctx, g.Forge, owner, repo, sha)
}

// ciFailureTextFrom is ciFailureText for any forge that may read CI logs.
func ciFailureTextFrom(ctx context.Context, forge any, owner, repo, sha string) string {
	why := "this forge cannot read CI logs"
	if reader, ok := forge.(adapters.CILogReader); ok {
		excerpt, unavailable, err := reader.FailedCILogs(ctx, owner, repo, sha)
		switch {
		case err != nil:
			why = err.Error()
		case excerpt != "":
			return ciLogNote + "\n```\n" + excerpt + "\n```"
		default:
			why = unavailable
		}
	}
	return fmt.Sprintf("Vapula could not read the CI job logs (%s). Reproduce the failure locally: run the "+
		"repository's own test command and the steps of its CI workflow.", why)
}

func ciRepairPrompt(task string, pr adapters.PullRequest, round, max int, logs string) string {
	var b strings.Builder
	fmt.Fprintf(&b, "CI failed on pull request #%d, which holds your change for this task:\n\n%s\n\n", pr.Number, strings.TrimSpace(task))
	b.WriteString(logs)
	fmt.Fprintf(&b, "\n\nThis is CI repair round %d of %d. Fix the cause in the code or the tests, "+
		"keep the change to what the task asks, and run the failing checks again before you finish. "+
		"Do not disable or skip a check to make it pass.", round, max)
	return b.String()
}

// ciRepairStage runs (or, after a restart, follows) the job's current CI
// repair round, pushes what it changed to the PR branch, and goes back to
// waiting for CI.
func (g GitPipelineExecutor) ciRepairStage(ctx context.Context, run *jobRun) ExecutionOutcome {
	js, vs := run.js, run.vs
	pr := ExecutionOutcome{}
	if vs.pr != nil {
		pr.PRNumber, pr.PRURL = vs.pr.Number, vs.pr.URL
	}
	name, label, phase := js.repairRound()
	tag := js.RunTag + "-" + name // event ids apart from the first run's
	spec := js.runSpec(run.dir)
	spec.Prompt, spec.RunName = js.CIPrompt, name
	spec.AfterTurn = func(turnCtx context.Context, emit func(harnesses.Event)) string {
		next := vs.afterTurn(turnCtx, emit)
		if next != "" {
			g.recordPromptEvent(ctx, js.ThreadID, tag, vs.repairs, next)
		}
		return next
	}
	if js.CIResult == nil {
		g.recordPromptEvent(ctx, js.ThreadID, tag, 0, js.CIPrompt)
		hRes := g.runAgent(ctx, js.ThreadID, tag, spec)
		if stopped(ctx) {
			return stoppedOutcome(pr)
		}
		js.CIResult = &hRes
		vs.setStage(stageCIRepair) // saves the result: a restart now goes on to the push
	}
	hRes := *js.CIResult
	if hRes.Outcome != harnesses.OutcomeCompleted && hRes.Outcome != harnesses.OutcomeIdleTimeout {
		// The PR stays open: a requeue would start the task again beside it.
		out := providerFailureOutcome(hRes, js.Provider, js.Model)
		out.FinalState, out.Phase = store.WorkStateNeedsOwner, phase+"_repair_failed"
		out.ErrorDetail = fmt.Sprintf("%s did not finish (%s): %s", label, hRes.Outcome, hRes.ErrorDetail)
		out.PRNumber, out.PRURL = pr.PRNumber, pr.PRURL
		return out
	}
	if vs.state == verifyNotRun {
		vs.finalCheck(ctx, js.IdleTimeout)
	}
	if vs.state == verifyOOM {
		pr.FinalState, pr.Phase, pr.ErrorKind = store.WorkStateNeedsOwner, "worker_oom", string(harnesses.OutcomeOOM)
		pr.ErrorDetail = "the verify command was killed at the worker container's " + harnesses.WorkerMemoryLimit + " memory limit during " + label
		return pr
	}
	// The round's work-in-progress commits become one commit on the PR.
	if out, err := runGit(ctx, run.repoDir, run.askpass, "reset", "-q", "--soft", js.CIFailedSHA); err != nil {
		return g.ciRepairGitFailure(pr, "git reset", out)
	}
	removeTryItEvidence(run.repoDir)                            // the PR already carries the first record
	_ = os.Remove(filepath.Join(run.repoDir, reviewResultFile)) // only the reviewer writes it (stage_review.go)
	dropCoreDumps(ctx, run.repoDir, run.askpass)
	dropNestedRepos(ctx, run.repoDir, run.askpass)
	// A repair round that only touched the job's scratch changed nothing
	// publishable (job_scratch.go, CIT-694).
	if st, _ := statusExcludingJobScratch(ctx, run.repoDir, run.askpass); strings.TrimSpace(st) == "" {
		pr.FinalState, pr.Phase, pr.ErrorKind = store.WorkStateFailed, "ci_failed", "ci_failed"
		pr.ErrorDetail = fmt.Sprintf("CI failed on PR #%d and repair round %d changed nothing", pr.PRNumber, js.CIRounds)
		if js.RepairKind == repairReview {
			// The PR stays open with the reviewer's findings on it.
			pr.FinalState, pr.Phase, pr.ErrorKind = store.WorkStateNeedsOwner, PhaseReviewChangesRequested, PhaseReviewChangesRequested
			pr.ErrorDetail = fmt.Sprintf("the reviewer asked for changes on PR #%d and %s changed nothing", pr.PRNumber, label)
		}
		if msg := strings.TrimSpace(hRes.FinalMessage); msg != "" {
			pr.ErrorDetail += "; the agent said: " + tailText(msg, 1500)
		}
		return pr
	}
	if out, err := stageJobChanges(ctx, run.repoDir, run.askpass); err != nil {
		return g.ciRepairGitFailure(pr, "git add", out)
	}
	// Faking a test into passing is most tempting when CI is red.
	if stop, ok := publicationGuard(ctx, run.repoDir, run.vs.secrets); !ok {
		pr.FinalState, pr.Phase, pr.ErrorKind = stop.FinalState, stop.Phase, stop.ErrorKind
		pr.ErrorDetail = fmt.Sprintf("%s on PR #%d was not pushed: %s", label, pr.PRNumber, stop.ErrorDetail)
		return pr
	}
	msg := fmt.Sprintf("Fix CI on PR #%d (round %d)", pr.PRNumber, js.CIRounds)
	if js.RepairKind == repairReview {
		msg = fmt.Sprintf("Address review on PR #%d (round %d)", pr.PRNumber, js.Review.Repairs)
	}
	if phase, errKind, detail := commitAndPushBranch(ctx, run.repoDir, run.askpass, js.Branch, msg, true, g.publishRetryWindow()); phase != "" {
		return g.ciRepairGitFailure(pr, phase+" "+errKind, detail)
	}
	// The forge updates a PR's head after a push in its own time: CI is
	// polled on the commit pushed here, not on what the PR says yet.
	if sha, err := runGit(ctx, run.repoDir, run.askpass, "rev-parse", "HEAD"); err == nil && vs.pr != nil {
		vs.pr.HeadSHA = strings.TrimSpace(sha)
	}
	vs.setStage(stagePublish)
	return g.publishStage(ctx, run)
}

func (g GitPipelineExecutor) ciRepairGitFailure(pr ExecutionOutcome, step, detail string) ExecutionOutcome {
	pr.FinalState, pr.Phase, pr.ErrorKind = store.WorkStateNeedsOwner, "ci_repair_push", "git"
	pr.ErrorDetail = step + ": " + detail
	return pr
}

// repairRound names the current repair round: its run name, how messages
// call it, and its phase prefix.
func (js *jobState) repairRound() (name, label, phase string) {
	if js.RepairKind == repairReview && js.Review != nil {
		return fmt.Sprintf("revfix%d", js.Review.Repairs), fmt.Sprintf("review repair round %d", js.Review.Repairs), "review"
	}
	return fmt.Sprintf("ci%d", js.CIRounds), fmt.Sprintf("CI repair round %d", js.CIRounds), "ci"
}
