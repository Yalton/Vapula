package server

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"regexp"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/store"
)

// Delegation offers (vap-ygek.8.2), ported from the retired Python
// coordinator: the holder of a shared bead offers it to another live
// session, which can read and decline the offer. Accepting (moving the
// bead) and publishing the recipient's work are not ported yet and answer
// 501 UNSUPPORTED, never a success that changed nothing.

var (
	coordSessionIDRe    = regexp.MustCompile(`^cs-[0-9a-f]+$`)
	coordDelegationIDRe = regexp.MustCompile(`^cd-[0-9a-f]+$`)
)

func coordDelegationView(d *store.CoordDelegation) map[string]any {
	return map[string]any{
		"delegationId": d.ID, "repository": d.Repo, "beadId": d.BeadID,
		"from":  map[string]any{"agentId": d.SenderPrincipal, "sessionId": d.SenderSession},
		"to":    map[string]any{"agentId": d.ReceiverPrincipal, "sessionId": d.ReceiverSession},
		"state": d.State, "reason": d.Reason, "errorCode": nil,
		"expiresAt": d.ExpiresAt.UTC().Format(time.RFC3339),
	}
}

func (s *Server) registerCoordV1DelegationRoutes(cv *coordV1State) {
	s.mux.HandleFunc("POST /api/v1/coordination/delegations", func(w http.ResponseWriter, r *http.Request) {
		s.handleCoordDelegationOffer(w, r, cv)
	})
	s.mux.HandleFunc("GET /api/v1/coordination/delegations/{id}", func(w http.ResponseWriter, r *http.Request) {
		_, d, ok := s.coordDelegationFor(w, r, cv)
		if !ok {
			return
		}
		// The recipient's publication is not ported yet (vap-ygek.8.4).
		view := coordDelegationView(d)
		view["publication"] = nil
		writeJSON(w, http.StatusOK, view)
	})
	s.mux.HandleFunc("POST /api/v1/coordination/delegations/{id}/decline", func(w http.ResponseWriter, r *http.Request) {
		sess, d, ok := s.coordDelegationFor(w, r, cv)
		if !ok || !coordRecipientOnly(w, r, cv, sess, d) {
			return
		}
		outcome, changed, err := s.store.CoordDelegationTransition(context.WithoutCancel(r.Context()), d.ID, sess.SessionID, store.DelegationDeclined, time.Now())
		if err != nil {
			writeCoordError(w, r, http.StatusServiceUnavailable, "DELEGATION_UNAVAILABLE", "delegation store unavailable")
			return
		}
		if outcome != store.DelegationChanged && outcome != store.DelegationReplayed {
			writeCoordError(w, r, http.StatusConflict, "OFFER_UNAVAILABLE", "offer unavailable")
			return
		}
		writeJSON(w, http.StatusOK, coordDelegationView(changed))
	})
	for _, action := range []string{"accept", "publish"} {
		s.mux.HandleFunc("POST /api/v1/coordination/delegations/{id}/"+action, func(w http.ResponseWriter, r *http.Request) {
			sess, d, ok := s.coordDelegationFor(w, r, cv)
			if !ok || !coordRecipientOnly(w, r, cv, sess, d) {
				return
			}
			writeCoordError(w, r, http.StatusNotImplemented, "UNSUPPORTED", "delegation "+action+" is not supported yet; the offer is unchanged")
		})
	}
}

// coordDelegationFor authenticates the request and loads its offer, which
// only the offer's sender and recipient sessions may see.
func (s *Server) coordDelegationFor(w http.ResponseWriter, r *http.Request, cv *coordV1State) (*coordV1Session, *store.CoordDelegation, bool) {
	sess, ok := cv.authSession(r)
	if !ok {
		writeError(w, r, http.StatusUnauthorized, "a valid bearer token is required", "", nil)
		return nil, nil, false
	}
	id := r.PathValue("id")
	if !coordDelegationIDRe.MatchString(id) {
		writeCoordError(w, r, http.StatusNotFound, "DELEGATION_UNAVAILABLE", "delegation unavailable")
		return nil, nil, false
	}
	d, err := s.store.CoordDelegationGet(r.Context(), id, time.Now())
	if err != nil {
		writeCoordError(w, r, http.StatusServiceUnavailable, "DELEGATION_UNAVAILABLE", "delegation store unavailable")
		return nil, nil, false
	}
	p, known := cv.principalOf(sess)
	if d == nil || !known || (sess.SessionID != d.SenderSession && sess.SessionID != d.ReceiverSession) || !p.MayUseRepo(d.Repo) {
		writeCoordError(w, r, http.StatusNotFound, "DELEGATION_UNAVAILABLE", "delegation unavailable")
		return nil, nil, false
	}
	return sess, d, true
}

