package scheduler

import (
	"strings"

	"vapula.dev/vapula/internal/store"
)

// PhaseHandsOn is a job the fleet does not start because its bead is
// labelled for a session with hands on a host or a credential (vap-9m7t).
// Such a label pins the bead to an agent the fleet does not have, so the job
// used to start on a worker with no credentials and fail after a long run
// (homelab-zc62, homelab-yvji). Intake now leaves these beads out; a job
// queued before that is held here and its bead released for that session.
const PhaseHandsOn = "hands_on"

// handsOnAgent is the agent id the hands-on label pins a bead to
// ("agent:hands-on" pins "hands-on"), or "" when the label names no agent.
func (s *Scheduler) handsOnAgent() string {
	agent, ok := strings.CutPrefix(s.preflightLabel(), "agent:")
	if !ok {
		return ""
	}
	return strings.TrimSpace(agent)
}

// handsOnHold is the outcome of a job pinned to the hands-on agent, which
// the fleet does not run; held is false for any other job.
func (s *Scheduler) handsOnHold(item *store.WorkItem) (ExecutionOutcome, bool) {
	agent := s.handsOnAgent()
	if agent == "" || !strings.EqualFold(strings.TrimSpace(item.AgentID), agent) {
		return ExecutionOutcome{}, false
	}
	return ExecutionOutcome{FinalState: store.WorkStateHeld, Phase: PhaseHandsOn,
		ErrorDetail: "The fleet did not start this job: its bead is labelled " + s.preflightLabel() +
			", work for a session that has access to the host or account it names. The bead is left open for that session."}, true
}
