package server

import (
	"errors"
	"net/http"
	"net/url"
	"strings"

	"vapula.dev/vapula/internal/adapters"
)

// Read-only bead routes (vap-gl41), behind the jobs MCP's list_beads and
// show_bead: a dispatching agent reads a repository's beads to pick work.
// A scoped client reads only the repositories its api_clients entry
// allows. Nothing here writes.

// beadListItem is what list_beads shows of a bead.
type beadListItem struct {
	ID        string   `json:"id"`
	Title     string   `json:"title"`
	Status    string   `json:"status"`
	Priority  int      `json:"priority"`
	IssueType string   `json:"issue_type"`
	Labels    []string `json:"labels"`
	Parent    string   `json:"parent,omitempty"`
}

func (s *Server) registerBeadRoutes() {
	s.mux.Handle("GET /api/v1/beads", s.requireAuth(http.HandlerFunc(s.handleListBeads)))
	s.mux.Handle("GET /api/v1/beads/{id}", s.requireAuth(http.HandlerFunc(s.handleShowBead)))
}

// beadsDatabase resolves the ?repo= of a bead request, or writes the refusal.
func (s *Server) beadsDatabase(w http.ResponseWriter, r *http.Request) (string, bool) {
	repo := strings.TrimSpace(r.URL.Query().Get("repo"))
	if owner, name, ok := strings.Cut(repo, "/"); !ok || owner == "" || name == "" {
		writeError(w, r, http.StatusBadRequest, "repo must be owner/name", "repo", nil)
		return "", false
	}
	if c := requestClient(r); c.scoped() && !c.allowsRepo(repo) {
		writeError(w, r, http.StatusForbidden, "this token may not read the beads of "+repo, "repo", nil)
		return "", false
	}
	db := resolveBeadsDir(repo)
	if db == "" {
		writeError(w, r, http.StatusNotFound, repo+" has no beads enrolled with Vapula", "repo", nil)
		return "", false
	}
	return db, true
}

// handleListBeads lists a repository's beads: by default every bead that is
// not closed; ?ready=true only the ready ones; ?status= only that status.
func (s *Server) handleListBeads(w http.ResponseWriter, r *http.Request) {
	db, ok := s.beadsDatabase(w, r)
	if !ok {
		return
	}
	bd := adapters.CLIBeadsClient{}
	status := strings.TrimSpace(r.URL.Query().Get("status"))
	var beads []adapters.SourceBead
	var err error
	if r.URL.Query().Get("ready") == "true" {
		beads, err = bd.ListReady(r.Context(), db)
	} else {
		beads, err = bd.ListAll(r.Context(), db)
	}
	if err != nil {
		writeError(w, r, http.StatusBadGateway, err.Error(), "", nil)
		return
	}
	out := make([]beadListItem, 0, len(beads))
	for _, b := range beads {
		if (status == "" && b.Status == "closed") || (status != "" && b.Status != status) {
			continue
		}
		out = append(out, beadListItem{ID: b.ID, Title: b.Title, Status: b.Status, Priority: b.Priority,
			IssueType: b.IssueType, Labels: b.Labels, Parent: b.Parent})
	}
	writeJSON(w, http.StatusOK, map[string]any{"beads": out})
}

// handleShowBead shows one bead with its description and dependencies.
func (s *Server) handleShowBead(w http.ResponseWriter, r *http.Request) {
	db, ok := s.beadsDatabase(w, r)
	if !ok {
		return
	}
	b, err := adapters.CLIBeadsClient{}.Get(r.Context(), db, r.PathValue("id"))
	if err != nil {
		writeError(w, r, http.StatusNotFound, err.Error(), "id", nil)
		return
	}
	writeJSON(w, http.StatusOK, b)
}

// callBeadTool runs the jobs MCP's list_beads and show_bead through the
// bead routes, under the caller's own credentials.
func (s *Server) callBeadTool(outer *http.Request, name string, args map[string]any) (any, error) {
	str := func(k string) string { v, _ := args[k].(string); return strings.TrimSpace(v) }
	switch name {
	case "list_beads":
		q := url.Values{"repo": {str("repo")}}
		if st := str("status"); st != "" {
			q.Set("status", st)
		}
		if ready, _ := args["ready"].(bool); ready {
			q.Set("ready", "true")
		}
		var out map[string]any
		if err := s.replay(outer, http.MethodGet, "/api/v1/beads?"+q.Encode(), nil, &out); err != nil {
			return nil, err
		}
		return out, nil
	case "show_bead":
		id := str("id")
		if id == "" {
			return nil, errors.New("id is required")
		}
		var out map[string]any
		if err := s.replay(outer, http.MethodGet, "/api/v1/beads/"+url.PathEscape(id)+"?"+url.Values{"repo": {str("repo")}}.Encode(), nil, &out); err != nil {
			return nil, err
		}
		return out, nil
	}
	return nil, errors.New("unknown bead tool " + name)
}
