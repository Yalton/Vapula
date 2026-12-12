package scheduler

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"time"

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
	next := ""
	if s.NextAgent != nil {
		next = s.NextAgent(item.AgentID)
	}
	threadID := itemThreadID(item)
	if next == "" {
		outcome.FinalState = store.WorkStateNeedsOwner
		outcome.Phase = PhaseUsageLimit + "_exhausted"
		outcome.ErrorDetail = fmt.Sprintf("%s is out of usage and no other agent can take the job: %s", item.AgentID, outcome.ErrorDetail)
		s.usageNotice(ctx, threadID, item, now, outcome.ErrorDetail)
		return
	}
	if err := s.Store.SetWorkItemAgent(ctx, item.ID, next, now); err != nil {
		outcome.FinalState = store.WorkStateNeedsOwner
		outcome.ErrorDetail = fmt.Sprintf("%s is out of usage; moving the job to %s failed: %v", item.AgentID, next, err)
		return
	}
	if threadID != "" {
		_ = s.Store.ReassignThread(ctx, threadID, next, "queued", "")
	}
	s.usageNotice(ctx, threadID, item, now, fmt.Sprintf("%s is out of usage; the job moves to %s and starts again.", item.AgentID, next))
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
		next = s.NextAgent(item.AgentID)
	}
	threadID := itemThreadID(item)
	if next != "" && next != item.AgentID {
		if err := s.Store.SetWorkItemAgent(ctx, item.ID, next, now); err == nil {
			if threadID != "" {
				_ = s.Store.ReassignThread(ctx, threadID, next, "queued", "")
			}
			outcome.FinalState, outcome.ErrorDetail = store.WorkStateQueued, reason+"; the job moves to "+next+" and starts again"
			s.threadNotice(ctx, threadID, item, now, PhaseModelDegenerate, outcome.ErrorDetail)
			return
		}
	}
	outcome.ErrorDetail = reason + "; no other agent may take the job, so it is not run again on this model"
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
		next := s.NextAgent(item.AgentID)
		// The fallback order is short (fallbackProviders); the bound guards
		// a settings loop.
		for i := 0; next != "" && holds.ReasonFor(next, h.Gate) != "" && i < 8; i++ {
			next = s.NextAgent(next)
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
