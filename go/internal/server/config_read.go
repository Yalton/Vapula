package server

// Reading config.json (vap-b9dfp). A file vapulad cannot read fully must
// never leave it more open than a good one: at start every request that
// needs a login is refused, and later reads keep the settings in use.

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"strings"

	"vapula.dev/vapula/internal/scheduler"
)

// ConfigProblems is what was wrong with config.json and the file beside it.
// No message holds a value from either file.
type ConfigProblems struct {
	// File means config.json cannot be trusted at all.
	File error
	// Policy means api-clients.json was refused, so no API token is accepted.
	Policy error
	// Unknown names a key vapulad does not know. Outside api_clients it is
	// ignored, so it is reported and nothing is refused for it.
	Unknown error
	// Missing is no config.json at all, which is not a mistake.
	Missing bool
}

func (p ConfigProblems) list() []error {
	var out []error
	for _, err := range []error{p.File, p.Policy, p.Unknown} {
		if err != nil {
			out = append(out, err)
		}
	}
	return out
}

// retiredConfigKeys are keys the Python controller read and vapulad does
// not. Installs still carry them, so they are not mistakes. The path "[]"
// stands for every entry of a list.
var retiredConfigKeys = map[string][]string{
	"": {"contacts", "max_direct_workers", "team", "public_url", "new_repo_org", "mcp_origins", "limits"},
	"api_clients.[]": {"callback_hosts", "callback_secret", "may_merge_review", "may_pass_usage_gate",
		"may_report_outcomes", "may_submit_goal_jobs", "may_require_exclusive",
		"max_compute_runs", "max_compute_cores", "max_compute_runs_per_hour"},
	"coordination":               {"heartbeat_seconds", "lease_seconds"},
	"coordination.principals.[]": {"contacts"},
	"compute":                    {"exclusive_hold_seconds", "high_pressure", "reference_archive_budget_bytes"},
	"compute.runners.[]":         {"high_pressure"},
	"orchestrator":               {"digest_interval_seconds"},
}

func dropRetired(node any, path []string, keys []string) {
	if len(path) == 0 {
		if m, ok := node.(map[string]any); ok {
			for _, k := range keys {
				delete(m, k)
			}
		}
		return
	}
	switch n := node.(type) {
	case map[string]any:
		dropRetired(n[path[0]], path[1:], keys)
	case []any:
		if path[0] == "[]" {
			for _, item := range n {
				dropRetired(item, path[1:], keys)
			}
		}
	}
}

