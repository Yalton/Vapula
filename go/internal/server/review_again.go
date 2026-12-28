package server

import (
	"net/http"
	"time"
)

// handleThreadReviewAgain reruns only the review of the job's open pull
// request, as it stands (vap-iu4c, store/review_again.go). Retry reruns the
// whole job; this one never runs the agent unless the review asks for
// changes. A job with no PR, or one still running, is refused.
func (s *Server) handleThreadReviewAgain(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	th, err := s.store.GetThread(r.Context(), id)
	if err != nil || th == nil {
		writeError(w, r, http.StatusNotFound, "thread not found", "id", nil)
		return
	}
	if releasedConflict(w, r, th) {
		return
	}
	if th.PRNumber <= 0 {
		writeError(w, r, http.StatusConflict, "this job has no pull request to review", "id", nil)
		return
	}
	if ps := s.prState(r.Context(), *th); ps == "merged" || ps == "closed" {
		writeError(w, r, http.StatusConflict, "this job's pull request is "+ps+"; there is nothing to review", "id", nil)
		return
	}
	queued, err := s.store.RequeueWorkItemForReview(r.Context(), id, th.Repo, threadExternalID(*th), time.Now())
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	if !queued {
		writeError(w, r, http.StatusConflict, "this job is still running or has no stopped work item with a pull request; try again when it stops", "id", nil)
		return
	}
	_ = s.store.UpdateThreadResult(r.Context(), id, "queued", "Reviewing the pull request again", th.PRNumber, th.PRURL)
	if updated, err := s.store.GetThread(r.Context(), id); err == nil && updated != nil {
		writeJSON(w, http.StatusOK, s.threadToUI(*updated))
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "state": "queued"})
}
