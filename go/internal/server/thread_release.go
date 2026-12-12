package server

import (
	"context"
	"errors"
	"log"
	"net/http"
	"time"

	"vapula.dev/vapula/internal/scheduler"
	"vapula.dev/vapula/internal/store"
)

// ThreadReleaser pushes a stopped job's unpublished work to a branch of its
// own (the scheduler's GitPipelineExecutor.Release, vap-dqju.5).
type ThreadReleaser interface {
	Release(ctx context.Context, item *store.WorkItem, threadID string) (string, error)
}

// SetThreadReleaser lets POST /api/threads/{id}/release push work. vapulad
// builds the scheduler after the server, so this is set rather than passed
// to New; call it before serving.
func (s *Server) SetThreadReleaser(r ThreadReleaser) { s.releaser = r }

// releasableStates are the thread states a chat can be released from: it was
// stopped, or its job ended waiting for the owner or failed.
var releasableStates = map[string]bool{"stopped": true, "needs_owner": true, "failed": true}

// releasedConflict writes 409 and returns true when th was already released:
// a released chat takes no message, retry or hand-off.
func releasedConflict(w http.ResponseWriter, r *http.Request, th *store.Thread) bool {
	if th.ReleasedBranch == "" {
		return false
	}
	writeError(w, r, http.StatusConflict, "this chat was already released to "+th.ReleasedBranch, "id", nil)
	return true
}

// handleThreadRelease is POST /api/threads/{id}/release: push the work a
// stopped direct job left on the host to vapula/released/<id>-<sha8>, record
// the branch, and end the chat. 409 when the chat cannot be released, 503 when
// the push failed (nothing changed, so Release can be tried again).
func (s *Server) handleThreadRelease(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	th, err := s.store.GetThread(r.Context(), id)
	if err != nil || th == nil {
		writeError(w, r, http.StatusNotFound, "thread not found", "id", nil)
		return
	}
	if releasedConflict(w, r, th) {
		return
	}
	if th.Kind != "direct" || !releasableStates[th.State] {
		writeError(w, r, http.StatusConflict, "only a stopped or paused chat can be released; stop it first", "id", nil)
		return
	}
	extID := threadExternalID(*th)
	if active, err := s.store.ActiveExternalIDForThread(r.Context(), id, th.Repo, extID); err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	} else if active != "" {
		writeError(w, r, http.StatusConflict, "a worker is still running; stop it first", "id", nil)
		return
	}
	item, err := s.store.ReleasableWorkItemForThread(r.Context(), id, th.Repo, extID)
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	if item == nil || s.releaser == nil {
		writeError(w, r, http.StatusConflict, scheduler.ErrNothingToRelease.Error(), "id", nil)
		return
	}
	branch, err := s.releaser.Release(r.Context(), item, id)
	switch {
	case errors.Is(err, scheduler.ErrNothingToRelease), errors.Is(err, scheduler.ErrReleaseRefused):
		writeError(w, r, http.StatusConflict, err.Error(), "id", nil)
		return
	case err != nil:
		log.Printf("release %s: %v", id, err)
		writeError(w, r, http.StatusServiceUnavailable, "Could not push the work to a branch; nothing changed. Retry Release.", "", nil)
		return
	}
	if err := s.store.MarkThreadReleased(r.Context(), id, item.ID, branch, time.Now()); err != nil {
		writeError(w, r, http.StatusInternalServerError, "the work is on "+branch+", but recording the release failed: "+err.Error(), "", nil)
		return
	}
	if th, err = s.store.GetThread(r.Context(), id); err != nil || th == nil {
		writeError(w, r, http.StatusNotFound, "thread not found", "id", nil)
		return
	}
	writeJSON(w, http.StatusOK, s.threadToUI(*th))
}
