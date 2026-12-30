package server

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"strings"
	"time"
	"unicode"

	"vapula.dev/vapula/internal/adapters"
)

// Bead routes behind the jobs MCP's list_beads and show_bead (vap-gl41) and
// create_bead and add_label (vap-9hmq) and note_bead (vap-ioyc): a dispatching agent reads a
// repository's beads to pick work, and files the work it splits out. A scoped
// client reads only the repositories its api_clients entry allows, and writes
// them only with may_write_beads (guardScope).

// beadListItem is what list_beads shows of a bead.
type beadListItem struct {
	ID        string   `json:"id"`
	Title     string   `json:"title"`
	Status    string   `json:"status"`
	Priority  int      `json:"priority"`
	IssueType string   `json:"issue_type"`
	Labels    []string `json:"labels"`
	Parent    string   `json:"parent,omitempty"`
	// Assignee is left out when nobody holds the bead, except with full,
	// which sets a nil *string so that it is written as null.
	Assignee any `json:"assignee,omitempty"`
	// Left out of the reply unless full is asked for.
	*beadFullFields
}

// beadFullFields is what full: true adds, each null when empty.
type beadFullFields struct {
	Description *string    `json:"description"`
	CreatedAt   *time.Time `json:"created_at"`
	UpdatedAt   *time.Time `json:"updated_at"`
	DeferUntil  *time.Time `json:"defer_until"`
}

// defaultReadyLimit is how many ready beads list_beads shows without full,
// so the reply stays small enough for an agent to read.
const defaultReadyLimit = 100

func (s *Server) registerBeadRoutes() {
	s.mux.Handle("GET /api/v1/beads", s.requireAuth(http.HandlerFunc(s.handleListBeads)))
	s.mux.Handle("GET /api/v1/beads/{id}", s.requireAuth(http.HandlerFunc(s.handleShowBead)))
	s.mux.Handle("POST /api/v1/beads", s.requireAuth(http.HandlerFunc(s.handleCreateBead)))
	s.mux.Handle("POST /api/v1/beads/{id}/labels", s.requireAuth(http.HandlerFunc(s.handleAddBeadLabel)))
	s.mux.Handle("POST /api/v1/beads/{id}/notes", s.requireAuth(http.HandlerFunc(s.handleNoteBead)))
}

// beadsDatabase resolves the ?repo= of a bead request, or writes the refusal.
func (s *Server) beadsDatabase(w http.ResponseWriter, r *http.Request) (string, bool) {
	return s.beadsDatabaseOf(w, r, r.URL.Query().Get("repo"))
}

// beadsDatabaseOf resolves repo to its enrolled beads database, or writes the
// refusal.
func (s *Server) beadsDatabaseOf(w http.ResponseWriter, r *http.Request, repo string) (string, bool) {
	repo = strings.TrimSpace(repo)
	if owner, name, ok := strings.Cut(repo, "/"); !ok || owner == "" || name == "" {
		writeError(w, r, http.StatusBadRequest, "repo must be owner/name", "repo", nil)
		return "", false
	}
	if c := requestClient(r); c.scoped() && !c.allowsRepo(repo) {
		writeError(w, r, http.StatusForbidden, "this token may not use the beads of "+repo, "repo", nil)
		return "", false
	}
	db := s.resolveBeadsDir(repo)
	if db == "" {
		writeError(w, r, http.StatusNotFound, repo+" has no beads enrolled with Vapula: no stub under ~/agent-fleet/beads and no database for it on the shared beads server (run bd init in server mode, docs/beads.md)", "repo", nil)
		return "", false
	}
	return db, true
}

