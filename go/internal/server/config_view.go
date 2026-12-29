package server

import (
	"fmt"
	"net/http"
	"sort"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/scheduler"
)

// Sources an effective-configuration value can come from.
const (
	sourceDefault  = "default"
	sourceEnv      = "env"
	sourceConfig   = "config.json"
	sourceSettings = "agent settings"
	sourceFleet    = ".fleet.json"
	sourceDetected = "detected"
)

// ConfigValue is one line of the effective configuration: the value vapulad
// uses and where it came from. Secrets appear only as "set" or "not set".
type ConfigValue struct {
	Key    string `json:"key"`
	Value  string `json:"value"`
	Source string `json:"source"`
	Note   string `json:"note,omitempty"`
}

// RepoConfigView is what the pipeline will do in one repository.
type RepoConfigView struct {
	Repo string `json:"repo"`
	// Read is false when the repository's files could not be read; Reason
	// says why, and Values is then empty rather than filled with defaults.
	Read   bool          `json:"read"`
	Reason string        `json:"reason,omitempty"`
	Values []ConfigValue `json:"values,omitempty"`
}

// EffectiveConfig is the response of GET /api/v1/config/effective.
type EffectiveConfig struct {
	Service []ConfigValue   `json:"service"`
	Limits  []ConfigValue   `json:"limits"`
	Agents  []ConfigValue   `json:"agents"`
	Repo    *RepoConfigView `json:"repo,omitempty"`
}

// WithLimits hands the server the limits vapulad loaded, so the view shows
// what the running scheduler uses rather than re-reading config.json.
func WithLimits(l config.LoadedLimits) Option {
	return func(s *Server) {
		s.limits = &l
	}
}

func (s *Server) handleEffectiveConfig(w http.ResponseWriter, r *http.Request) {
	out := EffectiveConfig{
		Service: s.serviceConfigValues(),
		Limits:  s.limitValues(),
		Agents:  s.agentConfigValues(),
	}
	if repo := strings.TrimSpace(r.URL.Query().Get("repo")); repo != "" {
		view := s.repoConfigView(r, repo)
		out.Repo = &view
	}
	writeJSON(w, http.StatusOK, out)
}

// serviceConfigValues lists vapulad's settings from the environment. The
// keys are an allowlist: secret-bearing settings are reported only as set or
// not set, and the config is never marshalled whole.
func (s *Server) serviceConfigValues() []ConfigValue {
	c := s.cfg
	src := func(env string) string {
		if c.FromEnv[env] {
			return sourceEnv + " " + env
		}
		return sourceDefault
	}
	plain := func(key, env, value string) ConfigValue {
		return ConfigValue{Key: key, Value: value, Source: src(env)}
	}
	secret := func(key, env string, set bool) ConfigValue {
		v := "not set"
		if set {
			v = "set"
		}
		return ConfigValue{Key: key, Value: v, Source: src(env)}
	}
	return append([]ConfigValue{
		plain("listen_addr", "VAPULA_LISTEN_ADDR", c.ListenAddr),
		plain("public_url", "VAPULA_PUBLIC_URL", c.PublicURL),
		plain("forge_url", "VAPULA_FORGE_URL", c.ForgeURL),
		secret("forge_token", "VAPULA_FORGE_TOKEN_FILE", s.forgeToken != ""),
		secret("github_token", "GITHUB_TOKEN", s.githubToken != ""),
		plain("model_base_url", "VAPULA_MODEL_BASE_URL", c.ModelBaseURL),
		plain("model_id", "VAPULA_MODEL_ID", c.ModelID),
		secret("model_api_key", "VAPULA_MODEL_API_KEY", c.ModelAPIKey != ""),
		plain("worker_image", "VAPULA_WORKER_IMAGE", c.WorkerImage),
		plain("catalog_listen", "VAPULA_CATALOG_LISTEN", c.CatalogListen),
		plain("require_auth", "VAPULA_REQUIRE_AUTH", fmt.Sprint(c.RequireAuth)),
		{Key: "settings_file", Value: s.settings.Path(), Source: src("VAPULA_STATE_DIR"),
			Note: "the agent settings file vapulad reads (settings.json in the state directory); edit this one"},
	}, s.drillValue())
}

