package server

import (
	"context"
	"strings"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// The usage gate is checked when a job is claimed (UsageHolds). A long job
// that starts just under its provider's five-hour line used to run on until
// the provider refused it, spending the rest of the window (vap-lgmp: a Nova
// job on Codex on 2026-12-28 ran from under the gate to 100%). The
// scheduler now asks UsageHandover while the agent runs; once the answer is
// not "", the agent is stopped at its next tool-call boundary, its work is
// saved (keepWork), and the job goes to the next provider. The weekly line
// and a missing reading only keep jobs from starting (vap-3m4zc).

// UsageHandover is why the running job item, whose agent runs on provider,
// should hand over to another provider now, or "" when it keeps running:
// the provider is at or over its five-hour line, the job is not allowed past
// the gate (marked, basic, its thread's past_usage_gate, else its agent's),
// and another provider would take the job. Nothing hands over for a local
// run, or for a provider without a fresh five-hour reading.
func (s *Server) UsageHandover(ctx context.Context, item *store.WorkItem, provider string) string {
	provider = strings.TrimSpace(provider)
	if item == nil || provider == "" || provider == "local" {
		return ""
	}
	cfg, err := s.settings.Load()
	if err != nil {
		return ""
	}
	var agent *AgentSettings
	for i := range cfg.Agents {
		if a := &cfg.Agents[i]; (a.ID == item.AgentID || a.Handle == item.AgentID) && !a.Archived {
			agent = a
			break
		}
	}
	if agent == nil {
		return ""
	}
	lines := s.usageLines()
	over := lines[provider]
	if over.fiveHour == "" {
		return ""
	}
	hold := store.UsageHold{Reason: over.fiveHour, MarkedReason: over.fiveHour,
		AtLimit: over.fiveHourFull, PastGate: agent.PastUsageGate}
	mark := store.UsageMark(item.PayloadJSON)
	if (store.UsageHolds{agent.ID: hold}).ReasonFor(agent.ID, s.store.WorkItemPastGate(ctx, item), mark) == "" {
		return ""
	}
	statuses, err := s.providerStatuses()
	if err != nil {
		statuses = nil
	}
	localOK := s.store.WorkItemSafeForLocal(ctx, item)
	if picksProvider(agent.Engine) {
		if !otherProviderLeft(agent.Engine.Models, provider, statuses, lines.heldFor(mark)) &&
			(!localOK || strings.TrimSpace(agent.Engine.FallbackModel) == "") {
			return ""
		}
	} else if next := s.FallbackAgent(agent.ID, localOK); next == "" || next == agent.ID {
		return ""
	}
	return over.fiveHour
}

// otherProviderLeft reports whether models names a provider other than
// provider that has room.
func otherProviderLeft(models map[string]string, provider string, statuses map[string]harnesses.BrokerProviderStatus, lines usageLines) bool {
	for p, m := range models {
		if p != provider && strings.TrimSpace(m) != "" && !providerOut(statuses, lines, p) {
			return true
		}
	}
	return false
}
