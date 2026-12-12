package server

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"time"

	"vapula.dev/vapula/internal/bench"
	"vapula.dev/vapula/internal/scheduler"
	"vapula.dev/vapula/internal/store"
)

// benchPriority queues benchmark tasks behind all real work (lower runs
// first), so a benchmark only takes a slot no bead or job is waiting for.
const benchPriority = 9

func (s *Server) registerBenchRoutes() {
	s.mux.Handle("GET /api/v1/bench/suites", s.requireAuth(http.HandlerFunc(s.handleBenchSuites)))
	s.mux.Handle("POST /api/v1/bench/runs", s.requireAuth(http.HandlerFunc(s.handleBenchStart)))
	s.mux.Handle("GET /api/v1/bench/runs", s.requireAuth(http.HandlerFunc(s.handleBenchResults)))
}

func (s *Server) handleBenchSuites(w http.ResponseWriter, r *http.Request) {
	names, err := bench.SuiteNames(bench.Suites, ".")
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	suites := []map[string]any{}
	for _, n := range names {
		su, tasks, err := bench.LoadSuite(bench.Suites, n)
		entry := map[string]any{"name": n, "description": su.Description, "tasks": len(tasks), "configurations": su.Configurations}
		if err != nil {
			entry["invalid"] = err.Error()
		}
		suites = append(suites, entry)
	}
	writeJSON(w, http.StatusOK, map[string]any{"suites": suites})
}

// handleBenchStart queues every task of a suite for one configuration.
// Configurations that spend money (hosted Claude or Codex) need
// "allow_paid": true.
func (s *Server) handleBenchStart(w http.ResponseWriter, r *http.Request) {
	var req struct {
		Suite         string `json:"suite"`
		Configuration string `json:"configuration"`
		AllowPaid     bool   `json:"allow_paid"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeError(w, r, http.StatusBadRequest, "body must be JSON {suite, configuration}", "", nil)
		return
	}
	su, tasks, err := bench.LoadSuite(bench.Suites, req.Suite)
	if err != nil {
		writeError(w, r, http.StatusBadRequest, "suite "+req.Suite+": "+err.Error(), "suite", nil)
		return
	}
	var cfg *bench.Configuration
	for i := range su.Configurations {
		if su.Configurations[i].Name == req.Configuration {
			cfg = &su.Configurations[i]
		}
	}
	if cfg == nil {
		writeError(w, r, http.StatusBadRequest, "suite "+su.Name+" has no configuration "+req.Configuration, "configuration", nil)
		return
	}
	if cfg.Model != "" {
		writeError(w, r, http.StatusBadRequest, "configuration "+cfg.Name+" sets a model; model overrides are not applied yet, so the run would not measure that model", "configuration", nil)
		return
	}
	if s.benchConfigPaid(*cfg) && !req.AllowPaid {
		writeError(w, r, http.StatusForbidden, "configuration "+cfg.Name+" runs a paid model; it needs the owner's OK and \"allow_paid\": true", "allow_paid", nil)
		return
	}
	runID := newBenchRunID()
	now := time.Now()
	rows := make([]store.BenchResult, 0, len(tasks))
	for _, t := range tasks {
		rows = append(rows, store.BenchResult{RunID: runID, TaskID: t.ID, Suite: su.Name, Configuration: cfg.Name,
			Agent: cfg.Agent, Release: releaseID()})
	}
	if err := s.store.AddBenchResults(r.Context(), rows, now); err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	for _, t := range tasks {
		payload, err := scheduler.BenchPayload(scheduler.BenchJob{RunID: runID, Suite: su.Name, Configuration: cfg.Name, Task: t})
		if err == nil {
			ext := "bench-" + runID + "-" + t.ID
			err = s.store.EnqueueWorkItem(r.Context(), store.WorkItem{
				ID: "bench:" + runID + ":" + t.ID, SourceKind: scheduler.SourceKindBench, Repo: t.Repo, ExternalID: ext,
				AgentID: cfg.Agent, Priority: benchPriority, PayloadJSON: payload, LockKeys: []string{"bench:" + ext},
			}, now)
		}
		if err != nil {
			writeError(w, r, http.StatusInternalServerError, "queue task "+t.ID+": "+err.Error(), "", nil)
			return
		}
	}
	writeJSON(w, http.StatusAccepted, map[string]any{"run_id": runID, "suite": su.Name, "configuration": cfg.Name, "tasks": len(tasks)})
}

// handleBenchResults lists results, newest run first, with a pass count per
// run; ?run=ID narrows it to one run.
func (s *Server) handleBenchResults(w http.ResponseWriter, r *http.Request) {
	rows, err := s.store.BenchResults(r.Context(), r.URL.Query().Get("run"), 0)
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	type summary struct {
		RunID         string `json:"run_id"`
		Suite         string `json:"suite"`
		Configuration string `json:"configuration"`
		Release       string `json:"release"`
		Tasks         int    `json:"tasks"`
		Passed        int    `json:"passed"`
		Failed        int    `json:"failed"`
		Errors        int    `json:"errors"`
		Queued        int    `json:"queued"`
		Seconds       int64  `json:"seconds"`
	}
	var order []string
	runs := map[string]*summary{}
	for _, row := range rows {
		sm := runs[row.RunID]
		if sm == nil {
			sm = &summary{RunID: row.RunID, Suite: row.Suite, Configuration: row.Configuration, Release: row.Release}
			runs[row.RunID] = sm
			order = append(order, row.RunID)
		}
		sm.Tasks++
		switch row.Outcome {
		case store.BenchPassed:
			sm.Passed++
		case store.BenchFailed:
			sm.Failed++
		case store.BenchError:
			sm.Errors++
		default:
			sm.Queued++
		}
		if row.StartedAt > 0 && row.EndedAt >= row.StartedAt {
			sm.Seconds += row.EndedAt - row.StartedAt
		}
	}
	list := make([]*summary, 0, len(order))
	for _, id := range order {
		list = append(list, runs[id])
	}
	if rows == nil {
		rows = []store.BenchResult{}
	}
	writeJSON(w, http.StatusOK, map[string]any{"runs": list, "results": rows})
}

// benchConfigPaid reports whether a configuration spends money: marked paid,
// or its agent runs a hosted Claude or Codex model.
func (s *Server) benchConfigPaid(c bench.Configuration) bool {
	if c.Paid {
		return true
	}
	eng := s.ResolveAgent(c.Agent)
	for _, v := range []string{eng.Provider, eng.Runtime} {
		switch strings.ToLower(v) {
		case "claude", "codex":
			return true
		}
	}
	return false
}

func newBenchRunID() string {
	b := make([]byte, 4)
	_, _ = rand.Read(b)
	return time.Now().UTC().Format("20060102-150405") + "-" + hex.EncodeToString(b)
}

// releaseID names the running vapulad: its release directory
// (…/releases/<id>/…), else the binary's path.
func releaseID() string {
	exe, err := os.Executable()
	if err != nil {
		return ""
	}
	parts := strings.Split(filepath.ToSlash(exe), "/")
	for i := len(parts) - 2; i >= 0; i-- {
		if parts[i] == "releases" {
			return parts[i+1]
		}
	}
	return exe
}
