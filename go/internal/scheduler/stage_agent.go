package scheduler

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"time"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

func (g GitPipelineExecutor) recordPromptEvent(ctx context.Context, threadID, runTag string, attempt int, prompt string) {
	if g.Store == nil || threadID == "" {
		return
	}
	id := fmt.Sprintf("prompt-%s-a%d", runTag, attempt)
	payload := map[string]any{
		"id":        id,
		"type":      "fleet.prompt",
		"text":      prompt,
		"timestamp": time.Now().UTC().UnixMilli(),
	}
	body, _ := json.Marshal(payload)
	seq, _ := g.Store.AddEvent(ctx, store.ThreadEvent{
		ThreadID: threadID,
		EventID:  id,
		Role:     "",
		BodyJSON: string(body),
	})
	if g.OnPublish != nil && seq > 0 {
		g.OnPublish(threadID, map[string]any{"type": "event", "seq": seq, "series": 0, "bead_seq": 0, "piece_id": "", "role": "", "event": payload})
	}
}

// recordWorkerEvent stores ev on the job and returns what it stored, or nil.
func (g GitPipelineExecutor) recordWorkerEvent(ctx context.Context, threadID, runTag string, ev harnesses.Event) map[string]any {
	if g.Store == nil || threadID == "" || ev.Kind == "acp_thought" {
		return nil
	}
	var payload map[string]any
	// Harness event ids are unique within a job and stable when its log is
	// replayed after a restart, so a replayed event is not recorded twice.
	evID := fmt.Sprintf("%s-%s", runTag, ev.ID)
	switch ev.Kind {
	case "acp_tool_call":
		if err := json.Unmarshal([]byte(ev.Text), &payload); err != nil {
			return nil
		}
	case "verify_output":
		payload = map[string]any{
			"id": evID, "type": "tool_call", "tool": "verify", "status": "running",
			"output": ev.Text, "timestamp": ev.Timestamp.UTC().UnixMilli(),
		}
	case "acp_message":
		if strings.TrimSpace(ev.Text) == "" {
			return nil
		}
		payload = map[string]any{
			"id":   evID,
			"kind": "MessageEvent",
			"llm_message": map[string]any{
				"role":    "assistant",
				"content": []map[string]string{{"type": "text", "text": ev.Text}},
			},
			"timestamp": ev.Timestamp.UTC().UnixMilli(),
		}
	default:
		if strings.TrimSpace(ev.Text) == "" {
			return nil
		}
		var ok bool
		payload, ok = TranslateOpenCodeLine(ev.Text, evID, ev.Timestamp)
		if !ok {
			return nil
		}
	}
	body, _ := json.Marshal(payload)
	seq, _ := g.Store.AddEvent(ctx, store.ThreadEvent{
		ThreadID: threadID,
		EventID:  evID,
		Role:     "",
		BodyJSON: string(body),
	})
	if g.OnPublish != nil && seq > 0 {
		g.OnPublish(threadID, map[string]any{"type": "event", "seq": seq, "series": 0, "bead_seq": 0, "piece_id": "", "role": "", "event": payload})
	}
	return payload
}

// TranslateOpenCodeLine converts one line of `opencode run --format json` NDJSON
// output into a ThreadView-compatible event (tool_call for collapsible Agent activity
// blocks, MessageEvent for assistant prose, error for errors). Returns ok=false for
// step boundary markers that should not be persisted.
func TranslateOpenCodeLine(line, fallbackID string, ts time.Time) (map[string]any, bool) {
	trimmed := strings.TrimSpace(line)
	if trimmed == "" {
		return nil, false
	}
	tsMs := ts.UTC().UnixMilli()
	if ts.IsZero() {
		tsMs = time.Now().UTC().UnixMilli()
	}
	if !strings.HasPrefix(trimmed, "{") {
		return map[string]any{
			"id":        fallbackID,
			"type":      "tool_call",
			"tool":      "worker",
			"status":    "completed",
			"output":    trimmed,
			"timestamp": tsMs,
		}, true
	}
	var raw struct {
		Type      string `json:"type"`
		Timestamp int64  `json:"timestamp"`
		Error     any    `json:"error"`
		Part      struct {
			ID        string `json:"id"`
			MessageID string `json:"messageID"`
			Tool      string `json:"tool"`
			CallID    string `json:"callID"`
			Text      string `json:"text"`
			State     struct {
				Status string         `json:"status"`
				Input  map[string]any `json:"input"`
				Output string         `json:"output"`
				Title  string         `json:"title"`
			} `json:"state"`
		} `json:"part"`
	}
	if err := json.Unmarshal([]byte(trimmed), &raw); err != nil {
		return map[string]any{
			"id":        fallbackID,
			"type":      "tool_call",
			"tool":      "worker",
			"status":    "completed",
			"output":    trimmed,
			"timestamp": tsMs,
		}, true
	}
	if raw.Timestamp > 0 {
		tsMs = raw.Timestamp
	}
	id := raw.Part.ID
	if id == "" {
		id = fallbackID
	}
	switch raw.Type {
	case "step_start", "step_finish":
		return nil, false
	case "tool_use":
		status := raw.Part.State.Status
		if status == "" {
			status = "completed"
		}
		return map[string]any{
			"id":        id,
			"type":      "tool_call",
			"tool":      raw.Part.Tool,
			"callId":    raw.Part.CallID,
			"messageId": raw.Part.MessageID,
			"status":    status,
			"args":      raw.Part.State.Input,
			"output":    raw.Part.State.Output,
			"title":     raw.Part.State.Title,
			"timestamp": tsMs,
		}, true
	case "text":
		if strings.TrimSpace(raw.Part.Text) == "" {
			return nil, false
		}
		return map[string]any{
			"id":   id,
			"kind": "MessageEvent",
			"llm_message": map[string]any{
				"role":    "assistant",
				"content": []map[string]string{{"type": "text", "text": raw.Part.Text}},
			},
			"timestamp": tsMs,
		}, true
	case "error":
		return map[string]any{
			"id":        id,
			"type":      "error",
			"error":     raw.Error,
			"timestamp": tsMs,
		}, true
	default:
		return nil, false
	}
}

