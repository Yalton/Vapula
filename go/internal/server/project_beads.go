package server

import (
	"encoding/json"
	"log"
	"net/http"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/projects"
)

// Project bead routes (vap-dqju.3): approve or dismiss a plan:pending bead
// that no planning chat owns, and pin one bead under a running project's
// epics to an agent. Both write labels with bd as Vapula; the intake reads
// them on its next scan.

const (
	labelHeld    = "fleet:held"
	labelFailed  = "fleet:failed"
	labelHuman   = "human"
	dismissedWhy = "dismissed by owner"
)

var (
	beadIDPattern = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)*$`)
	repoPattern   = regexp.MustCompile(`^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$`)
)

func (s *Server) registerProjectBeadRoutes(ps *projectStore) {
	// Literal paths: a pending/{action} pattern would conflict with {id}/messages.
	for _, action := range []string{"approve", "dismiss"} {
		s.mux.Handle("POST /api/projects/pending/"+action, s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			s.handlePendingBead(w, r, ps, action)
		})))
	}
	s.mux.Handle("POST /api/projects/{id}/beads/{bead}/agent", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		s.handlePinProjectBead(w, r, ps)
	})))
}

// errNoBead is how bd reports a bead id it has no bead for.
func errNoBead(err error) bool {
	return err != nil && (strings.Contains(err.Error(), "no bead") || strings.Contains(err.Error(), "not found"))
}

// planOwned reports whether a project that is still planning or running owns
// bead through its breakdown: approving it is that project's business.
func planOwned(all []projectRecord, bead string) bool {
	for _, pr := range all {
		if pr.State == "released" || pr.State == "cancelled" {
			continue
		}
		for _, id := range pr.PlanBeads {
			if id == bead {
				return true
			}
		}
	}
	return false
}

// dropPlanOwned leaves out of view's pending list the beads a project's
// planning chat owns: they are approved with that project.
func dropPlanOwned(view *projects.ProjectView, all []projectRecord) {
	if view == nil {
		return
	}
	kept := view.PendingApproval[:0]
	for _, b := range view.PendingApproval {
		if !planOwned(all, b.ID) {
			kept = append(kept, b)
		}
	}
	view.PendingApproval = kept
}

// handlePendingBead is POST /api/projects/pending/{action}: approve takes
// plan:pending off so the fleet may take the bead, dismiss closes it
// "dismissed by owner". 409 when the bead is not a standalone pending one.
func (s *Server) handlePendingBead(w http.ResponseWriter, r *http.Request, ps *projectStore, action string) {
	var body struct {
		Repo string `json:"repo"`
		Bead string `json:"bead"`
	}
	_ = json.NewDecoder(http.MaxBytesReader(w, r.Body, 64<<10)).Decode(&body)
	repo := strings.TrimSpace(body.Repo)
	if !repoPattern.MatchString(repo) {
		writeError(w, r, http.StatusBadRequest, "Enter a repository as owner/name.", "repo", nil)
		return
	}
	if !beadIDPattern.MatchString(body.Bead) {
		writeError(w, r, http.StatusBadRequest, "bead must be a bead id.", "bead", nil)
		return
	}
	dir := s.resolveBeadsDir(repo)
	if dir == "" {
		writeError(w, r, http.StatusBadRequest, repo+" has no beads database; enroll it first.", "repo", nil)
		return
	}
	ctx := r.Context()
	b, err := s.projectBeads.Get(ctx, dir, body.Bead)
	switch {
	case errNoBead(err):
		writeError(w, r, http.StatusConflict, body.Bead+" was not found.", "bead", nil)
		return
	case err != nil:
		writeError(w, r, http.StatusBadGateway, err.Error(), "", nil)
		return
	case b.Status == "closed":
		writeError(w, r, http.StatusConflict, body.Bead+" is closed.", "bead", nil)
		return
	case !slices.Contains(b.Labels, projects.PlanPendingLabel):
		writeError(w, r, http.StatusConflict, body.Bead+" is not waiting for approval (it has no plan:pending label).", "bead", nil)
		return
	case planOwned(ps.load(), body.Bead):
		writeError(w, r, http.StatusConflict, body.Bead+" belongs to a project's planning chat; approve or release that project.", "bead", nil)
		return
	}
	if action == "dismiss" {
		err = s.projectBeads.Close(ctx, dir, body.Bead, dismissedWhy)
	} else {
		err = s.projectBeads.RemoveLabel(ctx, dir, body.Bead, projects.PlanPendingLabel)
	}
	if err != nil {
		log.Printf("vapula: %s of %s in %s failed: %v", action, body.Bead, dir, err)
		writeError(w, r, http.StatusBadGateway, err.Error(), "", nil)
		return
	}
	state := "approved"
	if action == "dismiss" {
		state = "dismissed"
	}
	writeJSON(w, http.StatusOK, map[string]any{"bead": body.Bead, "state": state})
}

// beadUnder reports whether bead sits under one of epics, following parents
// a few levels up.
func (s *Server) beadUnder(r *http.Request, dir string, b adapters.SourceBead, epics []string) bool {
	for depth := 0; depth < 6; depth++ {
		parent := projects.ResolveParent(b)
		if parent == "" {
			return false
		}
		if slices.Contains(epics, parent) {
			return true
		}
		next, err := s.projectBeads.Get(r.Context(), dir, parent)
		if err != nil {
			return false
		}
		b = next
	}
	return false
}

// pinRefusal is why bead cannot be given to an agent, or "".
func pinRefusal(b adapters.SourceBead) string {
	switch {
	case strings.EqualFold(b.IssueType, "epic"):
		return b.ID + " is an epic; hand off the whole project instead."
	case b.Status == "closed":
		return b.ID + " is closed."
	case b.Status == "in_progress" || b.Assignee != "":
		return b.ID + " is already being worked; it finishes on the agent it started on."
	case slices.Contains(b.Labels, labelHeld):
		return b.ID + " is handed back to you; remove " + labelHeld + " first."
	}
	for _, l := range b.Labels {
		if team, ok := strings.CutPrefix(l, "team:"); ok && team != "" {
			return b.ID + " is handed to team " + team + "."
		}
	}
	return ""
}

// pinLabels is the labels to add and remove to pin b to agent ("" takes its
// own pin off), whether a bead the fleet gave up on is tried again, and the
// agent its own pin named before.
func pinLabels(b adapters.SourceBead, agent string) (add, remove []string, retried bool, before string) {
	pin := ""
	if agent != "" {
		pin = "agent:" + agent
	}
	for _, l := range b.Labels {
		if a, ok := strings.CutPrefix(l, "agent:"); ok && a != "" {
			if before == "" {
				before = a
			}
			if l != pin {
				remove = append(remove, l)
			}
		}
	}
	if pin != "" && !slices.Contains(b.Labels, pin) {
		add = append(add, pin)
	}
	retried = slices.Contains(b.Labels, labelFailed)
	switch {
	case retried:
		// The fleet's next scan claims it afresh.
		for _, l := range []string{labelFailed, labelHuman} {
			if slices.Contains(b.Labels, l) {
				remove = append(remove, l)
			}
		}
	}
	// A human bead that is not retried keeps human: the pin names who runs it
	// once the owner lifts the hold, and lifts nothing itself (nothing in the
	// fleet asks the owner first, so trading human for another label would
	// start it unasked).
	return add, remove, retried, before
}

// relabel adds then removes labels on bead; the first failure is returned.
func (s *Server) relabel(r *http.Request, dir, bead string, add, remove []string) error {
	for _, l := range add {
		if err := s.projectBeads.AddLabel(r.Context(), dir, bead, l); err != nil {
			return err
		}
	}
	for _, l := range remove {
		if err := s.projectBeads.RemoveLabel(r.Context(), dir, bead, l); err != nil {
			return err
		}
	}
	return nil
}

// handlePinProjectBead is POST /api/projects/{id}/beads/{bead}/agent: give
// one open, unclaimed bead under a running project's epics to an agent, or
// with agent null take its own pin off so it follows its epic again. The pin
// is recorded on the project (bead_pins).
func (s *Server) handlePinProjectBead(w http.ResponseWriter, r *http.Request, ps *projectStore) {
	id, bead := r.PathValue("id"), r.PathValue("bead")
	var body map[string]json.RawMessage
	_ = json.NewDecoder(http.MaxBytesReader(w, r.Body, 64<<10)).Decode(&body)
	raw, ok := body["agent"]
	if !ok {
		writeError(w, r, http.StatusBadRequest, "agent is required: an agent id, or null for the epic's agent.", "agent", nil)
		return
	}
	agent := ""
	if string(raw) != "null" {
		if json.Unmarshal(raw, &agent) != nil || agent == "" || s.configuredAgent(agent) != agent {
			writeError(w, r, http.StatusBadRequest, "agent must be one of your agents, or null.", "agent", nil)
			return
		}
	}
	pr, found := findProject(ps.load(), id)
	if !found {
		writeError(w, r, http.StatusNotFound, "project not found", "id", nil)
		return
	}
	if pr.State != "active" {
		writeError(w, r, http.StatusConflict, "Only a running project's beads can be given to an agent.", "", nil)
		return
	}
	dir := s.resolveBeadsDir(pr.Repo)
	if dir == "" && filepath.IsAbs(pr.Database) {
		dir = pr.Database
	}
	if dir == "" {
		writeError(w, r, http.StatusServiceUnavailable, "No beads folder was found for "+pr.Repo+"; nothing was changed.", "", nil)
		return
	}
	b, err := s.projectBeads.Get(r.Context(), dir, bead)
	if err != nil && !errNoBead(err) {
		writeError(w, r, http.StatusServiceUnavailable, "The shared beads server could not be read; nothing was changed.", "", nil)
		return
	}
	if err != nil || strings.EqualFold(b.IssueType, "epic") || !s.beadUnder(r, dir, b, pr.Epics) {
		writeError(w, r, http.StatusConflict, bead+" is not a bead under this project's epics.", "bead", nil)
		return
	}
	if why := pinRefusal(b); why != "" {
		writeError(w, r, http.StatusConflict, why, "bead", nil)
		return
	}
	add, remove, retried, before := pinLabels(b, agent)
	if err := s.relabel(r, dir, bead, add, remove); err != nil {
		log.Printf("vapula: project %s: pin of %s failed: %v", id, bead, err)
		writeError(w, r, http.StatusBadGateway, err.Error(), "", nil)
		return
	}
	if (len(add) > 0 || len(remove) > 0) && !retried {
		// The fleet may have claimed it between the read and the write: then
		// it keeps the pin it ran on.
		if after, err := s.projectBeads.Get(r.Context(), dir, bead); err == nil && (after.Status == "in_progress" || after.Assignee != "") {
			_ = s.relabel(r, dir, bead, remove, add)
			writeError(w, r, http.StatusConflict, bead+" was claimed by the fleet just now; it finishes on the agent it started on.", "bead", nil)
			return
		}
	}
	saved, ok := s.recordBeadPin(ps, id, bead, agent)
	if !ok {
		writeError(w, r, http.StatusConflict, "The project was released meanwhile; this bead is held with the rest of its work.", "", nil)
		return
	}
	log.Printf("vapula: project %s: %s pinned to %s (was %s)%s", id, bead, orEpic(agent), orEpic(before),
		map[bool]string{true: "; retried after the fleet gave up"}[retried])
	writeJSON(w, http.StatusOK, map[string]any{"project": saved, "bead": bead, "agent": nullable(agent),
		"before": nullable(before), "retried": retried})
}

// recordBeadPin keeps agent as bead's pin on project id ("" forgets it); false
// when the project is gone or no longer running.
func (s *Server) recordBeadPin(ps *projectStore, id, bead, agent string) (projectRecord, bool) {
	all := ps.load()
	for i := range all {
		if all[i].ID != id {
			continue
		}
		if all[i].State != "active" {
			return projectRecord{}, false
		}
		if agent == "" {
			delete(all[i].BeadPins, bead)
		} else {
			if all[i].BeadPins == nil {
				all[i].BeadPins = map[string]string{}
			}
			all[i].BeadPins[bead] = agent
		}
		all[i].UpdatedAt = time.Now().UTC().Format(time.RFC3339)
		if err := ps.save(all); err != nil {
			log.Printf("vapula: project %s: recording the pin of %s failed: %v", id, bead, err)
		}
		return all[i], true
	}
	return projectRecord{}, false
}

func findProject(all []projectRecord, id string) (projectRecord, bool) {
	for _, pr := range all {
		if pr.ID == id {
			return pr, true
		}
	}
	return projectRecord{}, false
}

func orEpic(agent string) string {
	if agent == "" {
		return "its epic"
	}
	return agent
}

func nullable(v string) any {
	if v == "" {
		return nil
	}
	return v
}
