package server

import (
	"fmt"
	"regexp"
	"slices"
	"strings"

	"vapula.dev/vapula/internal/broker"
	"vapula.dev/vapula/internal/harnesses"
)

// The checks a settings save makes before it is written, ported from the
// retired Python controller's _prepared and model_warnings (vap-wfac).

var agentHandle = regexp.MustCompile(`^[a-z0-9_]{1,24}$`)

// claudeAliases are the names the claude CLI turns into a full model id
// before the broker sees the request.
var claudeAliases = []string{"opus", "sonnet", "haiku"}

// settingsError is a save the server refuses, with the field it names.
type settingsError struct{ message, field string }

func (e *settingsError) Error() string { return e.message }

// prepareAgents gives each new agent an id from its handle and keeps every
// stored agent's id and picture. Pictures change only through the avatar
// upload, ids never change, and an agent leaves only by DELETE, so a stale or
// hand-made PUT cannot orphan threads or borrow another agent's picture.
func prepareAgents(next, current FleetSettings) (FleetSettings, *settingsError) {
	stored := map[string]AgentSettings{}
	taken := map[string]bool{}
	for _, a := range current.Agents {
		stored[a.ID] = a
		taken[a.ID] = true
	}
	seen := map[string]bool{}
	agents := make([]AgentSettings, 0, len(next.Agents))
	for i, a := range next.Agents {
		a.Name = strings.TrimSpace(a.Name)
		if a.ID == "" {
			if !agentHandle.MatchString(a.Handle) {
				return next, &settingsError{"handle must be 1-24 of a-z, 0-9 and _", fmt.Sprintf("agents.%d.handle", i)}
			}
			a.ID = newAgentID(a.Handle, taken)
			taken[a.ID] = true
			a.Avatar = ""
		} else {
			old, ok := stored[a.ID]
			if !ok {
				return next, &settingsError{"unknown agent; ids never change", fmt.Sprintf("agents.%d.id", i)}
			}
			a.Avatar = old.Avatar
		}
		seen[a.ID] = true
		agents = append(agents, a)
	}
	for _, a := range current.Agents {
		if !seen[a.ID] {
			return next, &settingsError{a.Name + " is missing; archive or delete it instead", "agents"}
		}
	}
	next.Agents = agents
	return next, nil
}

// agentEngines are the runtime and provider pairs an agent can run on.
var agentEngines = map[[2]string]bool{
	{"opencode", "local"}: true, {"opencode", "codex"}: true, {"claude-code", "claude"}: true,
	{"antigravity", "antigravity"}: true, {"auto", "frontier"}: true,
}

// validateAgents refuses a roster the fleet could not run, naming the first
// bad field the way the Python controller did, so the page shows the error
// beside it.
func validateAgents(cfg FleetSettings) *settingsError {
	if len(cfg.Agents) == 0 {
		return nil // a fleet-only save on an install with no roster yet
	}
	handles, tickets := map[string]string{}, map[string]string{}
	direct := false
	for i, a := range cfg.Agents {
		at := func(key string) string { return fmt.Sprintf("agents.%d.%s", i, key) }
		if a.Name == "" || len([]rune(a.Name)) > 40 {
			return &settingsError{"name must be 1-40 printable characters without surrounding spaces", at("name")}
		}
		if !agentHandle.MatchString(a.Handle) {
			return &settingsError{"handle must be 1-24 of a-z, 0-9 and _", at("handle")}
		}
		if !agentEngines[[2]string{a.Engine.Runtime, a.Engine.Provider}] {
			return &settingsError{fmt.Sprintf("unsupported engine %q + %q", a.Engine.Runtime, a.Engine.Provider), at("engine")}
		}
		modes := map[string]bool{}
		for _, m := range a.Modes {
			if (m != "direct" && m != "tickets") || modes[m] {
				modes = nil
				break
			}
			modes[m] = true
		}
		if len(modes) == 0 {
			return &settingsError{"modes must be a non-empty subset of direct, tickets", at("modes")}
		}
		if a.MaxConcurrent < 0 || a.MaxConcurrent > 16 {
			return &settingsError{"must be an integer 1-16", at("max_concurrent")}
		}
		if a.Archived {
			continue
		}
		if other, ok := handles[a.Handle]; ok {
			return &settingsError{fmt.Sprintf("@%s is taken by %s", a.Handle, other), at("handle")}
		}
		handles[a.Handle] = a.Name
		if modes["tickets"] {
			if other, ok := tickets[a.Engine.Provider]; ok {
				return &settingsError{fmt.Sprintf("%s already takes %s tickets", other, a.Engine.Provider), at("modes")}
			}
			tickets[a.Engine.Provider] = a.Name
		}
		direct = direct || modes["direct"]
	}
	if !direct {
		return &settingsError{"at least one active agent must take direct tasks", "agents.0.modes"}
	}
	return nil
}