// workerFailureOutcome maps a harness run that did not complete to the item's
// outcome. An OOM kill is an infrastructure fault, not a model failure, so it
// goes to the owner with the out-of-memory reason instead of failing the bead.
// provider is the one the agent ran on; a usage-limit outcome carries it so
// the scheduler can mark that provider out (ProviderRefused).
func workerFailureOutcome(hRes harnesses.RunResult, provider string) ExecutionOutcome {
	return providerFailureOutcome(hRes, provider, "")
}

// providerFailureOutcome is workerFailureOutcome for a run on provider and
// model. Any failure of a frontier provider (a refused model or sign-in, a
// usage limit, an outage) is the provider's, not the job's: the job is
// requeued and moves to the next provider (vap-m8ue).
func providerFailureOutcome(hRes harnesses.RunResult, provider, model string) ExecutionOutcome {
	frontier := provider != "" && provider != "local"
	if hRes.Outcome == harnesses.OutcomeUnknown && !frontier {
		hRes.Outcome = harnesses.OutcomeFailed // the bead ladder takes it
	}
	switch hRes.Outcome {
	case harnesses.OutcomeModelRefused, harnesses.OutcomeSignInFailed, harnesses.OutcomeModelUnavailable, harnesses.OutcomeUnknown:
		if !frontier {
			break // the local model server: as before
		}
		return ExecutionOutcome{FinalState: store.WorkStateQueued, Phase: PhaseProviderFailed, ErrorKind: string(hRes.Outcome),
			ErrorDetail: hRes.ErrorDetail, Provider: provider, Model: model}
	}
	switch hRes.Outcome {
	case harnesses.OutcomeStartupEnvError:
		return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "worker_failed", ErrorKind: string(hRes.Outcome), ErrorDetail: hRes.ErrorDetail}
	case harnesses.OutcomeOOM:
		return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "worker_oom", ErrorKind: string(hRes.Outcome), ErrorDetail: hRes.ErrorDetail}
	case harnesses.OutcomeUsageHandover:
		// Vapula stopped the agent at the usage threshold: the job's work is
		// saved and it moves to the next provider (usage_handover.go).
		return ExecutionOutcome{FinalState: store.WorkStateQueued, Phase: PhaseUsageHandover, ErrorKind: string(hRes.Outcome), ErrorDetail: hRes.ErrorDetail, Provider: provider, Model: model}
	case harnesses.OutcomeUsageLimit:
		// The provider is out of usage, not the job: the scheduler moves it
		// to the next provider's agent.
		return ExecutionOutcome{FinalState: store.WorkStateQueued, Phase: PhaseUsageLimit, ErrorKind: string(hRes.Outcome), ErrorDetail: hRes.ErrorDetail, Provider: provider, Model: model}
	case harnesses.OutcomeBrokerRefused:
		// Vapula's own broker, not the job: run again with a fresh grant.
		return ExecutionOutcome{FinalState: store.WorkStateQueued, Phase: PhaseBrokerRefused, ErrorKind: string(hRes.Outcome), ErrorDetail: hRes.ErrorDetail}
	case harnesses.OutcomeBrokerPolicy:
		return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: string(hRes.Outcome), ErrorKind: string(hRes.Outcome),
			ErrorDetail: "the credential broker does not forward this request, so the fleet's broker rules need changing: " + hRes.ErrorDetail}
	case harnesses.OutcomeModelDegenerate:
		// The model failing, not the server: the job fails with the reason
		// and the scheduler moves it off this agent (vap-39xd).
		return ExecutionOutcome{FinalState: store.WorkStateFailed, Phase: PhaseModelDegenerate, ErrorKind: string(hRes.Outcome), ErrorDetail: hRes.ErrorDetail}
	case harnesses.OutcomeModelUnavailable:
		// Infrastructure, not the job: requeue it to run again later.
		return ExecutionOutcome{FinalState: store.WorkStateQueued, Phase: "model_unavailable", ErrorKind: string(hRes.Outcome), ErrorDetail: hRes.ErrorDetail}
	default:
		return ExecutionOutcome{FinalState: store.WorkStateFailed, Phase: "worker_failed", ErrorKind: string(hRes.Outcome), ErrorDetail: hRes.ErrorDetail}
	}
}

// agentStage runs (or runs again) the job's agent, with verify after each
// turn, and then checks its work.
func (g GitPipelineExecutor) agentStage(ctx context.Context, run *jobRun) ExecutionOutcome {
	js, vs := run.js, run.vs
	runSpec := js.runSpec(run.dir)
	walk := itemWalk(run.item) != nil
	// A walk tests and changes nothing, so no turn is verified.
	if !walk {
		runSpec.AfterTurn = func(turnCtx context.Context, emit func(harnesses.Event)) string {
			next := vs.afterTurn(turnCtx, emit)
			if next != "" {
				g.recordPromptEvent(ctx, js.ThreadID, js.RunTag, vs.repairs, next)
			}
			return next
		}
	}
	g.recordPromptEvent(ctx, js.ThreadID, js.RunTag, 0, js.Prompt+js.TryIt)
	hRes := g.runAgentUntilHandover(ctx, run.item, js, runSpec)
	js.AgentResult = &hRes
	vs.setStage(stageAgentDone)
	return g.checkStage(ctx, run)
}
