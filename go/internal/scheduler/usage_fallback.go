package scheduler

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"time"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/ownertext"
	"vapula.dev/vapula/internal/store"
)

// PhaseUsageLimit marks a job whose agent's provider refused it for a usage
// or rate limit. It is not the job's fault: the job moves to the next
// provider's agent (vap-eg1v).
const PhaseUsageLimit = "usage_limit"

// PhaseBrokerRefused is a job requeued because Vapula's own credential
// broker refused its agent; counted with the other infrastructure requeues.
const PhaseBrokerRefused = "broker_refused"

// fallBack moves a job stopped by its provider's usage limit to the next
// agent, requeued, and says so in the job's thread. With no agent left, the
// job goes to the owner instead of failing.
func (s *Scheduler) fallBack(ctx context.Context, item *store.WorkItem, outcome *ExecutionOutcome, now time.Time) {
	threadID := itemThreadID(item)
	unknown := unknownEnds(item.PayloadJSON)
	if unknown > 1 && outcome.ErrorKind == string(harnesses.OutcomeUnknown) {
		// One other provider was tried: the cause may well be the job.
		outcome.FinalState, outcome.Phase = store.WorkStateNeedsOwner, exhaustedPhase(*outcome)
		outcome.ErrorDetail = allProvidersFailedDetail(item.AgentID, item.PayloadJSON, outcome.ErrorDetail)
		s.usageNotice(ctx, threadID, item, now, outcome.ErrorDetail)
		return
	}
	next := ""
	if s.NextAgent != nil {
		next = s.NextAgent(item.AgentID, s.localOK(ctx, item))
	}
	if next == item.AgentID {
		s.runAgainOnAnotherProvider(ctx, item, outcome, now)
		return
	}
	if next == "" && heldReviewOf(item) {
		s.backToHeld(ctx, item, outcome, now)
		return
	}
	if next == "" {
		if s.waitForProviders(ctx, item, now) {
			return
		}
		outcome.FinalState = store.WorkStateNeedsOwner
		outcome.Phase = exhaustedPhase(*outcome)
		outcome.ErrorDetail = fmt.Sprintf("%s's provider %s and no other agent can take the job: %s", item.AgentID, failureReason(*outcome), outcome.ErrorDetail)
		s.usageNotice(ctx, threadID, item, now, outcome.ErrorDetail)
		return
	}
	if err := s.Store.SetWorkItemAgent(ctx, item.ID, next, now); err != nil {
		outcome.FinalState = store.WorkStateNeedsOwner
		outcome.ErrorDetail = fmt.Sprintf("%s's provider %s; moving the job to %s failed: %v", item.AgentID, failureReason(*outcome), next, err)
		return
	}
	if threadID != "" {
		_ = s.Store.ReassignThread(ctx, threadID, next, "queued", "")
	}
	s.usageNotice(ctx, threadID, item, now, fmt.Sprintf("%s's provider %s; the job moves to %s and starts again.", item.AgentID, failureReason(*outcome), next))
}

// localOK reports whether item may move to the local model: it is safe for
// it and no provider ended for an unknown reason on it.
func (s *Scheduler) localOK(ctx context.Context, item *store.WorkItem) bool {
	return unknownEnds(item.PayloadJSON) == 0 && s.Store.WorkItemSafeForLocal(ctx, item)
}

// maxProviderSwitches bounds how often an agent that picks its provider
// runs a job again after a usage limit, in case the refused provider is not
// left out (no ProviderRefused hook).
const maxProviderSwitches = 4

// runAgainOnAnotherProvider requeues a job whose agent picks its provider:
// the provider that refused it is out for a while, so the agent picks
// another. After maxProviderSwitches the job goes to the owner, or a held
// PR's review back to waiting.
func (s *Scheduler) runAgainOnAnotherProvider(ctx context.Context, item *store.WorkItem, outcome *ExecutionOutcome, now time.Time) {
	threadID := itemThreadID(item)
	n, err := s.Store.BumpInfraAttempts(ctx, item.ID)
	if err == nil && n >= maxProviderSwitches {
		if heldReviewOf(item) {
			s.backToHeld(ctx, item, outcome, now)
			return
		}
		if s.waitForProviders(ctx, item, now) {
			return
		}
		outcome.FinalState = store.WorkStateNeedsOwner
		outcome.Phase = exhaustedPhase(*outcome)
		outcome.ErrorDetail = allProvidersFailedDetail(item.AgentID, item.PayloadJSON, outcome.ErrorDetail)
		s.usageNotice(ctx, threadID, item, now, outcome.ErrorDetail)
		return
	}
	who := outcome.Provider
	if who == "" {
		who = "its provider"
	}
	s.uncountStartIfWaiting(ctx, item)
	s.usageNotice(ctx, threadID, item, now, fmt.Sprintf("%s %s; %s runs the job again on its next provider.", who, failureReason(*outcome), item.AgentID))
}

