package server

import (
	"encoding/base64"
	"encoding/json"
	"net/http"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/jobs"
	"vapula.dev/vapula/internal/projects"
	"vapula.dev/vapula/internal/store"
	"vapula.dev/vapula/internal/teams"
)

func (s *Server) registerFeatureRoutes() {
	directSvc := jobs.DirectService{Store: s.store, Now: time.Now}
	router := jobs.NewComputeRouter()
	teamEng := teams.Engine{Store: s.store, Now: time.Now}
	projSvc := projects.Service{Beads: adapters.CLIBeadsClient{}}

	s.registerThreadRoutes(directSvc)

	s.mux.Handle("POST /api/v1/compute/lease", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			RequestB64 string `json:"request_b64"`
			Repo       string `json:"repo"`
			Tree       string `json:"tree"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			writeError(w, r, http.StatusBadRequest, "invalid JSON", "", nil)
			return
		}
		rawReq, err := base64.RawURLEncoding.DecodeString(body.RequestB64)
		if err != nil {
			writeError(w, r, http.StatusBadRequest, "invalid request_b64", "request_b64", nil)
			return
		}
		runID, host, runnerURL, tok, err := router.Lease("cli", body.Repo, body.Tree, rawReq, time.Now())
		if err != nil {
			writeError(w, r, http.StatusServiceUnavailable, err.Error(), "", nil)
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"run_id": runID, "host": host, "runner_url": runnerURL, "ticket": tok,
		})
	})))

	s.mux.Handle("POST /api/threads", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Kind        string            `json:"kind"`
			Instruction string            `json:"instruction"`
			Repos       []string          `json:"repos"`
			Pieces      []teams.PieceSpec `json:"pieces"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			writeError(w, r, http.StatusBadRequest, "invalid JSON", "", nil)
			return
		}
		repo := ""
		if len(body.Repos) > 0 {
			repo = body.Repos[0]
		}
		th, err := directSvc.SubmitDirect(r.Context(), "team", repo, body.Instruction, "inherit")
		if err != nil {
			writeError(w, r, http.StatusBadRequest, err.Error(), "", nil)
			return
		}
		if len(body.Pieces) > 0 {
			_, _ = teamEng.EnqueuePieces(r.Context(), th.ID, body.Pieces)
		}
		writeJSON(w, http.StatusOK, map[string]any{"thread": th})
	})))

	s.mux.Handle("GET /api/standing-teams", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, http.StatusOK, []any{})
	})))

	s.mux.Handle("GET /api/projects/repo", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		repo := r.URL.Query().Get("repo")
		db := r.URL.Query().Get("database")
		writeJSON(w, http.StatusOK, projSvc.BuildRepoView(r.Context(), repo, db))
	})))

	s.mux.Handle("GET /api/projects", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, http.StatusOK, map[string]any{"projects": []any{}})
	})))

	s.mux.Handle("GET /api/maintenance/repos", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, http.StatusOK, map[string]any{"repos": map[string]any{}, "gitea_url": s.cfg.ForgeURL})
	})))
}

func (s *Server) registerThreadRoutes(directSvc jobs.DirectService) {
	s.mux.Handle("GET /api/contacts/{contact}/threads", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		threads, err := s.store.ListThreadsByContact(r.Context(), r.PathValue("contact"))
		if err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		out := make([]map[string]any, 0, len(threads))
		for _, th := range threads {
			out = append(out, s.threadToUI(th))
		}
		writeJSON(w, http.StatusOK, out)
	})))

	s.mux.Handle("POST /api/contacts/{contact}/threads", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Repo        string `json:"repo"`
			Instruction string `json:"instruction"`
			PastGate    string `json:"past_usage_gate"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			writeError(w, r, http.StatusBadRequest, "invalid JSON", "", nil)
			return
		}
		th, err := directSvc.SubmitDirect(r.Context(), r.PathValue("contact"), body.Repo, body.Instruction, body.PastGate)
		if err != nil {
			writeError(w, r, http.StatusBadRequest, err.Error(), "", nil)
			return
		}
		writeJSON(w, http.StatusOK, s.threadToUI(th))
	})))

	s.mux.Handle("GET /api/threads/{id}", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		th, err := s.store.GetThread(r.Context(), r.PathValue("id"))
		if err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		if th == nil {
			writeError(w, r, http.StatusNotFound, "thread not found", "id", nil)
			return
		}
		writeJSON(w, http.StatusOK, s.threadToUI(*th))
	})))

	s.mux.Handle("DELETE /api/threads/{id}", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if err := s.store.DeleteThread(r.Context(), r.PathValue("id")); err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true})
	})))

	s.mux.Handle("POST /api/threads/{id}/stop", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		id := r.PathValue("id")
		if err := s.store.UpdateThreadResult(r.Context(), id, "stopped", "stopped by operator", 0, ""); err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		th, err := s.store.GetThread(r.Context(), id)
		if err != nil || th == nil {
			writeError(w, r, http.StatusNotFound, "thread not found", "id", nil)
			return
		}
		writeJSON(w, http.StatusOK, s.threadToUI(*th))
	})))

	s.mux.Handle("GET /api/threads", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		threads, err := s.store.ListThreadsByKind(r.Context(), r.URL.Query().Get("kind"))
		if err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		out := make([]map[string]any, 0, len(threads))
		for _, th := range threads {
			out = append(out, s.threadToUI(th))
		}
		writeJSON(w, http.StatusOK, map[string]any{"threads": out})
	})))
}

func (s *Server) threadToUI(th store.Thread) map[string]any {
	var prNum any
	if th.PRNumber > 0 {
		prNum = th.PRNumber
	}
	var prURL any
	if th.PRURL != "" {
		prURL = th.PRURL
	}
	var repoURL any
	if s.cfg.ForgeURL != "" && th.Repo != "" {
		repoURL = strings.TrimRight(s.cfg.ForgeURL, "/") + "/" + th.Repo
	}
	pastGate := th.PastGate
	if pastGate == "" {
		pastGate = "inherit"
	}
	uiState := th.State
	switch uiState {
	case "pr":
		uiState = "done"
	case "needs_owner":
		uiState = "needs-you"
	}
	deletable := th.State != "running" && th.State != "queued"
	return map[string]any{
		"id":              th.ID,
		"kind":            th.Kind,
		"contact":         th.Contact,
		"repo":            th.Repo,
		"title":           th.Title,
		"issue":           nil,
		"instruction":     th.Instruction,
		"state":           uiState,
		"reason":          th.Reason,
		"pr_number":       prNum,
		"pr_url":          prURL,
		"followups":       0,
		"repo_created":    false,
		"created_at":      th.CreatedAt,
		"updated_at":      th.UpdatedAt,
		"readonly":        false,
		"planner":         "",
		"bead_seq":        0,
		"beads":           []any{},
		"bead_plans":      []any{},
		"messages":        []any{},
		"past_usage_gate": pastGate,
		"deletable":       deletable,
		"repo_url":        repoURL,
		"ticket_bead":     th.TicketBead,
		"version":         th.Version,
	}
}
