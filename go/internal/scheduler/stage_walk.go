package scheduler

import (
	"context"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/intake"
	"vapula.dev/vapula/internal/store"
)

// A journey walk job (work item source kind "walk", vap-ygek.5.5) runs one
// agent session on the repository's integration branch, after every child
// of a fleet epic has closed, to walk the epic's user journeys
// (intake.WalkPrompt). It never publishes and is never verified: in place
// of the check stage it reads the walker's .fleet-journeys.json and judges
// it. A walk ends done with phase PhaseWalked and the judged result in
// ExecutionOutcome.Walk; its outcome (clean, bugs or invalid) is also the
// work item's error_kind, which intake counts.

// SourceKindWalk is the work item kind of a journey walk.
const SourceKindWalk = intake.SourceKindWalk

// PhaseWalked is the phase of a walk that ran to its end.
const PhaseWalked = "walked"

// itemWalk returns the walk of a "walk" work item, else nil.
func itemWalk(item *store.WorkItem) *intake.WalkPayload {
	if item == nil || item.SourceKind != SourceKindWalk {
		return nil
	}
	return intake.ItemWalkPayload(item.PayloadJSON)
}

// walkStage takes the place of the check stage for a walk: the walker's
// result file is judged, and nothing is verified, committed or pushed.
func (g GitPipelineExecutor) walkStage(ctx context.Context, run *jobRun) ExecutionOutcome {
	hRes := *run.js.AgentResult
	if stopped(ctx) {
		return stoppedOutcome(ExecutionOutcome{})
	}
	// An idle stop may still have left a result.
	if hRes.Outcome != harnesses.OutcomeCompleted && hRes.Outcome != harnesses.OutcomeIdleTimeout {
		return providerFailureOutcome(hRes, run.js.Provider, run.js.Model)
	}
	res := intake.JudgeWalk(readWorkerFile(run.repoDir, intake.WalkResultFile, intake.WalkResultBytes))
	if res.Outcome == intake.WalkInvalid && hRes.Outcome == harnesses.OutcomeIdleTimeout {
		res.Problem = "the walker stopped after " + string(hRes.Outcome) + " and " + res.Problem
	}
	round := 0
	if p := itemWalk(run.item); p != nil {
		round = p.Round
	}
	return ExecutionOutcome{FinalState: store.WorkStateDone, Phase: PhaseWalked, ErrorKind: res.Outcome,
		ErrorDetail: intake.WalkSummary(res, round), Walk: &res}
}
