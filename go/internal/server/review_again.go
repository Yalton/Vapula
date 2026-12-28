package server

import (
	"context"
	"net/http"
	"time"

	"vapula.dev/vapula/internal/store"
)

// handleThreadReviewAgain reruns only the review of the job's open pull
// request, as it stands (vap-iu4c, store/review_again.go). Retry reruns the
// whole job; this one runs the agent only if CI is red or the review asks
// for changes. Only a job whose review did not finish is taken; any other
// job is refused.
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
		writeError(w, r, http.StatusConflict, "Review again is only for a job whose review did not finish; use Retry to run this job again", "id", nil)
		return
	}
	_ = s.store.UpdateThreadResult(r.Context(), id, "queued", "Reviewing the pull request again", th.PRNumber, th.PRURL)
	if updated, err := s.store.GetThread(r.Context(), id); err == nil && updated != nil {
		writeJSON(w, http.StatusOK, s.threadToUI(*updated))
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "state": "queued"})
}

// reviewAgainOffered says the job page offers Review again: the job's work
// item waits for the owner with a review that did not finish. The thread's
// own state says "pr" for such a job (GitPipelineExecutor.finish), so only
// the work item decides.
func (s *Server) reviewAgainOffered(ctx context.Context, th store.Thread) bool {
	if th.PRNumber <= 0 {
		return false
	}
	ok, err := s.store.ReviewAgainAvailable(ctx, th.ID, th.Repo, threadExternalID(th))
	return err == nil && ok
}
