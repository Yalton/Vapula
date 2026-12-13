package server

import (
	"context"

	"vapula.dev/vapula/internal/store"
)

// threadRuns is each agent run of a thread, oldest first, as the job page
// lists them: a bead run again (a retry, or a step up to another agent)
// keeps one thread, and its runs are the ticket's stages (vap-ukce). The
// review and CI-repair rounds happen inside one run, so they are not runs
// of their own.
func threadRuns(st *store.Store, threadID string) []map[string]any {
	attempts, err := st.ListAttempts(context.Background(), threadID)
	if err != nil {
		return []map[string]any{}
	}
	out := make([]map[string]any, 0, len(attempts))
	for _, a := range attempts {
		out = append(out, map[string]any{
			"agent": a.Agent, "model": a.Model, "status": a.Status, "detail": a.Detail,
			"started_at": a.StartedAt, "finished_at": a.FinishedAt,
		})
	}
	return out
}