// handleListBeads lists a repository's beads: by default every bead that is
// not closed; ?ready=true only the ready ones; ?status= only that status.
// ?full=true adds beadFullFields and lifts defaultReadyLimit; a reply that
// leaves ready beads out says so in "truncated".
func (s *Server) handleListBeads(w http.ResponseWriter, r *http.Request) {
	db, ok := s.beadsDatabase(w, r)
	if !ok {
		return
	}
	bd := adapters.CLIBeadsClient{}
	status := strings.TrimSpace(r.URL.Query().Get("status"))
	ready := r.URL.Query().Get("ready") == "true"
	full := r.URL.Query().Get("full") == "true"
	var beads []adapters.SourceBead
	var err error
	if ready {
		beads, err = bd.ListEveryReady(r.Context(), db)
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
		item := beadListItem{ID: b.ID, Title: b.Title, Status: b.Status, Priority: b.Priority,
			IssueType: b.IssueType, Labels: b.Labels, Parent: b.Parent}
		if b.Assignee != "" {
			item.Assignee = b.Assignee
		}
		if full {
			item.Assignee = nullIfZero(b.Assignee)
			item.beadFullFields = &beadFullFields{Description: nullIfZero(b.Description),
				CreatedAt: nullIfZero(b.CreatedAt), UpdatedAt: nullIfZero(b.UpdatedAt), DeferUntil: b.DeferUntil}
		}
		out = append(out, item)
	}
	reply := map[string]any{"beads": out}
	if ready && !full && len(out) > defaultReadyLimit {
		reply["beads"] = out[:defaultReadyLimit]
		reply["truncated"] = fmt.Sprintf("%d of %d beads shown; full: true lists them all", defaultReadyLimit, len(out))
	}
	writeJSON(w, http.StatusOK, reply)
}

// nullIfZero is nil for an empty value, so it is written as null.
func nullIfZero[T comparable](v T) *T {
	var zero T
	if v == zero {
		return nil
	}
	return &v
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
		if full, _ := args["full"].(bool); full {
			q.Set("full", "true")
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
	case "create_bead":
		body := map[string]any{"repo": str("repo"), "title": str("title"), "description": args["description"],
			"issue_type": str("issue_type"), "parent": str("parent"), "labels": args["labels"]}
		if p, ok := args["priority"].(float64); ok {
			body["priority"] = int(p)
		}
		var out map[string]any
		if err := s.replay(outer, http.MethodPost, "/api/v1/beads", body, &out); err != nil {
			return nil, err
		}
		return out, nil
	case "add_label":
		id := str("id")
		if id == "" {
			return nil, errors.New("id is required")
		}
		var out map[string]any
		if err := s.replay(outer, http.MethodPost, "/api/v1/beads/"+url.PathEscape(id)+"/labels",
			map[string]any{"repo": str("repo"), "label": str("label")}, &out); err != nil {
			return nil, err
		}
		return out, nil
	case "note_bead":
		id := str("id")
		if id == "" {
			return nil, errors.New("id is required")
		}
		text, _ := args["text"].(string)
		var out map[string]any
		if err := s.replay(outer, http.MethodPost, "/api/v1/beads/"+url.PathEscape(id)+"/notes",
			map[string]any{"repo": str("repo"), "text": text}, &out); err != nil {
			return nil, err
		}
		return out, nil
	}
	return nil, errors.New("unknown bead tool " + name)
}

// beadText refuses a title, label or other one-line value with control
// characters, which bd would store and every reader would show as is.
func beadText(field, v string, required bool) string {
	switch {
	case required && strings.TrimSpace(v) == "":
		return field + " is required"
	case strings.IndexFunc(v, unicode.IsControl) >= 0:
		return field + " may not contain control characters"
	}
	return ""
}

// fleetMarkLabel reports whether a label hands a bead to the fleet at intake
// (intake/marks.go beadMarks): the plain fleet mark, an agent:<id> pin, or
// the older tier:local / fleet:intake marks that name an agent. The fleet's
// hold labels (fleet:held, fleet:failed, needs-owner) are not marks: they
// keep the fleet off a bead.
func fleetMarkLabel(label string) bool {
	l := strings.ToLower(strings.TrimSpace(label))
	if after, ok := strings.CutPrefix(l, "agent:"); ok && strings.TrimSpace(after) != "" {
		return true
	}
	return l == "fleet" || l == "tier:local" || l == "fleet:intake"
}

// firstFleetMark returns the first fleet mark in labels, or "". Each entry is
// also split on commas because bd create takes --labels=a,b and splits on
// commas, so a value like "order:1,fleet" would otherwise smuggle a fleet mark
// past the check.
func firstFleetMark(labels ...string) string {
	for _, raw := range labels {
		for _, part := range strings.Split(raw, ",") {
			if fleetMarkLabel(part) {
				return strings.TrimSpace(part)
			}
		}
	}
	return ""
}

// fleetMarkRefusal is why a token that may not submit jobs may not put label
// on a bead (vap-fhkk): marked work is fleet work, and such a token cannot
// start any. Marked beads are how a client hands the fleet work it cannot
// submit itself, whether by naming the mark or, through bd --parent, by
// inheriting it from a labelled bead.
func fleetMarkRefusal(label string) string {
	return "this token may not submit jobs, so it may not put the fleet mark " + strings.TrimSpace(label) + " on a bead"
}