func coordRecipientOnly(w http.ResponseWriter, r *http.Request, cv *coordV1State, sess *coordV1Session, d *store.CoordDelegation) bool {
	if p, ok := cv.principalOf(sess); !ok || sess.SessionID != d.ReceiverSession || !p.Allows(hostconfig.ScopeDelegTake) {
		writeCoordError(w, r, http.StatusForbidden, "RECIPIENT_ONLY", "only the recipient may do this")
		return false
	}
	return true
}

type coordOfferBody struct {
	Repository  string `json:"repository"`
	BeadID      string `json:"beadId"`
	ToSessionID string `json:"toSessionId"`
	Reason      string `json:"reason"`
	ClientRef   string `json:"clientRef"`
}

// readCoordOffer decodes an offer with exactly its five string keys.
func readCoordOffer(w http.ResponseWriter, r *http.Request) (coordOfferBody, bool) {
	var raw map[string]json.RawMessage
	var b coordOfferBody
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 16<<10)).Decode(&raw); err != nil {
		writeError(w, r, http.StatusBadRequest, "invalid JSON", "", nil)
		return b, false
	}
	fields := map[string]*string{"repository": &b.Repository, "beadId": &b.BeadID, "toSessionId": &b.ToSessionID, "reason": &b.Reason, "clientRef": &b.ClientRef}
	if len(raw) != len(fields) {
		writeError(w, r, http.StatusBadRequest, "invalid delegation offer", "", nil)
		return b, false
	}
	for k, dst := range fields {
		v, ok := raw[k]
		if !ok || json.Unmarshal(v, dst) != nil {
			writeError(w, r, http.StatusBadRequest, "invalid delegation offer", k, nil)
			return b, false
		}
	}
	b.Reason = strings.TrimSpace(b.Reason)
	if !coordBeadIDRe.MatchString(b.BeadID) || !coordSessionIDRe.MatchString(b.ToSessionID) ||
		b.Reason == "" || len(b.Reason) > 4000 || !coordPrintable(b.ClientRef, 128) {
		writeError(w, r, http.StatusBadRequest, "invalid delegation offer", "", nil)
		return b, false
	}
	return b, true
}

