package server

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"

	"vapula.dev/vapula/internal/store"
)

// checkStartFrom refuses a start_from (store.StartFromKey) that is not a
// branch of repo; "" is no start_from and passes (vap-oedy).
func (s *Server) checkStartFrom(r *http.Request, repo, branch string) (int, string) {
	if branch == "" {
		return 0, ""
	}
	if !validBranchName.MatchString(branch) || strings.Contains(branch, "..") {
		return http.StatusBadRequest, "start_from must be a valid Git branch name"
	}
	return s.checkBranch(r, repo, branch, store.StartFromKey, "start_from branch")
}

// retryStartFrom is the start_from of a retry's optional body {"start_from":
// branch}: the job runs again from that branch of repo. ok false means the
// refusal is written.
func (s *Server) retryStartFrom(w http.ResponseWriter, r *http.Request, repo string) (string, bool) {
	var body struct {
		StartFrom string `json:"start_from"`
	}
	if err := json.NewDecoder(io.LimitReader(r.Body, 1<<16)).Decode(&body); err != nil && !errors.Is(err, io.EOF) {
		writeError(w, r, http.StatusBadRequest, "invalid JSON", "", nil)
		return "", false
	}
	from := strings.TrimSpace(body.StartFrom)
	if status, msg := s.checkStartFrom(r, repo, from); status != 0 {
		writeError(w, r, status, msg, store.StartFromKey, nil)
		return "", false
	}
	return from, true
}
