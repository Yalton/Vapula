package server

import (
	"encoding/json"
	"net/http"
	"time"

	"vapula.dev/vapula/internal/coord"
	"vapula.dev/vapula/internal/notify"
	"vapula.dev/vapula/internal/ownertext"
	"vapula.dev/vapula/internal/store"
)

func (s *Server) registerCoordRoutes() {
	svc := coord.Service{Store: s.store, Now: time.Now}

	s.mux.Handle("GET /api/coordination/agents", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		agents, err := svc.ListConnectedAgents(r.Context())
		if err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		writeJSON(w, http.StatusOK, agents)
	})))

	s.mux.Handle("POST /api/coordination/sessions", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			SessionID string `json:"session_id"`
			AgentID   string `json:"agent_id"`
			Runtime   string `json:"runtime"`
			Repo      string `json:"repo"`
			Status    string `json:"status"`
			BeadID    string `json:"bead_id"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil || body.SessionID == "" {
			writeError(w, r, http.StatusBadRequest, "session_id is required", "session_id", nil)
			return
		}
		now := time.Now()
		agent := body.AgentID
		if agent == "" {
			agent = body.SessionID
		}
		status := body.Status
		if status == "" {
			status = "idle"
		}
		if err := s.store.UpsertCoordSession(r.Context(), store.CoordSession{
			ID: body.SessionID, PrincipalID: agent, InstanceID: body.SessionID, Generation: 1,
			TokenHash: body.SessionID, Runtime: body.Runtime, Repo: body.Repo, Status: status,
			BeadID: body.BeadID, StartedAt: now.Unix(), LastHeartbeatAt: now.Unix(),
			ExpiresAt: now.Add(2 * time.Minute).Unix(),
		}); err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true})
	})))

	s.mux.Handle("GET /api/inbox", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		reply, err := svc.InboxReply(r.Context())
		if err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		if threads, err := s.store.ListThreadsByKind(r.Context(), ""); err == nil {
			dismissed, _ := s.store.DismissedThreads(r.Context())
			routes, _ := s.store.ThreadStopRoutes(r.Context())
			items := make([]map[string]any, 0)
			for _, th := range threads {
				if store.DismissedNow(dismissed, th) {
					continue // the owner dismissed it, and nothing has changed since (vap-dqju.4)
				}
				if r, ok := routes[th.ID]; ok && store.RoutedNow(&r, th) {
					continue // an agent or the job's sender has it (vap-wulp)
				}
				if th.State == "needs_owner" || th.State == "needs-you" || th.State == "stalled" || th.State == "usage-wait" || th.State == "blocked" {
					summary, cue := s.ownerSummary(r.Context(), th)
					if rt, ok := routes[th.ID]; ok && store.RouteFailedNow(&rt, th) {
						summary, cue = notify.RouteFailedLine(rt.Lacking)+" "+summary, ownertext.CueNeedsYou
					}
					if cue == ownertext.CueFYI {
						continue // Vapula moves on from it by itself (vap-xw46)
					}
					why := th.Reason
					if why == "" {
						why = "Waiting on owner"
					}
					var bead any
					if th.TicketBead != "" {
						bead = th.TicketBead
					}
					items = append(items, map[string]any{
						"thread":     s.threadToUI(th),
						"why":        why,
						"summary":    summary,
						"cue":        cue,
						"bead":       bead,
						"updated_at": th.UpdatedAt,
					})
				}
			}
			reply["items"] = items
		}
		writeJSON(w, http.StatusOK, reply)
	})))

	s.mux.Handle("POST /api/approvals/items/{id}/answer", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// A field left out keeps what is stored: the page sends only what the owner changed.
		var body struct {
			Answer    *string `json:"answer"`
			Note      *string `json:"note"`
			Dismissed *bool   `json:"dismissed"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			writeError(w, r, http.StatusBadRequest, "invalid JSON", "", nil)
			return
		}
		result, err := s.store.AnswerApprovalItem(r.Context(), r.PathValue("id"),
			store.ApprovalChange{Answer: body.Answer, Note: body.Note, Dismissed: body.Dismissed}, time.Now())
		switch {
		case err != nil:
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		case result == store.ApprovalMissing:
			writeError(w, r, http.StatusNotFound, "that question was withdrawn, expired or does not exist", "id", nil)
			return
		case result == store.ApprovalActed:
			writeError(w, r, http.StatusConflict, "the agent already acted on this answer", "id", nil)
			return
		case result == store.ApprovalInvalid:
			writeError(w, r, http.StatusBadRequest, "that is not one of the question's options", "answer", nil)
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true})
	})))

	s.registerMCPRoutes(svc)
}