// waitForFrontier handles a job its agent would not run on the local model
// (PhaseNoFrontier): a held PR's review goes back to waiting; any other job
// is requeued, and goes to the owner after maxProviderSwitches.
func (s *Scheduler) waitForFrontier(ctx context.Context, item *store.WorkItem, outcome *ExecutionOutcome, now time.Time) {
	if heldReviewOf(item) {
		s.backToHeld(ctx, item, outcome, now)
		return
	}
	if s.waitForProviders(ctx, item, now) {
		return
	}
	n, err := s.Store.BumpInfraAttempts(ctx, item.ID)
	if err == nil && n >= maxProviderSwitches {
		outcome.FinalState = store.WorkStateNeedsOwner
		outcome.Phase = PhaseNoFrontier + "_exhausted"
		outcome.ErrorDetail = allProvidersFailedDetail(item.AgentID, item.PayloadJSON, fmt.Sprintf("no frontier provider could take it across %d starts: %s", n, outcome.ErrorDetail))
	}
	s.usageNotice(ctx, itemThreadID(item), item, now, outcome.ErrorDetail)
}

// waitForProviders keeps a job queued, uncounted, when every provider its
// agent may use is out of usage or signed out: it starts by itself once one
// is back, and the usage hold keeps it from starting before (Server.
// UsageHolds). The owner is paged only for a sign-in, by the sign-in alert,
// never for the job (vap-i6ch). It reports whether the job waits.
func (s *Scheduler) waitForProviders(ctx context.Context, item *store.WorkItem, now time.Time) bool {
	away, signIn := s.providersAway(item.AgentID)
	if !away {
		return false
	}
	_ = s.Store.UncountStart(ctx, item.ID)
	text := "Every provider this job may use is out of usage or signed out; the job waits and starts by itself when one is back."
	if signIn {
		text = "Every provider this job may use needs the owner to sign in again; the job waits and starts by itself afterwards."
	}
	s.usageNotice(ctx, itemThreadID(item), item, now, text)
	return true
}

// exhaustedPhase is the phase of a job no provider could take: a usage
// limit, or a provider failure such as a refused model.
func exhaustedPhase(outcome ExecutionOutcome) string {
	if outcome.Phase == PhaseProviderFailed {
		return PhaseProviderFailed + "_exhausted"
	}
	return PhaseUsageLimit + "_exhausted"
}

// heldReviewOf reports whether item is a frontier review of a held PR
// (ReviewHeldPRs).
func heldReviewOf(item *store.WorkItem) bool {
	var p map[string]any
	_ = json.Unmarshal([]byte(item.PayloadJSON), &p)
	r, _ := p[store.FrontierReviewKey].(string)
	return r != ""
}

// backToHeld returns a held PR's frontier review that no frontier provider
// could run to waiting, its PR still held, without counting the run against
// maxFrontierReviews: the next frontier recovery queues it again.
func (s *Scheduler) backToHeld(ctx context.Context, item *store.WorkItem, outcome *ExecutionOutcome, now time.Time) {
	_ = s.Store.UncountFrontierReview(ctx, item.ID)
	s.uncountStartIfWaiting(ctx, item)
	outcome.FinalState = store.WorkStateDone
	outcome.Phase = "pr_opened"
	outcome.ErrorKind = store.ErrorKindHeldForReview
	outcome.ErrorDetail = "no frontier provider had usage for the review (" + outcome.ErrorDetail + "); " + heldReviewNote
	s.usageNotice(ctx, itemThreadID(item), item, now, "No frontier provider has usage for the review; the PR waits for the next one, or for the owner.")
}

func (s *Scheduler) usageNotice(ctx context.Context, threadID string, item *store.WorkItem, now time.Time, text string) {
	s.threadNotice(ctx, threadID, item, now, "usage_limit", text)
}

