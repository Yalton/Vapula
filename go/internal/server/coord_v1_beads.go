package server

import (
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"unicode"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/hostconfig"
)

// Shared Beads through the coordinator (vap-ygek.8.1; spec:
// controller/docs/coordination-api.md "Shared Beads"). A principal with
// beads:claim and its own beads_actor reads and heartbeats the beads of the
// repository its session is registered to, in that repository's enrolled
// shared database. The coordinator claims nothing: an agent claims with bd.

// coordExcludedLabels are the labels whose beads the ready list leaves out:
// failed, the owner's, waiting on another database, not yet started by the
// owner, and held back from the fleet.
var coordExcludedLabels = []string{"fleet:failed", "human", "fleet:waiting", "plan:pending", "fleet:held"}

var coordBeadIDRe = regexp.MustCompile(`^[A-Za-z0-9_.][A-Za-z0-9_.-]{0,127}$`)

func coordBeadView(row map[string]any) map[string]any {
	title, _ := row["title"].(string)
	status, _ := row["status"].(string)
	var assignee any
	if a, _ := row["assignee"].(string); a != "" {
		assignee = a
	}
	return map[string]any{"beadId": row["id"], "title": title, "status": status, "assignee": assignee}
}

func writeCoordError(w http.ResponseWriter, r *http.Request, status int, code, msg string) {
	writeJSON(w, status, map[string]any{"error": msg, "code": code, "request_id": adapters.RequestIDFromContext(r.Context())})
}

// coordBeadsCall is one checked request to the Beads routes.
type coordBeadsCall struct {
	actor string
	dir   string // the repository's enrolled Beads stub
}

func (s *Server) registerCoordV1BeadRoutes(cv *coordV1State) {
	s.mux.HandleFunc("GET /api/v1/coordination/beads/ready", func(w http.ResponseWriter, r *http.Request) {
		c, ok := s.coordBeadsBegin(w, r, cv, false)
		if !ok {
			return
		}
		rows, ok := s.coordBeadsRows(w, r, c, "ready", "--exclude-type", "epic", "--exclude-label", strings.Join(coordExcludedLabels, ","), "--json")
		if !ok {
			return
		}
		out := make([]map[string]any, 0, len(rows))
		for _, row := range rows {
			out = append(out, coordBeadView(row))
		}
		writeJSON(w, http.StatusOK, map[string]any{"beads": out})
	})

	s.mux.HandleFunc("GET /api/v1/coordination/beads/{id}", func(w http.ResponseWriter, r *http.Request) {
		id := r.PathValue("id")
		if !coordBeadIDRe.MatchString(id) {
			writeCoordError(w, r, http.StatusNotFound, "BEAD_UNAVAILABLE", "Bead unavailable")
			return
		}
		c, ok := s.coordBeadsBegin(w, r, cv, false)
		if !ok {
			return
		}
		rows, ok := s.coordBeadsRows(w, r, c, "show", id, "--json")
		if !ok {
			return
		}
		if len(rows) == 0 || rows[0]["id"] != id {
			writeCoordError(w, r, http.StatusNotFound, "BEAD_UNAVAILABLE", "Bead unavailable")
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"bead": coordBeadView(rows[0])})
	})

	s.mux.HandleFunc("POST /api/v1/coordination/beads/{id}/heartbeat", func(w http.ResponseWriter, r *http.Request) {
		id := r.PathValue("id")
		if !coordBeadIDRe.MatchString(id) {
			writeCoordError(w, r, http.StatusConflict, "BEAD_NOT_HELD", "Bead claim not held")
			return
		}
		c, ok := s.coordBeadsBegin(w, r, cv, true)
		if !ok {
			return
		}
		if _, err := s.coordBeads.RunAs(r.Context(), c.dir, c.actor, "heartbeat", id); err != nil {
			writeCoordError(w, r, http.StatusConflict, "BEAD_NOT_HELD", "Bead claim not held")
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true})
	})
}