// drillValue is the frontier-out drill as vapulad applies it now: the
// providers settings fleet.drill_frontier_out makes out, or "off". A drill
// set in some other file than settings_file shows "off" here (vap-mglj).
func (s *Server) drillValue() ConfigValue {
	v := ConfigValue{Key: "drill_frontier_out", Value: "off", Source: sourceSettings,
		Note: "frontier providers treated as out of usage for a drill (docs/runbook.md)"}
	cfg, err := s.settings.Load()
	if err != nil {
		v.Value, v.Note = "unreadable", err.Error()
		return v
	}
	if len(cfg.Fleet.DrillFrontierOut) == 0 {
		v.Source = sourceDefault
		return v
	}
	statuses, _ := s.providerStatuses()
	var names []string
	for p := range drilledProviders(cfg, statuses) {
		names = append(names, p)
	}
	sort.Strings(names)
	v.Value = "on: " + strings.Join(names, ", ")
	return v
}

func (s *Server) limitValues() []ConfigValue {
	loaded := config.LoadedLimits{Limits: config.DefaultLimits()}
	if s.limits != nil {
		loaded = *s.limits
	}
	var out []ConfigValue
	for _, f := range config.LimitFields() {
		v := ConfigValue{Key: "limits." + f.Key, Value: formatLimit(f.Value(loaded.Limits)), Source: sourceDefault, Note: f.Description}
		if loaded.FromFile[f.Key] {
			v.Source = sourceConfig
		}
		out = append(out, v)
	}
	return out
}

func formatLimit(v any) string {
	if d, ok := v.(time.Duration); ok {
		return config.FormatDuration(d)
	}
	return fmt.Sprint(v)
}

// agentConfigValues lists, for each agent in the settings, the runtime it
// resolves to, how many of its jobs run at once and when its workers are
// stopped for idling.
func (s *Server) agentConfigValues() []ConfigValue {
	cfg, err := s.settings.Load()
	if err != nil {
		return []ConfigValue{{Key: "agents", Value: "unreadable", Source: sourceSettings, Note: err.Error()}}
	}
	slots := s.AgentSlots()
	idleDefault := config.DefaultLimits().IdleTimeout
	idleSource := sourceDefault
	if s.limits != nil {
		idleDefault = s.limits.Limits.IdleTimeout
		if s.limits.FromFile["idle_timeout"] {
			idleSource = sourceConfig
		}
	}
	agents := append([]AgentSettings(nil), cfg.Agents...)
	sort.Slice(agents, func(i, j int) bool { return agents[i].ID < agents[j].ID })
	var out []ConfigValue
	for _, a := range agents {
		if a.Archived || a.ID == "" {
			continue
		}
		p := "agents." + a.ID + "."
		eng := s.ResolveAgent(a.ID)
		rt, prov, model := harnesses.ResolveRuntime(eng, s.cfg.ModelID, true)
		out = append(out, ConfigValue{Key: p + "runtime", Value: rt + " / " + prov + " / " + model, Source: sourceSettings,
			Note: "runtime / provider / model after routing; a frontier agent without a broker grant runs locally"})
		slotSource := sourceSettings
		if a.MaxConcurrent <= 0 {
			slotSource = sourceDefault
		}
		out = append(out, ConfigValue{Key: p + "max_concurrent", Value: fmt.Sprint(slots[a.ID]), Source: slotSource})
		idle, src := harnesses.ResolveIdleTimeout(eng, idleDefault), idleSource
		if a.IdleMinutes != nil {
			src = sourceSettings
		}
		v := config.FormatDuration(idle)
		if idle == 0 {
			v = "never"
		}
		out = append(out, ConfigValue{Key: p + "idle_timeout", Value: v, Source: src})
	}
	return out
}