// threadNotice records a scheduler decision about the job in its thread,
// shown as a completed tool call named tool.
func (s *Scheduler) threadNotice(ctx context.Context, threadID string, item *store.WorkItem, now time.Time, tool, text string) {
	if threadID == "" {
		return
	}
	id := fmt.Sprintf("%s-%s-%d", strings.ReplaceAll(tool, "_", "-"), item.AgentID, now.UnixNano())
	raw, _ := json.Marshal(map[string]any{
		"id": id, "type": "tool_call", "tool": tool, "status": "completed",
		"output": text, "timestamp": now.UTC().UnixMilli(),
	})
	_, _ = s.Store.AddEvent(ctx, store.ThreadEvent{ThreadID: threadID, EventID: id, BodyJSON: string(raw)})
}

// PhaseModelDegenerate marks a job whose agent's model output degenerated:
// it kept repeating itself with no tool call, in a fresh session too. The
// model failed, not the server, so the job is not requeued on it (vap-39xd).
const PhaseModelDegenerate = "model_degenerate"

// moveOffDegenerateModel handles a direct or project job whose model output
// degenerated: it moves to the next provider's agent once, requeued, and the
// thread says so; with no agent left (a local agent has none: moving to a
// paid one is the owner's call) it stays failed with the reason. Bead jobs
// take their repository's ladder instead (retryOrStepUp).
func (s *Scheduler) moveOffDegenerateModel(ctx context.Context, item *store.WorkItem, outcome *ExecutionOutcome, now time.Time) {
	reason := fmt.Sprintf("%s's model produced degenerate output: %s", item.AgentID, outcome.ErrorDetail)
	next := ""
	if s.NextAgent != nil {
		// Never down to the local model: the job did not run out of usage.
		next = s.NextAgent(item.AgentID, false)
	}
	threadID := itemThreadID(item)
	if next != "" && next != item.AgentID {
		if err := s.Store.SetWorkItemAgent(ctx, item.ID, next, now); err == nil {
			if threadID != "" {
				_ = s.Store.ReassignThread(ctx, threadID, next, "queued", "")
			}
			outcome.FinalState, outcome.ErrorDetail = store.WorkStateQueued, ownertext.Extend(reason, "; the job moves to "+next+" and starts again")
			s.threadNotice(ctx, threadID, item, now, PhaseModelDegenerate, outcome.ErrorDetail)
			return
		}
	}
	outcome.ErrorDetail = ownertext.Extend(reason, "; no other agent may take the job, so it is not run again on this model")
	s.threadNotice(ctx, threadID, item, now, PhaseModelDegenerate, outcome.ErrorDetail)
}

// moveUsageHeld moves each queued job whose agent is over its provider's
// usage gate to the next agent in the fallback order that is not held for
// that job too, and says so in the job's thread (the owner's answer of
// 2026-12-12: move rather than wait). A job with no such agent stays queued
// and waits for the usage to reset, its queue reason saying why.
func (s *Scheduler) moveUsageHeld(ctx context.Context, holds store.UsageHolds, now time.Time) {
	if len(holds) == 0 || s.NextAgent == nil {
		return
	}
	held, err := s.Store.UsageHeldWorkItems(ctx, holds)
	if err != nil {
		return
	}
	for _, h := range held {
		item := h.Item
		localOK := s.localOK(ctx, &item)
		next := s.NextAgent(item.AgentID, localOK)
		// The fallback order is short (fleet.fallback_order); the bound
		// guards a settings loop.
		for i := 0; next != "" && holds.ReasonFor(next, h.Gate) != "" && i < 8; i++ {
			next = s.NextAgent(next, localOK)
		}
		if next == "" || next == item.AgentID || holds.ReasonFor(next, h.Gate) != "" {
			continue
		}
		if err := s.Store.SetWorkItemAgent(ctx, item.ID, next, now); err != nil {
			continue
		}
		threadID := itemThreadID(&item)
		if threadID != "" {
			_ = s.Store.ReassignThread(ctx, threadID, next, "queued", "")
		}
		s.threadNotice(ctx, threadID, &item, now, "usage_gate",
			fmt.Sprintf("%s; the job moves to %s.", holds[item.AgentID].Reason, next))
	}
}