func (s *Server) handleCoordDelegationOffer(w http.ResponseWriter, r *http.Request, cv *coordV1State) {
	sess, ok := cv.authSession(r)
	if !ok {
		writeError(w, r, http.StatusUnauthorized, "a valid bearer token is required", "", nil)
		return
	}
	sender, ok := cv.principalOf(sess)
	if !ok || !sender.Allows(hostconfig.ScopeDelegOffer) || strings.TrimSpace(sender.BeadsActor) == "" || cv.actorShared(sender) {
		writeCoordError(w, r, http.StatusForbidden, "DELEGATION_NOT_ALLOWED", "delegation not allowed")
		return
	}
	b, ok := readCoordOffer(w, r)
	if !ok {
		return
	}
	repo := b.Repository
	if owner, name, ok := strings.Cut(repo, "/"); !ok || owner == "" || name == "" || strings.Contains(name, "/") {
		writeError(w, r, http.StatusBadRequest, "repository must be owner/name", "repository", nil)
		return
	}
	if !sender.MayUseRepo(repo) {
		writeRepoError(w, r, repo)
		return
	}
	if sess.Repository != repo {
		writeCoordError(w, r, http.StatusForbidden, "REPOSITORY_UNAVAILABLE", "repository unavailable")
		return
	}
	sum := sha256.New()
	_ = json.NewEncoder(sum).Encode([]string{repo, b.BeadID, b.ToSessionID, b.Reason})
	fingerprint := hex.EncodeToString(sum.Sum(nil))
	ctx := context.WithoutCancel(r.Context())

	old, err := s.store.CoordDelegationByRef(ctx, sender.ID, b.ClientRef, time.Now())
	if err != nil {
		writeCoordError(w, r, http.StatusServiceUnavailable, "DELEGATION_UNAVAILABLE", "delegation store unavailable")
		return
	}
	if old != nil {
		if old.Fingerprint != fingerprint {
			writeCoordError(w, r, http.StatusConflict, "CLIENT_REF_CONFLICT", "clientRef already used")
			return
		}
		writeJSON(w, http.StatusOK, withCreated(coordDelegationView(old), false))
		return
	}

	cv.mu.RLock()
	target := cv.sessionsByID[b.ToSessionID]
	cv.mu.RUnlock()
	var recipient hostconfig.CoordPrincipalSpec
	known := false
	if target != nil && time.Now().Before(target.ExpiresAt) {
		recipient, known = cv.principalOf(target)
	}
	if !known || target.SessionID == sess.SessionID || !recipient.Allows(hostconfig.ScopeDelegTake) ||
		strings.TrimSpace(recipient.BeadsActor) == "" || cv.actorShared(recipient) || !recipient.MayUseRepo(repo) {
		writeCoordError(w, r, http.StatusNotFound, "RECIPIENT_UNAVAILABLE", "recipient unavailable")
		return
	}

	owner, name, _ := strings.Cut(repo, "/")
	pc, ok := s.forge.(adapters.PushChecker)
	if !ok {
		writeCoordError(w, r, http.StatusForbidden, "REPOSITORY_UNAVAILABLE", "repository unavailable")
		return
	}
	if can, err := pc.CanPush(r.Context(), owner, name); err != nil || !can {
		writeCoordError(w, r, http.StatusForbidden, "REPOSITORY_UNAVAILABLE", "repository unavailable")
		return
	}
	decl := s.declaredFleet(repo)
	if decl.unread {
		writeCoordError(w, r, http.StatusServiceUnavailable, "BEADS_UNAVAILABLE", "origin Beads unavailable")
		return
	}
	if decl.db == "" {
		writeCoordError(w, r, http.StatusConflict, "BEADS_NOT_ENROLLED", "origin Beads not enrolled")
		return
	}
	dir, err := s.coordBeadsStub(repo, decl.db)
	if err != nil {
		writeCoordError(w, r, http.StatusConflict, "BEADS_NOT_ENROLLED", "Beads database not enrolled")
		return
	}
	rows, ok := s.coordBeadsRows(w, r, coordBeadsCall{dir: dir}, "show", b.BeadID, "--json")
	if !ok {
		return
	}
	if len(rows) == 0 || rows[0]["id"] != b.BeadID {
		writeCoordError(w, r, http.StatusNotFound, "BEAD_UNAVAILABLE", "Bead unavailable")
		return
	}
	if !heldBy(rows[0], b.BeadID, sender.BeadsActor) {
		writeCoordError(w, r, http.StatusConflict, "NOT_BEAD_OWNER", "sender does not own Bead")
		return
	}

	outcome, d, err := s.store.CoordDelegationOffer(ctx, store.CoordDelegation{
		Repo: repo, BeadID: b.BeadID,
		SenderPrincipal: sender.ID, SenderSession: sess.SessionID, SenderActor: sender.BeadsActor,
		ReceiverPrincipal: recipient.ID, ReceiverSession: target.SessionID, ReceiverActor: recipient.BeadsActor,
		ClientRef: b.ClientRef, Fingerprint: fingerprint, Reason: b.Reason,
	}, time.Now())
	switch {
	case err != nil:
		writeCoordError(w, r, http.StatusServiceUnavailable, "DELEGATION_UNAVAILABLE", "delegation store unavailable")
	case outcome == store.DelegationCreated:
		writeJSON(w, http.StatusCreated, withCreated(coordDelegationView(d), true))
	case outcome == store.DelegationReplayed:
		writeJSON(w, http.StatusOK, withCreated(coordDelegationView(d), false))
	case outcome == store.DelegationBusy:
		writeCoordError(w, r, http.StatusConflict, "BEAD_DELEGATION_BUSY", "the Bead already has a live offer")
	default:
		writeCoordError(w, r, http.StatusConflict, "CLIENT_REF_CONFLICT", "clientRef already used")
	}
}

func withCreated(view map[string]any, created bool) map[string]any {
	view["created"] = created
	return view
}