// strictDecode refuses a key the target has no field for.
func strictDecode(doc any, target any) error {
	raw, err := json.Marshal(doc)
	if err != nil {
		return err
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	return dec.Decode(target)
}

// configMistake words a decode error without the value that caused it.
func configMistake(err error) error {
	var wrong *json.UnmarshalTypeError
	var syntax *json.SyntaxError
	switch {
	case errors.As(err, &wrong):
		got, _, _ := strings.Cut(wrong.Value, " ")
		return fmt.Errorf("key %q cannot be a %s", wrong.Field, got)
	case errors.As(err, &syntax):
		return fmt.Errorf("not valid JSON at byte %d", syntax.Offset)
	}
	return errors.New(strings.TrimPrefix(err.Error(), "json: "))
}

// parseVapulaConfig reads config.json's bytes. err means the file cannot be
// trusted; cfg then holds what did decode. unknown is a key elsewhere that
// vapulad ignores. Keys of an api_clients entry are strict: a misspelled
// may_submit_jobs or max_open_jobs would widen what the token may do.
func parseVapulaConfig(raw []byte) (cfg VapulaConfig, unknown, err error) {
	if e := json.Unmarshal(raw, &cfg); e != nil {
		return cfg, nil, configMistake(e)
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var doc map[string]any
	if e := dec.Decode(&doc); e != nil {
		return cfg, nil, configMistake(e)
	}
	for path, keys := range retiredConfigKeys {
		var parts []string
		if path != "" {
			parts = strings.Split(path, ".")
		}
		dropRetired(doc, parts, keys)
	}
	clients, _ := doc["api_clients"].([]any)
	for i, entry := range clients {
		if e := strictDecode(entry, &VapulaAPIClient{}); e != nil {
			return cfg, nil, fmt.Errorf("api_clients entry %d: %w", i+1, configMistake(e))
		}
	}
	seen := map[string]bool{}
	for i, c := range cfg.APIClients {
		if strings.TrimSpace(c.Name) == "" || seen[c.Name] {
			return cfg, nil, fmt.Errorf("api_clients entry %d: every entry needs its own name", i+1)
		}
		seen[c.Name] = true
	}
	if e := strictDecode(doc, &VapulaConfig{}); e != nil {
		unknown = configMistake(e)
	}
	return cfg, unknown, nil
}

// ReadVapulaConfig reads ~/.config/vapula/config.json (or path) and the
// api-clients.json beside it. A missing config.json is not a mistake.
func ReadVapulaConfig(path string) (VapulaConfig, ConfigProblems) {
	var problems ConfigProblems
	if path == "" {
		home, err := os.UserHomeDir()
		if err != nil {
			problems.File = fmt.Errorf("config.json: %w", err)
			return VapulaConfig{}, problems
		}
		path = filepath.Join(home, ".config", "vapula", "config.json")
	}
	raw, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		problems.Missing = true
		return VapulaConfig{}, problems
	}
	if err != nil {
		problems.File = err
		return VapulaConfig{}, problems
	}
	cfg, unknown, err := parseVapulaConfig(raw)
	if unknown != nil {
		problems.Unknown = fmt.Errorf("%s: %w; it is ignored", path, unknown)
	}
	if err != nil {
		problems.File = fmt.Errorf("%s: %w", path, err)
		return cfg, problems
	}
	problems.Policy = loadAPIClientPolicy(filepath.Dir(path), &cfg)
	return cfg, problems
}

// LoadVapulaConfig is ReadVapulaConfig for a caller that only needs to know
// whether there is a config.json it can use.
func LoadVapulaConfig(path string) (VapulaConfig, bool) {
	cfg, problems := ReadVapulaConfig(path)
	if problems.Missing || problems.File != nil {
		return VapulaConfig{}, false
	}
	return cfg, true
}

// withoutAccess is what is kept of a file that cannot be trusted: nothing
// that lets anyone in, and the rest so the fault can still be filed.
func withoutAccess(cfg VapulaConfig) VapulaConfig {
	cfg.PasswordScrypt, cfg.APIClients = "", nil
	cfg.Coordination, cfg.Compute = CoordPrincipalsCfg{}, VapulaComputeConfig{}
	return cfg
}

// refuseUnreadableConfig answers a request that needs a login while there
// have been no good settings since start.
func (s *Server) refuseUnreadableConfig(w http.ResponseWriter, r *http.Request) bool {
	if s.configProblems.File == nil {
		return false
	}
	writeError(w, r, http.StatusServiceUnavailable,
		"config.json on the vapulad host has a mistake; see the vapulad log", "", nil)
	return true
}

// rereadConfig is config.json as it is on disk now, or the settings in use
// when it cannot be read fully.
func (s *Server) rereadConfig(ctx context.Context) VapulaConfig {
	cfg, problems := ReadVapulaConfig("")
	s.reportConfigProblems(ctx, problems)
	if problems.Missing || problems.File != nil || problems.Policy != nil {
		return s.vapulaCfg
	}
	return cfg
}

// ReportConfigFault files what was wrong with config.json at start.
func (s *Server) ReportConfigFault(ctx context.Context) {
	s.reportConfigProblems(ctx, s.configProblems)
}

// reportConfigProblems logs and files each mistake once per start.
func (s *Server) reportConfigProblems(ctx context.Context, problems ConfigProblems) {
	s.configFaultMu.Lock()
	defer s.configFaultMu.Unlock()
	for _, problem := range problems.list() {
		msg := problem.Error()
		if s.configFaultSaid[msg] {
			continue
		}
		if s.configFaultSaid == nil {
			s.configFaultSaid = map[string]bool{}
		}
		s.configFaultSaid[msg] = true
		log.Printf("vapula: %s", msg)
		if err := s.FileAgentFault(ctx, scheduler.AgentFault{
			Phase: "config_mistake", Title: "Vapula's config.json has a mistake", Detail: msg,
		}); err != nil {
			log.Printf("vapula: could not file the config.json fault: %v", err)
		}
	}
}
