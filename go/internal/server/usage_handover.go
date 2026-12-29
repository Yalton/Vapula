package server

import (
	"context"
	"strings"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// The usage gate is checked when a job is claimed (UsageHolds). A long job
// that starts just under fleet.usage_threshold used to run on until its
// provider refused it, spending the rest of the window (vap-lgmp: a Nova
// job on Codex on 2026-12-28 ran from under the gate to 100%). The
// scheduler now asks UsageHandover while the agent runs; once the answer is
// not "", the agent is stopped at its next tool-call boundary, its work is
// saved (keepWork), and the job goes to the next provider.

// UsageHandover is why the running job item, whose agent runs on provider,
// should hand over to another provider now, or "" when it keeps running.
// It answers as the claim would: the provider is at or over the threshold
// on a measured window, the job is not allowed past the gate (its thread's
// past_usage_gate, else its agent's), and another provider would take the
// job. Nothing hands over when the broker or settings cannot be read, for a
// local run, or for a provider that reports no usage.
func (s *Server) UsageHandover(ctx context.Context, item *store.WorkItem, provider string) string {
	provider = strings.TrimSpace(provider)
	if item == nil || provider == "" || provider == "local" {
		return ""
	}
	cfg, err := s.settings.Load()
	if err != nil || cfg.Fleet.UsageThreshold <= 0 {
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
	statuses, err := s.providerStatuses()
	if err != nil {
		return ""
	}
	hold, over := usageHold(statuses[provider], provider, cfg.Fleet.UsageThreshold)
	if !over {
		return ""
	}
	hold.PastGate = agent.PastUsageGate
	if (store.UsageHolds{agent.ID: hold}).ReasonFor(agent.ID, s.store.WorkItemPastGate(ctx, item)) == "" {
		return ""
	}
	localOK := s.store.WorkItemSafeForLocal(ctx, item)
	if picksProvider(agent.Engine) {
		if !otherProviderLeft(agent.Engine.Models, provider, statuses, cfg.Fleet.UsageThreshold) &&
			(!localOK || strings.TrimSpace(agent.Engine.FallbackModel) == "") {
			return ""
		}
	} else if next := s.FallbackAgent(agent.ID, localOK); next == "" || next == agent.ID {
		return ""
	}
	return strings.TrimPrefix(hold.Reason, "waiting for "+provider+" usage: ")
}

// otherProviderLeft reports whether models names a provider other than
// provider that is under threshold.
func otherProviderLeft(models map[string]string, provider string, statuses map[string]harnesses.BrokerProviderStatus, threshold float64) bool {
	for p, m := range models {
		if p != provider && strings.TrimSpace(m) != "" && !overUsage(statuses, p, threshold) {
			return true
		}
	}
	return false
}
