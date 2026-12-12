package server

import (
	"encoding/json"
	"net/http"
	"time"
)

// Thread controls (vap-dqju.4): a direct job's "allowed past the usage gate"
// override from its page (PUT /api/threads/{id}/usage-gate), and dismissing
// a job from the Inbox (POST /api/threads/{id}/dismiss).
func (s *Server) registerThreadControlRoutes() {
	s.mux.Handle("PUT /api/threads/{id}/usage-gate", s.requireAuth(http.HandlerFunc(s.handleSetUsageGate)))
	s.mux.Handle("POST /api/threads/{id}/dismiss", s.requireAuth(http.HandlerFunc(s.handleDismissThread)))
}

// handleSetUsageGate sets a direct job's past_usage_gate: "inherit" follows
// its agent, "on" lets it start past the usage gate (it still waits at
// 100%), "off" keeps the gate even when its agent waives it. The scheduler
// reads it at its next claim. "on" is the owner's, as on submission.
func (s *Server) handleSetUsageGate(w http.ResponseWriter, r *http.Request) {
	th, err := s.store.GetThread(r.Context(), r.PathValue("id"))
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	if th == nil || th.Kind != "direct" {
		writeError(w, r, http.StatusNotFound, "no such direct thread", "id", nil)
		return
	}
	var body struct {
		PastGate *string `json:"past_usage_gate"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
		writeError(w, r, http.StatusBadRequest, "invalid JSON", "", nil)
		return
	}
	if body.PastGate == nil {
		writeError(w, r, http.StatusBadRequest, "past_usage_gate is required", "past_usage_gate", nil)
		return
	}
	switch *body.PastGate {
	case "inherit", "off":
	case "on":
		if requestClient(r).scoped() {
			writeError(w, r, http.StatusForbidden, "past_usage_gate on is the owner's", "past_usage_gate", nil)
			return
		}
	default:
		writeError(w, r, http.StatusBadRequest, "past_usage_gate must be inherit, on or off", "past_usage_gate", nil)
		return
	}
	if ok, err := s.store.SetThreadPastGate(r.Context(), th.ID, *body.PastGate, time.Now()); err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	} else if !ok {
		writeError(w, r, http.StatusNotFound, "no such direct thread", "id", nil)
		return
	}
	th, err = s.store.GetThread(r.Context(), th.ID)
	if err != nil || th == nil {
		writeError(w, r, http.StatusInternalServerError, "reading the thread back failed", "", nil)
		return
	}
	writeJSON(w, http.StatusOK, s.threadToUI(*th))
}

// handleDismissThread takes a job out of the Inbox until its state or reason
// changes: a new stall or question brings it back. The Inbox is the owner's,
// so a scoped API client may not dismiss.
func (s *Server) handleDismissThread(w http.ResponseWriter, r *http.Request) {
	if requestClient(r).scoped() {
		writeError(w, r, http.StatusForbidden, "the Inbox is the owner's", "", nil)
		return
	}
	id := r.PathValue("id")
	ok, err := s.store.DismissThread(r.Context(), id, time.Now())
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	if !ok {
		writeError(w, r, http.StatusNotFound, "thread not found", "id", nil)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "id": id})
}
