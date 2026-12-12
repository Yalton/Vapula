package scheduler

import (
	"context"
	"encoding/json"
	"fmt"
	"slices"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// A bead whose job fails is tried again, maxFailuresPerAgent times in all on
// each agent, then moves one step up the repository's .fleet.json ladder
// (carried in the payload by intake). At the top, or with no ladder, it is
// labelled fleet:failed for the owner. Failure is the signal: a model that
// cannot do the work is replaced, not retried forever. Python did this in
// agent-fleet-scan.py escalate() (vap-ygek.27).
const maxFailuresPerAgent = 2

// failedOnTheModel reports whether outcome is the agent failing at the work,
// which counts against it. Out of memory, an environment, forge or broker
// problem, a git error, anything waiting for the owner and a PR whose CI
// repair rounds ran out (ci_failed; its PR stays open) do not.
func failedOnTheModel(o ExecutionOutcome) bool {
	if o.FinalState != store.WorkStateFailed {
		return false
	}
	switch o.Phase {
	case "worker_failed":
		return o.ErrorKind == string(harnesses.OutcomeFailed) || o.ErrorKind == string(harnesses.OutcomeIdleTimeout)
	case "no_changes":
		return o.ErrorKind == "no_changes" || o.ErrorKind == "files_missing"
	case PhaseModelDegenerate:
		return true
	}
	return false
}

// itemLadder is the ladder intake recorded for item, or nil.
func itemLadder(item *store.WorkItem) []string {
	var p struct {
		Ladder []string `json:"ladder"`
	}
	_ = json.Unmarshal([]byte(item.PayloadJSON), &p)
	return p.Ladder
}

// nextOnLadder is the agent above current, or "" at the top or off the
// ladder: an agent the ladder does not name never moves.
func nextOnLadder(current string, ladder []string) string {
	i := slices.Index(ladder, current)
	if i < 0 || i+1 >= len(ladder) {
		return ""
	}
	return ladder[i+1]
}

// retryOrStepUp turns a bead's failed outcome into a retry, a move up the
// ladder, or a stop that labels the bead for the owner.
func (s *Scheduler) retryOrStepUp(ctx context.Context, item *store.WorkItem, outcome *ExecutionOutcome, now time.Time) {
	if item.SourceKind != "bead" || !failedOnTheModel(*outcome) {
		return
	}
	n, err := s.Store.BumpAgentFailures(ctx, item.ID, item.AgentID)
	if err != nil {
		return
	}
	note := ""
	switch next := nextOnLadder(item.AgentID, itemLadder(item)); {
	case n < maxFailuresPerAgent && outcome.Phase != PhaseModelDegenerate:
		// A model whose output degenerated already had its second chance
		// (a fresh session); it is not run again (vap-39xd).
		note = fmt.Sprintf("attempt %d of %d on %s failed (%s); trying again", n, maxFailuresPerAgent, item.AgentID, outcome.Phase)
		outcome.FinalState, outcome.Phase = store.WorkStateQueued, "retry"
	case next != "":
		if err := s.Store.SetWorkItemAgent(ctx, item.ID, next, now); err != nil {
			return
		}
		note = fmt.Sprintf("failed %d times on %s (%s); moving up the ladder to %s", n, item.AgentID, outcome.Phase, next)
		outcome.FinalState, outcome.Phase = store.WorkStateQueued, "escalated"
	default:
		note = fmt.Sprintf("failed %d times on %s (%s), the last agent it may use; labelled fleet:failed for the owner", n, item.AgentID, outcome.Phase)
		if lab, ok := s.Beads.(adapters.BeadLabeler); ok && s.Beads != nil {
			_ = lab.AddLabel(ctx, extractDatabase(item.PayloadJSON), item.ExternalID, "fleet:failed")
		}
	}
	if outcome.ErrorDetail != "" {
		note += ": " + outcome.ErrorDetail
	}
	outcome.ErrorDetail = note
	if outcome.FinalState == store.WorkStateQueued {
		if noter, ok := s.Beads.(adapters.BeadNoter); ok && s.Beads != nil {
			detail := note
			if len(detail) > 600 {
				detail = detail[:600] + "…"
			}
			_ = noter.Note(ctx, extractDatabase(item.PayloadJSON), item.ExternalID, now.UTC().Format("2006-01-02 15:04 UTC")+" Vapula: "+detail)
		}
	}
}