// createBeadRequest is the body of POST /api/v1/beads.
type createBeadRequest struct {
	Repo        string   `json:"repo"`
	Title       string   `json:"title"`
	Description string   `json:"description"`
	Priority    *int     `json:"priority"`
	IssueType   string   `json:"issue_type"`
	Labels      []string `json:"labels"`
	Parent      string   `json:"parent"`
}

// beadIssueTypes are the types create_bead accepts: bd's built-in ones.
var beadIssueTypes = map[string]bool{"": true, "bug": true, "feature": true, "task": true, "epic": true,
	"chore": true, "decision": true, "spike": true, "story": true, "milestone": true}

// handleCreateBead files a bead in a repository's enrolled database. A token
// that may not submit jobs gets no fleet marks on it (vap-fhkk): the labels
// it names are checked up front, and whatever the new bead inherits from its
// parent through bd --parent is taken back off after creation.
func (s *Server) handleCreateBead(w http.ResponseWriter, r *http.Request) {
	var req createBeadRequest
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 1<<20)).Decode(&req); err != nil {
		writeError(w, r, http.StatusBadRequest, "body must be JSON: "+err.Error(), "", nil)
		return
	}
	refusal, field := beadText("title", req.Title, true), "title"
	for _, l := range req.Labels {
		if refusal == "" {
			refusal, field = beadText("label", l, true), "labels"
		}
	}
	if refusal == "" {
		refusal, field = beadText("parent", req.Parent, false), "parent"
	}
	if refusal == "" && strings.IndexFunc(req.Description, func(c rune) bool {
		return unicode.IsControl(c) && c != '\n' && c != '\t' && c != '\r'
	}) >= 0 {
		refusal, field = "description may not contain control characters other than newlines and tabs", "description"
	}
	if refusal == "" && !beadIssueTypes[req.IssueType] {
		refusal, field = "issue_type must be one of bug, feature, task, epic, chore, decision, spike, story, milestone", "issue_type"
	}
	if refusal == "" && req.Priority != nil && (*req.Priority < 0 || *req.Priority > 4) {
		refusal, field = "priority must be 0 to 4", "priority"
	}
	if refusal != "" {
		writeError(w, r, http.StatusBadRequest, refusal, field, nil)
		return
	}
	maySubmit := requestClient(r).maySubmitJobs()
	if !maySubmit {
		if mark := firstFleetMark(req.Labels...); mark != "" {
			writeError(w, r, http.StatusForbidden, fleetMarkRefusal(mark), "labels", nil)
			return
		}
	}
	db, ok := s.beadsDatabaseOf(w, r, req.Repo)
	if !ok {
		return
	}
	parent := strings.TrimSpace(req.Parent)
	bd := adapters.CLIBeadsClient{}
	id, err := bd.Create(r.Context(), db, adapters.NewBead{Title: strings.TrimSpace(req.Title), Description: req.Description,
		IssueType: req.IssueType, Priority: req.Priority, Labels: req.Labels, Parent: parent})
	if err != nil {
		writeError(w, r, http.StatusBadGateway, err.Error(), "", nil)
		return
	}
	b, err := bd.Get(r.Context(), db, id)
	if err != nil {
		if !maySubmit && parent != "" {
			writeError(w, r, http.StatusBadGateway, "bead "+id+" was created under "+parent+" but its inherited labels could not be checked: "+err.Error()+"; check and remove any fleet marks before the fleet can pick the bead up", "labels", nil)
			return
		}
		writeJSON(w, http.StatusCreated, map[string]any{"id": id})
		return
	}
	// bd --parent gives the child its parent's labels, the fleet's marks among
	// them: a token that may not submit jobs must not receive the fleet through
	// a parent it picked, so any fleet mark on the new bead comes back off
	// before the bead is returned (vap-fhkk).
	if !maySubmit {
		stripped := false
		var failed []string
		var firstErr error
		for _, l := range b.Labels {
			if !fleetMarkLabel(l) {
				continue
			}
			if err := bd.RemoveLabel(r.Context(), db, id, l); err != nil {
				failed = append(failed, l)
				if firstErr == nil {
					firstErr = err
				}
				continue
			}
			stripped = true
		}
		if len(failed) > 0 {
			writeError(w, r, http.StatusBadGateway, "bead "+id+" was created but the inherited label "+strings.Join(failed, ", ")+" could not be taken off it: "+firstErr.Error()+"; take it off before the fleet can pick the bead up", "labels", nil)
			return
		}
		if stripped {
			if b, err = bd.Get(r.Context(), db, id); err != nil {
				writeJSON(w, http.StatusCreated, map[string]any{"id": id})
				return
			}
		}
	}
	writeJSON(w, http.StatusCreated, b)
}

