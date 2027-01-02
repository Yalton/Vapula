package scheduler

import (
	"log"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// resolveFor is the engine of agentID for item's job: a marked or basic job
// may use a provider the usage lines leave out for background work.
func (g GitPipelineExecutor) resolveFor(item *store.WorkItem, agentID string) harnesses.AgentEngine {
	if mark := store.UsageMark(item.PayloadJSON); mark != "" && g.ResolveMarked != nil {
		return g.ResolveMarked(agentID, mark)
	}
	return g.ResolveAgent(agentID)
}

// logOwnerAsked records the start of a job the owner asked for, with its
// reason, as the usage guard does for the starts it is asked about.
func logOwnerAsked(item *store.WorkItem, provider string) {
	if reason := store.OwnerAskedReason(item.PayloadJSON); reason != "" {
		log.Printf("usage guard: owner-asked start: reason=%q provider=%s job=%s agent=%s",
			reason, provider, item.ExternalID, item.AgentID)
	}
}
