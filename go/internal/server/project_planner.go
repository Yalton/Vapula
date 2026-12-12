package server

import (
	"context"
	"encoding/json"
	"net/http"
	"strings"
	"time"

	"vapula.dev/vapula/internal/projects"
)

func (s *Server) registerProjectPlanRoutes(ps *projectStore) {
	s.mux.Handle("POST /api/projects/{id}/messages", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		s.handleProjectPlanMessage(w, r, ps)
	})))
	s.mux.Handle("POST /api/projects/{id}/create-beads", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		s.handleCreateProjectBeads(w, r, ps)
	})))
	s.mux.Handle("POST /api/projects/{id}/approve", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		s.handleApproveProject(w, r, ps)
	})))
}

func (s *Server) runProjectPlanTurn(ps *projectStore, projectID string) {
	var target *projectRecord
	for _, pr := range ps.load() {
		if pr.ID == projectID {
			cp := pr
			target = &cp
			break
		}
	}
	if target == nil {
		return
	}
	var history []projects.PlanningMessage
	if target.Planning != nil {
		history = append(history, target.Planning.Messages...)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Minute)
	defer cancel()

	bd, err := projects.PlanBreakdown(ctx, s.cfg.ModelBaseURL, s.cfg.ModelAPIKey, s.cfg.ModelID, target.Repo, target.Source, target.Brief, history)
	now := time.Now().UTC().Format(time.RFC3339)

	all := ps.load()
	for i := range all {
		if all[i].ID != projectID {
			continue
		}
		if all[i].Planning == nil {
			all[i].Planning = &projects.PlanningChat{ThreadID: "plan-" + projectID}
		}
		if err != nil {
			all[i].Planning.State = "stalled"
			all[i].Planning.Reason = err.Error()
		} else {
			turn := 1
			for _, m := range all[i].Planning.Messages {
				if m.Role == "planner" {
					turn++
				}
			}
			all[i].Breakdown = bd
			all[i].Planning.State = "planned"
			all[i].Planning.Reason = ""
			all[i].Planning.Messages = append(all[i].Planning.Messages, projects.PlanningMessage{
				Role:      "planner",
				Turn:      turn,
				At:        now,
				Summary:   bd.Summary,
				Questions: bd.Questions,
			})
		}
		all[i].UpdatedAt = now
		_ = ps.save(all)
		return
	}
}

func (s *Server) handleProjectPlanMessage(w http.ResponseWriter, r *http.Request, ps *projectStore) {
	id := r.PathValue("id")
	var body struct {
		Text string `json:"text"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil || strings.TrimSpace(body.Text) == "" {
		writeError(w, r, http.StatusBadRequest, "text is required", "text", nil)
		return
	}
	now := time.Now().UTC().Format(time.RFC3339)
	all := ps.load()
	for i := range all {
		if all[i].ID != id {
			continue
		}
		if all[i].Planning == nil {
			all[i].Planning = &projects.PlanningChat{ThreadID: "plan-" + id}
		}
		all[i].Planning.State = "planning"
		all[i].Planning.Reason = ""
		all[i].Planning.Messages = append(all[i].Planning.Messages, projects.PlanningMessage{
			Role: "owner", Text: strings.TrimSpace(body.Text), At: now,
		})
		all[i].UpdatedAt = now
		_ = ps.save(all)
		go s.runProjectPlanTurn(ps, id)
		writeJSON(w, http.StatusOK, map[string]any{"project": all[i]})
		return
	}
	writeError(w, r, http.StatusNotFound, "project not found", "id", nil)
}

func (s *Server) handleCreateProjectBeads(w http.ResponseWriter, r *http.Request, ps *projectStore) {
	id := r.PathValue("id")
	all := ps.load()
	for i := range all {
		if all[i].ID != id {
			continue
		}
		if all[i].Breakdown == nil || len(all[i].Breakdown.Epics) == 0 {
			writeError(w, r, http.StatusBadRequest, "project has no breakdown yet", "breakdown", nil)
			return
		}
		dbDir, err := s.ensureBeadsWorkspace(r.Context(), all[i].Repo)
		if err != nil || dbDir == "" {
			writeError(w, r, http.StatusBadRequest, "beads workspace unavailable for "+all[i].Repo+": "+err.Error(), "repo", nil)
			return
		}
		epics, beadMap, err := projects.MaterializeBreakdown(r.Context(), dbDir, all[i].Breakdown, all[i].NeedsApproval)
		if err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		all[i].Database = dbDir
		all[i].Epics = epics
		all[i].PlanBeads = beadMap
		all[i].PlanPending = all[i].NeedsApproval
		all[i].Approved = !all[i].NeedsApproval
		if all[i].NeedsApproval {
			all[i].State = "awaiting-approval"
		} else {
			all[i].State = "active"
		}
		all[i].Labels = "applied"
		all[i].UpdatedAt = time.Now().UTC().Format(time.RFC3339)
		_ = ps.save(all)
		writeJSON(w, http.StatusOK, map[string]any{"project": all[i]})
		return
	}
	writeError(w, r, http.StatusNotFound, "project not found", "id", nil)
}

func (s *Server) handleApproveProject(w http.ResponseWriter, r *http.Request, ps *projectStore) {
	id := r.PathValue("id")
	all := ps.load()
	for i := range all {
		if all[i].ID != id {
			continue
		}
		dbDir := all[i].Database
		if dbDir == "" || !strings.HasPrefix(dbDir, "/") {
			dbDir = s.resolveBeadsDir(all[i].Repo)
		}
		ids := make([]string, 0, len(all[i].PlanBeads))
		for _, bid := range all[i].PlanBeads {
			ids = append(ids, bid)
		}
		_ = projects.ApproveBeads(r.Context(), dbDir, ids)
		all[i].Database = dbDir
		all[i].PlanPending = false
		all[i].Approved = true
		all[i].State = "active"
		all[i].UpdatedAt = time.Now().UTC().Format(time.RFC3339)
		_ = ps.save(all)
		writeJSON(w, http.StatusOK, map[string]any{"project": all[i]})
		return
	}
	writeError(w, r, http.StatusNotFound, "project not found", "id", nil)
}
