package server

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"time"
	"unicode"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// Shared Beads claims through the coordinator (vap-ygek.8.1; ported from the
// retired Python server's /api/v1/coordination/beads routes; spec:
// controller/docs/coordination-api.md "Shared Beads claims"). A principal
// with beads:claim and its own beads_actor reads, claims and heartbeats the
// beads of the repository its session is registered to, in that
// repository's enrolled shared database. A claim changes who owns a bead, so
// every doubt answers an error rather than a guess: only a literal [] from bd
// means nothing was ready, and a claim whose outcome is unknown stays
// pending, blocking the principal's next claim, until it is resolved.

// coordExcludedLabels are the labels whose beads a coordination claim never
// takes: failed, the owner's, waiting on another database, not yet started
// by the owner, and held back from the fleet.
var coordExcludedLabels = []string{"fleet:failed", "human", "fleet:waiting", "plan:pending", "fleet:held"}

var (
	coordBeadIDRe       = regexp.MustCompile(`^[A-Za-z0-9_.][A-Za-z0-9_.-]{0,127}$`)
	coordRequestTokenRe = regexp.MustCompile(`^[0-9a-f]{32}$`)
)

// coordClaimTimeout bounds one bd call of a claim; it runs detached from the
// request, so a caller that hangs up cannot cut a claim short.
const coordClaimTimeout = 30 * time.Second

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
	sess  *coordV1Session
	actor string
	repo  string
	dir   string // the repository's enrolled Beads stub
	db    string // its database
	ref   string // a claim's clientRef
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

	s.mux.HandleFunc("POST /api/v1/coordination/beads/claim", func(w http.ResponseWriter, r *http.Request) {
		s.handleCoordBeadClaim(w, r, cv)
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
	if !ok || !p.allows(scopeBeadsClaim) || strings.TrimSpace(p.BeadsActor) == "" || cv.actorShared(p) {
		writeCoordError(w, r, http.StatusForbidden, "BEADS_NOT_ALLOWED", "Beads access not allowed")
		return coordBeadsCall{}, false
	}
	var repo, ref string
	if write {
		var body map[string]json.RawMessage
		if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4096)).Decode(&body); err != nil {
			writeError(w, r, http.StatusBadRequest, "invalid JSON", "", nil)
			return coordBeadsCall{}, false
		}
		want := 1
		if _, claim := body["clientRef"]; claim && strings.HasSuffix(r.URL.Path, "/claim") {
			want = 2
		}
		if len(body) != want || json.Unmarshal(body["repository"], &repo) != nil {
			writeError(w, r, http.StatusBadRequest, "invalid Beads request", "", nil)
			return coordBeadsCall{}, false
		}
		if want == 2 {
			if json.Unmarshal(body["clientRef"], &ref) != nil || !coordPrintable(ref, 128) {
				writeError(w, r, http.StatusBadRequest, "invalid clientRef", "clientRef", nil)
				return coordBeadsCall{}, false
			}
		} else if strings.HasSuffix(r.URL.Path, "/claim") {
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
	if !p.mayUseRepo(repo) {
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
	return coordBeadsCall{sess: sess, actor: p.BeadsActor, repo: repo, dir: dir, db: decl.db, ref: ref}, true
}

// actorShared reports whether another principal has p's Beads actor: two
// principals claiming as one assignee could not tell their claims apart.
func (c *coordV1State) actorShared(p CoordPrincipalSpec) bool {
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

// coordClaimReceipt reads the receipt bd stored with a claim made under
// token: its request_id, actor and issue_id, or nil when there is none.
func (s *Server) coordClaimReceipt(ctx context.Context, dir, token string) (map[string]any, error) {
	if !coordRequestTokenRe.MatchString(token) {
		return nil, nil
	}
	raw, err := s.coordBeads.RunAs(ctx, dir, "", "sql", "SELECT value FROM metadata WHERE `key` = 'claim.receipt."+token+"'", "--json")
	if err != nil {
		return nil, err
	}
	var rows []map[string]any
	if strings.TrimSpace(string(raw)) != "" {
		if err := json.Unmarshal(raw, &rows); err != nil {
			return nil, errors.New("invalid Beads claim receipt")
		}
	}
	if len(rows) > 1 {
		return nil, errors.New("invalid Beads claim receipt")
	}
	if len(rows) == 0 {
		return nil, nil
	}
	value, _ := rows[0]["value"].(string)
	var receipt map[string]any
	if err := json.Unmarshal([]byte(value), &receipt); err != nil || receipt == nil {
		return nil, errors.New("invalid Beads claim receipt")
	}
	return receipt, nil
}

// receiptMatches is whether receipt proves a claim of beadID ("" for any)
// under token by actor.
func receiptMatches(receipt map[string]any, token, actor, beadID string) bool {
	if receipt == nil || receipt["request_id"] != token || receipt["actor"] != actor {
		return false
	}
	id, _ := receipt["issue_id"].(string)
	return id != "" && (beadID == "" || id == beadID)
}

func heldBy(row map[string]any, beadID, actor string) bool {
	return row != nil && row["id"] == beadID && row["status"] == "in_progress" && row["assignee"] == actor
}

func (s *Server) handleCoordBeadClaim(w http.ResponseWriter, r *http.Request, cv *coordV1State) {
	c, ok := s.coordBeadsBegin(w, r, cv, true)
	if !ok {
		return
	}
	ref := c.ref
	// The claim and its record run to the end even if the caller hangs up.
	ctx := context.WithoutCancel(r.Context())
	uncertain := func(status int, msg string) {
		writeCoordError(w, r, status, "CLAIM_UNCERTAIN", msg)
	}
	decision, prior, err := s.store.CoordClaimInspect(ctx, c.sess.PrincipalID, ref, c.repo, c.actor)
	if err != nil {
		uncertain(http.StatusServiceUnavailable, "claim ledger unavailable")
		return
	}
	if decision == store.ClaimEligible {
		// Beads must be reachable before a reservation is made; a reservation
		// another request made meanwhile is preferred over a probe error.
		if _, perr := s.coordBeads.RunAs(ctx, c.dir, "", "sql", "SELECT 1", "--json"); perr != nil {
			decision, prior, err = s.store.CoordClaimInspect(ctx, c.sess.PrincipalID, ref, c.repo, c.actor)
			if err != nil || decision == store.ClaimEligible {
				uncertain(http.StatusServiceUnavailable, "origin Beads unavailable")
				return
			}
		} else {
			decision, prior, err = s.store.CoordClaimBegin(ctx, store.CoordClaim{
				PrincipalID: c.sess.PrincipalID, ClientRef: ref, Repo: c.repo, SessionID: c.sess.SessionID,
				Actor: c.actor, DatabaseName: c.db,
			}, time.Now())
			if err != nil {
				uncertain(http.StatusServiceUnavailable, "claim reservation unavailable")
				return
			}
		}
	}
	switch decision {
	case store.ClaimConflict:
		writeCoordError(w, r, http.StatusConflict, "CLIENT_REF_CONFLICT", "clientRef already used")
		return
	case store.ClaimPendingOther:
		uncertain(http.StatusConflict, "prior claim outcome needs reconciliation")
		return
	case store.ClaimCreated:
		s.coordClaimNew(ctx, w, r, c, ref, prior)
		return
	}
	// Replayed.
	if prior.DatabaseName != c.db {
		writeCoordError(w, r, http.StatusConflict, "CLIENT_REF_CONFLICT", "Beads database changed since claim")
		return
	}
	if prior.State == store.CoordClaimPending {
		receipt, err := s.coordClaimReceipt(ctx, c.dir, prior.RequestToken)
		if err != nil || !receiptMatches(receipt, prior.RequestToken, c.actor, "") {
			uncertain(http.StatusConflict, "prior claim outcome needs reconciliation")
			return
		}
		id := receipt["issue_id"].(string)
		if err := s.store.CoordClaimFinish(ctx, c.sess.PrincipalID, ref, store.CoordClaimClaimed, id, time.Now()); err != nil {
			uncertain(http.StatusServiceUnavailable, "claim ledger unavailable")
			return
		}
		prior.State, prior.BeadID = store.CoordClaimClaimed, id
	}
	if prior.State == store.CoordClaimEmpty {
		writeJSON(w, http.StatusOK, map[string]any{"bead": nil, "created": false})
		return
	}
	raw, err := s.coordBeads.RunAs(ctx, c.dir, "", "show", prior.BeadID, "--json")
	if err != nil {
		writeCoordError(w, r, http.StatusServiceUnavailable, "BEADS_UNAVAILABLE", "origin Beads unavailable")
		return
	}
	rows, err := decodeBeadRows(raw)
	if err != nil || len(rows) == 0 || !heldBy(rows[0], prior.BeadID, c.actor) {
		writeCoordError(w, r, http.StatusConflict, "CLAIM_NO_LONGER_HELD", "claim no longer held")
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"bead": coordBeadView(rows[0]), "created": false})
}

// coordClaimNew runs the claim the ledger just reserved under res's token
// and records what it took. Anything bd answers that does not prove the
// outcome leaves the reservation pending and answers CLAIM_UNCERTAIN.
func (s *Server) coordClaimNew(ctx context.Context, w http.ResponseWriter, r *http.Request, c coordBeadsCall, ref string, res *store.CoordClaim) {
	uncertain := func(msg string) {
		writeCoordError(w, r, http.StatusServiceUnavailable, "CLAIM_UNCERTAIN", msg)
	}
	if res == nil || !coordRequestTokenRe.MatchString(res.RequestToken) || res.DatabaseName != c.db {
		uncertain("claim reservation unavailable")
		return
	}
	cctx, cancel := context.WithTimeout(ctx, coordClaimTimeout)
	defer cancel()
	raw, err := s.coordBeads.RunAs(cctx, c.dir, c.actor, "ready", "--claim", "--exclude-type", "epic",
		"--exclude-label", strings.Join(coordExcludedLabels, ","), "--claim-request-id", res.RequestToken, "--json")
	if err != nil {
		uncertain("origin Beads unavailable")
		return
	}
	// Only an explicit [] means nothing was ready: an empty reply may follow
	// a committed claim.
	if strings.TrimSpace(string(raw)) == "" {
		uncertain("empty claim reply")
		return
	}
	rows, err := decodeStrictBeadRows(raw)
	if err != nil || len(rows) > 1 {
		uncertain("invalid claim result")
		return
	}
	var row map[string]any
	state, beadID := store.CoordClaimEmpty, ""
	if len(rows) == 1 {
		row = rows[0]
		beadID, _ = row["id"].(string)
		if !heldBy(row, beadID, c.actor) {
			uncertain("invalid claim result")
			return
		}
		receipt, err := s.coordClaimReceipt(ctx, c.dir, res.RequestToken)
		if err != nil || !receiptMatches(receipt, res.RequestToken, c.actor, beadID) {
			uncertain("claim receipt unavailable")
			return
		}
		state = store.CoordClaimClaimed
	}
	if err := s.store.CoordClaimFinish(ctx, c.sess.PrincipalID, ref, state, beadID, time.Now()); err != nil {
		uncertain("claim ledger unavailable")
		return
	}
	var bead any
	if row != nil {
		bead = coordBeadView(row)
	}
	writeJSON(w, http.StatusOK, map[string]any{"bead": bead, "created": true})
}
