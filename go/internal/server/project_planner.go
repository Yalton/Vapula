package server

import (
	"context"
	"encoding/json"
	"errors"
	"io"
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
	s.mux.Handle("POST /api/projects/{id}/revise", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		s.handleReviseProject(w, r, ps)
	})))
	s.mux.Handle("POST /api/projects/{id}/labels", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		s.handleProjectLabels(w, r, ps)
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

// handleCreateProjectBeads writes the planned breakdown as beads (vap-a2dx.6
// E2). The planning chat must be idle. A second create after a revise updates
// the beads the plan already wrote instead of writing them again (vap-dqju.2).
func (s *Server) handleCreateProjectBeads(w http.ResponseWriter, r *http.Request, ps *projectStore) {
	id := r.PathValue("id")
	all := ps.load()
	for i := range all {
		if all[i].ID != id {
			continue
		}
		if all[i].State != "planning" {
			writeError(w, r, http.StatusConflict, "Only a project that is being planned can create its beads.", "state", nil)
			return
		}
		if all[i].Planning != nil && all[i].Planning.State == "planning" {
			writeError(w, r, http.StatusConflict, "The planner is still working on the breakdown; wait for its reply.", "state", nil)
			return
		}
		if all[i].Breakdown == nil || len(all[i].Breakdown.Epics) == 0 {
			writeError(w, r, http.StatusBadRequest, "project has no breakdown yet", "breakdown", nil)
			return
		}
		dbDir, err := s.ensureBeadsWorkspace(r.Context(), all[i].Repo)
		if err != nil || dbDir == "" {
			writeError(w, r, http.StatusBadRequest, "beads workspace unavailable for "+all[i].Repo+": "+errText(err), "repo", nil)
			return
		}
		wrote, err := projects.WriteBreakdown(r.Context(), dbDir, all[i].ID, all[i].Breakdown, all[i].PlanBeads, all[i].NeedsApproval)
		all[i].Database = dbDir
		all[i].UpdatedAt = time.Now().UTC().Format(time.RFC3339)
		if err != nil {
			// What was written is recorded, so a retry finds it; the project
			// stays in planning.
			for k, v := range wrote.Beads {
				if all[i].PlanBeads == nil {
					all[i].PlanBeads = map[string]string{}
				}
				all[i].PlanBeads[k] = v
			}
			_ = ps.save(all)
			writeError(w, r, http.StatusBadGateway, "writing the plan's beads failed part way; create them again to finish: "+err.Error(), "", nil)
			return
		}
		all[i].Epics = wrote.Epics
		all[i].PlanBeads = wrote.Beads
		all[i].PlanKept = wrote.Kept
		all[i].PlanPending = all[i].NeedsApproval
		all[i].Approved = !all[i].NeedsApproval
		if all[i].NeedsApproval {
			all[i].State = "awaiting-approval"
		} else {
			all[i].State = "active"
		}
		all[i].Labels = "applied"
		_ = ps.save(all)
		writeJSON(w, http.StatusOK, map[string]any{"project": all[i]})
		return
	}
	writeError(w, r, http.StatusNotFound, "project not found", "id", nil)
}

func errText(err error) string {
	if err == nil {
		return "no beads directory"
	}
	return err.Error()
}

// handleReviseProject sends a plan awaiting approval back to the planning
// chat, with the owner's message when given; the next create updates the
// beads it wrote (vap-dqju.2).
func (s *Server) handleReviseProject(w http.ResponseWriter, r *http.Request, ps *projectStore) {
	id := r.PathValue("id")
	var body struct {
		Text *string `json:"text"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil && !errors.Is(err, io.EOF) {
		writeError(w, r, http.StatusBadRequest, "text must be a string.", "text", nil)
		return
	}
	all := ps.load()
	for i := range all {
		if all[i].ID != id {
			continue
		}
		if all[i].State != "awaiting-approval" {
			writeError(w, r, http.StatusConflict, "Only a plan awaiting approval can be revised.", "state", nil)
			return
		}
		now := time.Now().UTC().Format(time.RFC3339)
		all[i].State = "planning"
		all[i].UpdatedAt = now
		text := ""
		if body.Text != nil {
			text = strings.TrimSpace(*body.Text)
		}
		if all[i].Planning == nil {
			all[i].Planning = &projects.PlanningChat{ThreadID: "plan-" + id, State: "planned"}
		}
		if text != "" {
			all[i].Planning.State = "planning"
			all[i].Planning.Reason = ""
			all[i].Planning.Messages = append(all[i].Planning.Messages, projects.PlanningMessage{Role: "owner", Text: text, At: now})
		}
		_ = ps.save(all)
		if text != "" {
			go s.runProjectPlanTurn(ps, id)
		}
		writeJSON(w, http.StatusOK, map[string]any{"project": all[i]})
		return
	}
	writeError(w, r, http.StatusNotFound, "project not found", "id", nil)
}

// handleProjectLabels is the Projects page's retry for a project's labels.
// vapulad routes a project's work from its record (EnrolledProjectRepos), not
// from labels on its epics, so there is nothing to write again; a plan not yet
// approved is refused, as the Python controller did.
func (s *Server) handleProjectLabels(w http.ResponseWriter, r *http.Request, ps *projectStore) {
	pr, ok := findProject(ps.load(), r.PathValue("id"))
	switch {
	case !ok:
		writeError(w, r, http.StatusNotFound, "project not found", "id", nil)
	case pr.State == "planning" || pr.State == "awaiting-approval":
		writeError(w, r, http.StatusConflict, "This project's plan is not approved; it has no labels yet.", "state", nil)
	default:
		writeJSON(w, http.StatusOK, map[string]any{"project": pr})
	}
}

func (s *Server) handleApproveProject(w http.ResponseWriter, r *http.Request, ps *projectStore) {
	id := r.PathValue("id")
	all := ps.load()
	for i := range all {
		if all[i].ID != id {
			continue
		}
		if all[i].State != "awaiting-approval" {
			writeError(w, r, http.StatusConflict, "Only a plan awaiting approval can be approved.", "state", nil)
			return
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