// defaultMaxConcurrent is how many jobs an agent with no limit set runs at
// once: one on the local model server, four on a frontier provider.
func defaultMaxConcurrent(provider string) int {
	if provider == "local" || provider == "" {
		return 1
	}
	return 4
}

// newAgentID is a new agent's permanent id, from its handle: "big_forge"
// becomes "big-forge", then "big-forge-2", "big-forge-3" on a collision.
func newAgentID(handle string, taken map[string]bool) string {
	base := strings.ReplaceAll(handle, "_", "-")
	if base == "" || base[0] < 'a' || base[0] > 'z' {
		base = "a-" + base
	}
	if len(base) > 29 {
		base = base[:29]
	}
	for n := 1; ; n++ {
		suffix := ""
		if n > 1 {
			suffix = fmt.Sprintf("-%d", n)
		}
		stem := base
		if len(stem) > 32-len(suffix) {
			stem = stem[:32-len(suffix)]
		}
		if candidate := stem + suffix; !taken[candidate] {
			return candidate
		}
	}
}

// modelWarnings lists each Claude or Codex model an active agent names that
// the credential broker would refuse at run time. They are advice only: the
// broker is deployed on its own, so a save is never refused for one.
func modelWarnings(cfg FleetSettings) []map[string]string {
	found := []map[string]string{}
	for i, a := range cfg.Agents {
		if a.Archived {
			continue
		}
		for _, provider := range []string{"claude", "codex"} {
			var model, field string
			switch {
			case a.Engine.Runtime == "auto":
				model, field = a.Engine.Models[provider], fmt.Sprintf("agents.%d.engine.models.%s", i, provider)
			case a.Engine.Provider == provider:
				model, field = a.Engine.Model, fmt.Sprintf("agents.%d.engine.model", i)
			default:
				continue
			}
			if model == "" || broker.ModelAllowed(provider, model) ||
				(provider == "claude" && slices.Contains(claudeAliases, model)) {
				continue
			}
			allowed := make([]string, 0, 4)
			for _, p := range broker.ModelPrefixes(provider) {
				allowed = append(allowed, p+"*")
			}
			found = append(found, map[string]string{"field": field, "message": fmt.Sprintf(
				"%s: the credential broker only allows %s models matching %s; %q would be refused",
				a.Name, provider, strings.Join(allowed, ", "), model)})
		}
	}
	return found
}

// withClaudeAliases puts "Latest Opus (now Claude Opus 5.5)" and the like ahead
// of the broker's Claude models, one for each alias whose family the broker
// lists, so an agent set to an alias shows it picked rather than as Other.
func withClaudeAliases(models []harnesses.ModelInfo) []harnesses.ModelInfo {
	if len(models) == 0 {
		return models
	}
	out := make([]harnesses.ModelInfo, 0, len(models)+len(claudeAliases))
	for _, alias := range claudeAliases {
		for _, m := range models {
			if strings.HasPrefix(m.ID, "claude-"+alias+"-") {
				out = append(out, harnesses.ModelInfo{ID: alias,
					Name: "Latest " + strings.ToUpper(alias[:1]) + alias[1:] + " (now " + m.Name + ")"})
				break
			}
		}
	}
	return append(out, models...)
}