// handleAddBeadLabel adds one label to a bead.
func (s *Server) handleAddBeadLabel(w http.ResponseWriter, r *http.Request) {
	var req struct {
		Repo  string `json:"repo"`
		Label string `json:"label"`
	}
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 1<<16)).Decode(&req); err != nil {
		writeError(w, r, http.StatusBadRequest, "body must be JSON: "+err.Error(), "", nil)
		return
	}
	if refusal := beadText("label", req.Label, true); refusal != "" {
		writeError(w, r, http.StatusBadRequest, refusal, "label", nil)
		return
	}
	// The same rule as create_bead (vap-fhkk): a token that may not submit
	// jobs may not hand work to the fleet by labelling a bead for it.
	if c := requestClient(r); !c.maySubmitJobs() {
		if mark := firstFleetMark(req.Label); mark != "" {
			writeError(w, r, http.StatusForbidden, fleetMarkRefusal(mark), "label", nil)
			return
		}
	}
	db, ok := s.beadsDatabaseOf(w, r, req.Repo)
	if !ok {
		return
	}
	bd := adapters.CLIBeadsClient{}
	id := r.PathValue("id")
	if _, err := bd.Get(r.Context(), db, id); err != nil {
		writeError(w, r, http.StatusNotFound, err.Error(), "id", nil)
		return
	}
	if err := bd.AddLabel(r.Context(), db, id, strings.TrimSpace(req.Label)); err != nil {
		writeError(w, r, http.StatusBadGateway, err.Error(), "", nil)
		return
	}
	b, err := bd.Get(r.Context(), db, id)
	if err != nil {
		writeJSON(w, http.StatusOK, map[string]any{"id": id})
		return
	}
	writeJSON(w, http.StatusOK, b)
}

// maxBeadNote caps one note_bead text: a timestamped line or a short
// paragraph, not a document.
const maxBeadNote = 2048

// beadNoteText is why text may not be appended as a note ("" when it may):
// it must be non-empty, at most maxBeadNote bytes, and free of control
// characters other than newlines and tabs.
func beadNoteText(text string) string {
	switch {
	case strings.TrimSpace(text) == "":
		return "text is required"
	case len(text) > maxBeadNote:
		return fmt.Sprintf("text is %d bytes; a note may be up to %d", len(text), maxBeadNote)
	case strings.IndexFunc(text, func(c rune) bool { return unicode.IsControl(c) && c != '\n' && c != '\t' }) >= 0:
		return "text may not contain control characters other than newlines and tabs"
	}
	return ""
}

// handleNoteBead appends text to a bead's notes (bd update --append-notes),
// and returns the bead. The same rules as add_label: may_write_beads for a
// scoped client (guardScope), only its own repositories, and only an
// enrolled one.
func (s *Server) handleNoteBead(w http.ResponseWriter, r *http.Request) {
	var req struct {
		Repo string `json:"repo"`
		Text string `json:"text"`
	}
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 1<<16)).Decode(&req); err != nil {
		writeError(w, r, http.StatusBadRequest, "body must be JSON: "+err.Error(), "", nil)
		return
	}
	if refusal := beadNoteText(req.Text); refusal != "" {
		writeError(w, r, http.StatusBadRequest, refusal, "text", nil)
		return
	}
	db, ok := s.beadsDatabaseOf(w, r, req.Repo)
	if !ok {
		return
	}
	bd := adapters.CLIBeadsClient{}
	id := r.PathValue("id")
	if _, err := bd.Get(r.Context(), db, id); err != nil {
		writeError(w, r, http.StatusNotFound, err.Error(), "id", nil)
		return
	}
	if err := bd.Note(r.Context(), db, id, req.Text); err != nil {
		writeError(w, r, http.StatusBadGateway, err.Error(), "", nil)
		return
	}
	b, err := bd.Get(r.Context(), db, id)
	if err != nil {
		writeJSON(w, http.StatusOK, map[string]any{"id": id})
		return
	}
	writeJSON(w, http.StatusOK, b)
}
