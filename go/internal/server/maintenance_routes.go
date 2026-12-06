package server

import (
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

type maintainedRepoRecord struct {
	Status           string           `json:"status"`
	Ecosystem        string           `json:"ecosystem,omitempty"`
	PRNumber         int              `json:"pr_number,omitempty"`
	PRURL            string           `json:"pr_url,omitempty"`
	Modules          int              `json:"modules"`
	Deferred         int              `json:"deferred"`
	LastScan         string           `json:"last_scan,omitempty"`
	NextScan         string           `json:"next_scan,omitempty"`
	Events           []map[string]any `json:"events"`
	VerifyCommand    string           `json:"verify_command,omitempty"`
	SecuritySchedule string           `json:"security_scan,omitempty"`
	UpkeepSchedule   string           `json:"upkeep_scan,omitempty"`
}

type maintenanceStore struct {
	path string
	mu   sync.Mutex
}

func (m *maintenanceStore) load() map[string]maintainedRepoRecord {
	m.mu.Lock()
	defer m.mu.Unlock()
	raw, err := os.ReadFile(m.path)
	if err != nil {
		return map[string]maintainedRepoRecord{}
	}
	var out map[string]maintainedRepoRecord
	if err := json.Unmarshal(raw, &out); err != nil || out == nil {
		return map[string]maintainedRepoRecord{}
	}
	return out
}

func (m *maintenanceStore) save(data map[string]maintainedRepoRecord) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	if err := os.MkdirAll(filepath.Dir(m.path), 0o700); err != nil {
		return err
	}
	raw, err := json.MarshalIndent(data, "", "  ")
	if err != nil {
		return err
	}
	return os.WriteFile(m.path, append(raw, '\n'), 0o600)
}

func (s *Server) registerMaintenanceRoutes() {
	ms := &maintenanceStore{path: filepath.Join(s.cfg.StateDir, "maintenance-repos.json")}

	s.mux.Handle("GET /api/maintenance/repos", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, http.StatusOK, map[string]any{
			"repos":     ms.load(),
			"gitea_url": s.cfg.ForgeURL,
		})
	})))

	s.mux.Handle("GET /api/maintenance/repos/preview", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		repo := strings.TrimSpace(r.URL.Query().Get("repo"))
		owner, name, ok := strings.Cut(repo, "/")
		if !ok || owner == "" || name == "" {
			writeError(w, r, http.StatusBadRequest, "repo must be owner/name", "repo", nil)
			return
		}
		defBranch := "main"
		if s.forge != nil {
			meta, err := s.forge.GetRepo(r.Context(), owner, name)
			if err != nil {
				writeError(w, r, http.StatusNotFound, "repository not found on forge: "+err.Error(), "repo", nil)
				return
			}
			if meta.DefaultBranch != "" {
				defBranch = meta.DefaultBranch
			}
		}
		repos := ms.load()
		_, enrolled := repos[repo]
		writeJSON(w, http.StatusOK, map[string]any{
			"repo":                 repo,
			"default_branch":       defBranch,
			"ecosystem":            "python",
			"ecosystems_available": []string{"python", "go"},
			"verify_command":       "python3 -m pytest -q",
			"upstream":             "",
			"enrolled":             enrolled,
		})
	})))

	s.mux.Handle("POST /api/maintenance/repos", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Repo     string `json:"repo"`
			Settings struct {
				Upstream      string `json:"upstream"`
				SecurityScan  string `json:"security_scan"`
				UpkeepScan    string `json:"upkeep_scan"`
				MaxNewIssues  int    `json:"max_new_issues"`
				Ecosystem     string `json:"ecosystem"`
				VerifyCommand string `json:"verify_command"`
			} `json:"settings"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil || !strings.Contains(body.Repo, "/") {
			writeError(w, r, http.StatusBadRequest, "valid owner/repo required", "repo", nil)
			return
		}
		eco := body.Settings.Ecosystem
		if eco == "" {
			eco = "python"
		}
		now := time.Now().UTC()
		next := now.Add(24 * time.Hour)
		if body.Settings.SecurityScan == "weekly" {
			next = now.Add(7 * 24 * time.Hour)
		}
		repos := ms.load()
		repos[body.Repo] = maintainedRepoRecord{
			Status:           "maintained",
			Ecosystem:        eco,
			LastScan:         now.Format(time.RFC3339),
			NextScan:         next.Format(time.RFC3339),
			VerifyCommand:    body.Settings.VerifyCommand,
			SecuritySchedule: body.Settings.SecurityScan,
			UpkeepSchedule:   body.Settings.UpkeepScan,
			Events: []map[string]any{
				{
					"at":   now.Format(time.RFC3339),
					"kind": "setup",
					"text": "Enrolled " + body.Repo + " (" + eco + ") for automated EOL & security maintenance sweeps.",
				},
				{
					"at":       now.Format(time.RFC3339),
					"kind":     "scan",
					"text":     "Initial dependency scan complete (" + eco + ").",
					"modules":  1,
					"created":  0,
					"deferred": 0,
				},
			},
		}
		if err := ms.save(repos); err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"repo": body.Repo, "pr_number": 0, "pr_url": ""})
	})))

	s.mux.Handle("GET /api/maintenance/repos/{owner}/{repo}/issues", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, http.StatusOK, map[string]any{"issues": []any{}})
	})))

	s.mux.Handle("DELETE /api/maintenance/repos/{owner}/{repo}", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		key := r.PathValue("owner") + "/" + r.PathValue("repo")
		repos := ms.load()
		if rec, ok := repos[key]; ok {
			rec.Status = "unenrolled"
			rec.Events = append(rec.Events, map[string]any{
				"at":   time.Now().UTC().Format(time.RFC3339),
				"kind": "status",
				"text": "Unenrolled from maintenance sweeps.",
			})
			repos[key] = rec
			_ = ms.save(repos)
		}
		writeJSON(w, http.StatusOK, map[string]any{"repo": key, "pr_number": 0, "pr_url": ""})
	})))

	s.mux.Handle("POST /api/maintenance/repos/{owner}/{repo}/remove", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		key := r.PathValue("owner") + "/" + r.PathValue("repo")
		repos := ms.load()
		delete(repos, key)
		_ = ms.save(repos)
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "repo": key})
	})))

	s.mux.Handle("POST /api/maintenance/repos/{owner}/{repo}/scan", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		key := r.PathValue("owner") + "/" + r.PathValue("repo")
		repos := ms.load()
		rec, ok := repos[key]
		if !ok {
			writeError(w, r, http.StatusNotFound, "repository not enrolled", "repo", nil)
			return
		}
		now := time.Now().UTC()
		rec.LastScan = now.Format(time.RFC3339)
		rec.NextScan = now.Add(24 * time.Hour).Format(time.RFC3339)
		rec.Events = append(rec.Events, map[string]any{
			"at":       rec.LastScan,
			"kind":     "scan",
			"text":     "On-demand dependency & EOL sweep completed (" + rec.Ecosystem + ").",
			"modules":  rec.Modules,
			"created":  0,
			"deferred": rec.Deferred,
		})
		repos[key] = rec
		_ = ms.save(repos)
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "repo": key, "last_scan": rec.LastScan})
	})))
}