// coordBeadsBegin authenticates and checks a Beads request: the session and
// its principal's beads:claim scope and actor, the repository (the query's
// for a read, the body's for a write; exactly the keys allowed), the
// session being registered to it, its enrolled database and, for a write,
// Vapula's push access. It writes the refusal itself.
func (s *Server) coordBeadsBegin(w http.ResponseWriter, r *http.Request, cv *coordV1State, write bool) (coordBeadsCall, bool) {
	sess, ok := cv.authSession(r)
	if !ok {
		writeError(w, r, http.StatusUnauthorized, "a valid bearer token is required", "", nil)
		return coordBeadsCall{}, false
	}
	p, ok := cv.principalOf(sess)
	if !ok || !p.Allows(hostconfig.ScopeBeadsClaim) || strings.TrimSpace(p.BeadsActor) == "" || cv.actorShared(p) {
		writeCoordError(w, r, http.StatusForbidden, "BEADS_NOT_ALLOWED", "Beads access not allowed")
		return coordBeadsCall{}, false
	}
	var repo string
	if write {
		var body map[string]json.RawMessage
		if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4096)).Decode(&body); err != nil {
			writeError(w, r, http.StatusBadRequest, "invalid JSON", "", nil)
			return coordBeadsCall{}, false
		}
		if len(body) != 1 || json.Unmarshal(body["repository"], &repo) != nil {
			writeError(w, r, http.StatusBadRequest, "invalid Beads request", "", nil)
			return coordBeadsCall{}, false
		}
	} else {
		q := r.URL.Query()
		if len(q) != 1 || len(q["repository"]) != 1 {
			writeError(w, r, http.StatusBadRequest, "repository required", "repository", nil)
			return coordBeadsCall{}, false
		}
		repo = q.Get("repository")
	}
	if owner, name, ok := strings.Cut(repo, "/"); !ok || owner == "" || name == "" || strings.Contains(name, "/") {
		writeError(w, r, http.StatusBadRequest, "repository must be owner/name", "repository", nil)
		return coordBeadsCall{}, false
	}
	if !p.MayUseRepo(repo) {
		writeRepoError(w, r, repo)
		return coordBeadsCall{}, false
	}
	if sess.Repository != repo {
		writeCoordError(w, r, http.StatusForbidden, "REPOSITORY_UNAVAILABLE", "repository unavailable")
		return coordBeadsCall{}, false
	}
	decl := s.declaredFleet(repo)
	if decl.unread {
		writeCoordError(w, r, http.StatusServiceUnavailable, "BEADS_UNAVAILABLE", "origin Beads unavailable")
		return coordBeadsCall{}, false
	}
	if decl.db == "" {
		writeCoordError(w, r, http.StatusConflict, "BEADS_NOT_ENROLLED", "origin Beads not enrolled")
		return coordBeadsCall{}, false
	}
	dir, err := s.coordBeadsStub(repo, decl.db)
	if err != nil {
		writeCoordError(w, r, http.StatusConflict, "BEADS_NOT_ENROLLED", "Beads database not enrolled")
		return coordBeadsCall{}, false
	}
	if write {
		owner, name, _ := strings.Cut(repo, "/")
		pc, ok := s.forge.(adapters.PushChecker)
		if !ok {
			writeCoordError(w, r, http.StatusForbidden, "REPOSITORY_UNAVAILABLE", "repository unavailable")
			return coordBeadsCall{}, false
		}
		if can, err := pc.CanPush(r.Context(), owner, name); err != nil || !can {
			writeCoordError(w, r, http.StatusForbidden, "REPOSITORY_UNAVAILABLE", "repository unavailable")
			return coordBeadsCall{}, false
		}
	}
	return coordBeadsCall{actor: p.BeadsActor, dir: dir}, true
}

// actorShared reports whether another principal has p's Beads actor: two
// principals claiming as one assignee could not tell their claims apart.
func (c *coordV1State) actorShared(p hostconfig.CoordPrincipalSpec) bool {
	c.mu.RLock()
	defer c.mu.RUnlock()
	for id, other := range c.principalIDs {
		if id != p.ID && strings.TrimSpace(other.BeadsActor) == strings.TrimSpace(p.BeadsActor) {
			return true
		}
	}
	return false
}

func coordPrintable(v string, max int) bool {
	if v == "" || len(v) > max {
		return false
	}
	for _, r := range v {
		if !unicode.IsPrint(r) {
			return false
		}
	}
	return true
}

// coordBeadsStub is the stub workspace for database db, which must be a
// server-mode stub naming db: never a stub found by the repository's name.
func (s *Server) coordBeadsStub(repo, db string) (string, error) {
	root := s.coordBeadsRoot
	if root == "" {
		home, err := os.UserHomeDir()
		if err != nil {
			return "", err
		}
		root = filepath.Join(home, "agent-fleet", "beads")
	}
	dir := stubForDatabase(root, db)
	if dir == "" {
		_, name, _ := strings.Cut(repo, "/")
		dir = beadsDirForDatabase(root, name, db)
	}
	if dir == "" {
		return "", errors.New("no stub for " + db)
	}
	meta, err := readStubMetadata(dir)
	if err != nil || meta["dolt_mode"] != "server" || meta["dolt_database"] != db {
		return "", errors.New("stub does not name " + db)
	}
	return dir, nil
}

// coordBeadsRows runs a read and decodes its rows, each with a string id;
// it writes BEADS_UNAVAILABLE itself.
func (s *Server) coordBeadsRows(w http.ResponseWriter, r *http.Request, c coordBeadsCall, args ...string) ([]map[string]any, bool) {
	raw, err := s.coordBeads.RunAs(r.Context(), c.dir, "", args...)
	if err != nil {
		writeCoordError(w, r, http.StatusServiceUnavailable, "BEADS_UNAVAILABLE", "origin Beads unavailable")
		return nil, false
	}
	rows, err := decodeBeadRows(raw)
	if err != nil {
		writeCoordError(w, r, http.StatusServiceUnavailable, "BEADS_UNAVAILABLE", "invalid Beads response")
		return nil, false
	}
	return rows, true
}

// decodeBeadRows reads bd's JSON list; an empty reply reads as no rows.
func decodeBeadRows(raw []byte) ([]map[string]any, error) {
	if len(strings.TrimSpace(string(raw))) == 0 {
		return nil, nil
	}
	return decodeStrictBeadRows(raw)
}

// decodeStrictBeadRows reads bd's JSON list, each row an object with a
// string id; anything else is an error.
func decodeStrictBeadRows(raw []byte) ([]map[string]any, error) {
	var rows []map[string]any
	if err := json.Unmarshal(raw, &rows); err != nil || rows == nil && strings.TrimSpace(string(raw)) != "[]" {
		return nil, errors.New("invalid Beads response")
	}
	for _, row := range rows {
		if id, _ := row["id"].(string); id == "" {
			return nil, errors.New("invalid Beads response")
		}
	}
	return rows, nil
}

func heldBy(row map[string]any, beadID, actor string) bool {
	return row != nil && row["id"] == beadID && row["status"] == "in_progress" && row["assignee"] == actor
}
