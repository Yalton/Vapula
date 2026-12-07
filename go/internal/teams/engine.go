package teams

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"time"

	"vapula.dev/vapula/internal/store"
)

// PieceSpec defines one unit of work proposed by a Team Lead.
type PieceSpec struct {
	ID          string   `json:"id"`
	Repo        string   `json:"repo"`
	Title       string   `json:"title"`
	Description string   `json:"description"`
	Instruction string   `json:"instruction"`
	Builder     string   `json:"builder"`
	Agent       string   `json:"agent"`
	DependsOn   []string `json:"depends_on"`
}

// Engine schedules multi-agent team DAG pieces directly onto the unified store.
type Engine struct {
	Store *store.Store
	Now   func() time.Time
}

// EnqueuePieces converts a Team Lead's piece DAG into WorkItems with explicit
// depends_on edges on the shared scheduler.
func (e Engine) EnqueuePieces(ctx context.Context, threadID string, pieces []PieceSpec) (int, error) {
	if threadID == "" || len(pieces) == 0 {
		return 0, errors.New("threadID and non-empty pieces are required")
	}
	now := time.Now()
	if e.Now != nil {
		now = e.Now()
	}
	count := 0
	for _, p := range pieces {
		deps := make([]string, 0, len(p.DependsOn))
		for _, d := range p.DependsOn {
			deps = append(deps, fmt.Sprintf("team:%s:%s", threadID, d))
		}
		desc := p.Description
		if desc == "" {
			desc = p.Instruction
		}
		payload, _ := json.Marshal(map[string]any{
			"thread_id":   threadID,
			"piece_id":    p.ID,
			"title":       p.Title,
			"description": desc,
		})
		agent := p.Builder
		if agent == "" {
			agent = p.Agent
		}
		if agent == "" {
			agent = "local"
		}
		if err := e.Store.EnqueueWorkItem(ctx, store.WorkItem{
			ID:          fmt.Sprintf("team:%s:%s", threadID, p.ID),
			SourceKind:  "team",
			Repo:        p.Repo,
			ExternalID:  threadID + ":" + p.ID,
			EpicID:      threadID,
			AgentID:     agent,
			Priority:    1,
			DependsOn:   deps,
			PayloadJSON: string(payload),
		}, now); err != nil {
			return count, err
		}
		count++
	}
	return count, nil
}