// repoConfigView reads the repository's .fleet.json and top-level names
// from the forge and reports the policy the pipeline derives from them.
func (s *Server) repoConfigView(r *http.Request, repo string) RepoConfigView {
	view := RepoConfigView{Repo: repo}
	target, err := adapters.ParseRepoTarget(repo, s.cfg.ForgeURL, s.forgeToken, s.githubToken)
	switch {
	case err != nil:
		view.Reason = err.Error()
		return view
	case target.IsGitHub:
		view.Reason = "GitHub repositories are not read by this view"
		return view
	case s.cfg.ForgeURL == "" || s.forge == nil:
		view.Reason = "forge URL not configured"
		return view
	}
	meta, err := s.forge.GetRepo(r.Context(), target.ForgeOwner(), target.Name)
	if err != nil {
		view.Reason = "read repository: " + err.Error()
		return view
	}
	info, err := fetchForgeRepoInfo(http.DefaultClient, s.cfg.ForgeURL, s.forgeToken, target.ForgeOwner()+"/"+target.Name, meta.DefaultBranch)
	if err != nil {
		view.Reason = "read files: " + err.Error()
		return view
	}
	view.Read = true
	view.Values = repoPolicyValues(meta.DefaultBranch, info)
	return view
}

func repoPolicyValues(branch string, info forgeRepoInfo) []ConfigValue {
	p := scheduler.ReadRepoPolicy(info.fleet, func(name string) bool { return info.roots[name] })
	fleetSrc := func(set bool) string {
		if set {
			return sourceFleet
		}
		return sourceDefault
	}
	out := []ConfigValue{{Key: "default_branch", Value: branch, Source: "forge"}}
	if info.fleet == nil {
		out = append(out, ConfigValue{Key: ".fleet.json", Value: "absent", Source: "forge"})
	} else if p.Invalid {
		out = append(out, ConfigValue{Key: ".fleet.json", Value: "not valid JSON", Source: sourceFleet, Note: "the pipeline ignores it"})
	}
	verify := ConfigValue{Key: "verify_command", Value: "none", Source: sourceDefault, Note: "no verify command: the work is not tested before its PR"}
	if p.VerifyCommand != nil {
		verify = ConfigValue{Key: "verify_command", Value: strings.Join(p.VerifyCommand, " "), Source: p.VerifySource}
		if strings.HasPrefix(p.VerifySource, "detected") {
			verify.Source, verify.Note = sourceDetected, strings.TrimPrefix(p.VerifySource, "detected: ")
		}
		if p.VerifySource == sourceFleet {
			verify.Value = p.VerifyCommand[2]
		}
	}
	out = append(out, verify)
	if agent := fleetTierAgent(info.fleet); agent != "" {
		out = append(out, ConfigValue{Key: "tier", Value: agent, Source: sourceFleet, Note: "the agent beads marked only fleet go to"})
	}
	if ladder := fleetLadder(info.fleet); len(ladder) > 0 {
		out = append(out, ConfigValue{Key: "ladder", Value: strings.Join(ladder, ", "), Source: sourceFleet, Note: "the agents a bead that keeps failing moves up through"})
	}
	if p.IntegrationBranch != "" {
		out = append(out, ConfigValue{Key: "integration_branch", Value: p.IntegrationBranch, Source: sourceFleet, Note: "jobs start from it and their PRs target it"})
	}
	if p.TryCommand != "" {
		out = append(out, ConfigValue{Key: "try_command", Value: p.TryCommand, Source: sourceFleet, Note: "how the worker starts the program to try its change"})
	}
	ga := p.GitAuthority
	for _, kv := range [][2]string{{"commit", ga.Commit}, {"push_branch", ga.PushBranch}, {"push_main", ga.PushMain}, {"merge", ga.Merge}, {"default_branch", ga.DefaultBranch}} {
		if kv[1] != "" {
			out = append(out, ConfigValue{Key: "git_authority." + kv[0], Value: kv[1], Source: sourceFleet})
		}
	}
	merge := "no: the PR waits for the owner"
	if p.AutoMerge {
		merge = "yes, once CI is green"
	}
	out = append(out, ConfigValue{Key: "auto_merge", Value: merge, Source: fleetSrc(ga.Merge != ""), Note: "from git_authority.merge"})
	switch {
	case p.SmokeCheckError != "":
		out = append(out, ConfigValue{Key: "smoke_check", Value: "refused", Source: sourceFleet, Note: p.SmokeCheckError})
	case p.SmokeCheck != nil:
		out = append(out, ConfigValue{Key: "smoke_check", Value: p.SmokeCheck.URL, Source: sourceFleet})
	}
	if info.database != "" {
		out = append(out, ConfigValue{Key: "beads.database", Value: info.database, Source: sourceFleet})
	}
	return out
}
