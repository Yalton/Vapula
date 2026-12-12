package scheduler

import (
	"context"
	"encoding/json"
	"fmt"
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
	if threadID == "" {
		return
	}
	id := fmt.Sprintf("usage-limit-%s-%d", item.AgentID, now.UnixNano())
	raw, _ := json.Marshal(map[string]any{
		"id": id, "type": "tool_call", "tool": "usage_limit", "status": "completed",
		"output": text, "timestamp": now.UTC().UnixMilli(),
	})
	_, _ = s.Store.AddEvent(ctx, store.ThreadEvent{ThreadID: threadID, EventID: id, BodyJSON: string(raw)})
}
