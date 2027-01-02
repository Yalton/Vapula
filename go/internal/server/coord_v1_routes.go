package server

import (
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/store"
)

type coordV1Session struct {
	SessionID   string
	PrincipalID string
	AgentID     string
	Runtime     string
	Repository  string
	Status      string
	BeadID      string
	Token       string
	ExpiresAt   time.Time
}

type coordV1State struct {
	mu           sync.RWMutex
	principals   map[string]hostconfig.CoordPrincipalSpec // token_sha256 -> spec
	principalIDs map[string]hostconfig.CoordPrincipalSpec // principal id -> spec
	sessionsByID map[string]*coordV1Session
	byToken      map[string]*coordV1Session
}

// maxMailBody is the largest message body the coordinator accepts, the
// 16 KB the mail tools advertise.
const maxMailBody = 16 << 10

func newCoordV1State(cfg hostconfig.CoordPrincipalsCfg) *coordV1State {
	st := &coordV1State{
		principals:   make(map[string]hostconfig.CoordPrincipalSpec, len(cfg.Principals)),
		principalIDs: make(map[string]hostconfig.CoordPrincipalSpec, len(cfg.Principals)),
		sessionsByID: make(map[string]*coordV1Session),
		byToken:      make(map[string]*coordV1Session),
	}
	for _, p := range cfg.Principals {
		if h := strings.ToLower(strings.TrimSpace(p.TokenSHA256)); h != "" {
			st.principals[h] = p
			st.principalIDs[p.ID] = p
		}
	}
	return st
}

func bearerTokenFrom(r *http.Request) string {
	hdr := strings.TrimSpace(r.Header.Get("Authorization"))
	if len(hdr) <= 7 || !strings.EqualFold(hdr[:7], "Bearer ") {
		return ""
	}
	return strings.TrimSpace(hdr[7:])
}

func (c *coordV1State) authPrincipal(r *http.Request) (hostconfig.CoordPrincipalSpec, bool) {
	tok := bearerTokenFrom(r)
	if tok == "" {
		return hostconfig.CoordPrincipalSpec{}, false
	}
	sum := sha256.Sum256([]byte(tok))
	c.mu.RLock()
	p, ok := c.principals[hex.EncodeToString(sum[:])]
	c.mu.RUnlock()
	return p, ok
}

func (c *coordV1State) authSession(r *http.Request) (*coordV1Session, bool) {
	tok := bearerTokenFrom(r)
	if tok == "" {
		return nil, false
	}
	c.mu.RLock()
	sess, ok := c.byToken[tok]
	c.mu.RUnlock()
	if !ok || time.Now().After(sess.ExpiresAt) {
		return nil, false
	}
	return sess, true
}

func (s *Server) registerCoordV1Routes() {
	cv := newCoordV1State(s.vapulaCfg.Coordination)
	s.coordV1 = cv
	s.registerCoordV1SessionRoutes(cv)
	s.registerCoordV1MailRoutes(cv)
	s.registerCoordV1ApprovalRoutes(cv)
	s.registerApprovalImageRoutes(cv)
	s.registerCoordV1BeadRoutes(cv)
	s.registerCoordV1DelegationRoutes(cv)
}

func (s *Server) registerCoordV1SessionRoutes(cv *coordV1State) {
	s.mux.HandleFunc("POST /api/v1/coordination/sessions", func(w http.ResponseWriter, r *http.Request) {
		p, ok := cv.authPrincipal(r)
		if !ok {
			writeError(w, r, http.StatusUnauthorized, "a valid bearer token is required", "", nil)
			return
		}
		var body struct {
			AgentID    string `json:"agentId"`
			Runtime    string `json:"runtime"`
			Repository string `json:"repository"`
			Status     string `json:"status"`
			BeadID     string `json:"beadId"`
			InstanceID string `json:"instanceId"`
		}
		if !p.Allows(hostconfig.ScopeRegister) {
			writeScopeError(w, r, hostconfig.ScopeRegister)
			return
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			writeError(w, r, http.StatusBadRequest, "invalid JSON", "", nil)
			return
		}
		if !p.MayUseRepo(strings.TrimSpace(body.Repository)) {
			writeRepoError(w, r, body.Repository)
			return
		}
		tokBytes := make([]byte, 24)
		_, _ = rand.Read(tokBytes)
		sid := coordSessionID(p.ID, strings.TrimSpace(body.InstanceID))
		tok := "st-" + hex.EncodeToString(tokBytes)
		agent := strings.TrimSpace(body.AgentID)
		if agent == "" {
			agent = p.ID
		}
		status := strings.TrimSpace(body.Status)
		if status == "" {
			status = "idle"
		}
		now := time.Now()
		exp := now.Add(2 * time.Minute)
		sess := &coordV1Session{
			SessionID: sid, PrincipalID: p.ID, AgentID: agent, Runtime: body.Runtime,
			Repository: body.Repository, Status: status, BeadID: body.BeadID, Token: tok, ExpiresAt: exp,
		}
		cv.mu.Lock()
		if old := cv.sessionsByID[sid]; old != nil {
			// The same client registering again (after a vapulad restart, or after its
			// heartbeat failed) takes its session back; its old token stops working.
			delete(cv.byToken, old.Token)
		}
		cv.sessionsByID[sid] = sess
		cv.byToken[tok] = sess
		cv.mu.Unlock()
		_ = s.store.UpsertCoordSession(r.Context(), store.CoordSession{
			ID: sid, PrincipalID: agent, InstanceID: body.InstanceID, Generation: 1, TokenHash: sid,
			Runtime: body.Runtime, Repo: body.Repository, Status: status, BeadID: body.BeadID,
			StartedAt: now.Unix(), LastHeartbeatAt: now.Unix(), ExpiresAt: exp.Unix(),
		})
		writeJSON(w, http.StatusCreated, map[string]any{
			"sessionId": sid, "sessionToken": tok, "heartbeatIntervalSeconds": 20,
		})
	})

	s.mux.HandleFunc("POST /api/v1/coordination/sessions/{id}/heartbeat", func(w http.ResponseWriter, r *http.Request) {
		sess, ok := cv.authSession(r)
		if !ok || sess.SessionID != r.PathValue("id") {
			writeError(w, r, http.StatusUnauthorized, "a valid bearer token is required", "", nil)
			return
		}
		var body struct {
			Status     string `json:"status"`
			Repository string `json:"repository"`
			BeadID     string `json:"beadId"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		if p, ok := cv.principalOf(sess); body.Repository != "" && (!ok || !p.MayUseRepo(strings.TrimSpace(body.Repository))) {
			writeRepoError(w, r, body.Repository)
			return
		}
		now := time.Now()
		exp := now.Add(2 * time.Minute)
		cv.mu.Lock()
		if body.Status != "" {
			sess.Status = body.Status
		}
		if body.Repository != "" {
			sess.Repository = body.Repository
		}
		if body.BeadID != "" {
			sess.BeadID = body.BeadID
		}
		sess.ExpiresAt = exp
		status := sess.Status
		cv.mu.Unlock()
		_ = s.store.UpsertCoordSession(r.Context(), store.CoordSession{
			ID: sess.SessionID, PrincipalID: sess.AgentID, Generation: 1, TokenHash: sess.SessionID,
			Runtime: sess.Runtime, Repo: sess.Repository, Status: sess.Status, BeadID: sess.BeadID,
			StartedAt: now.Unix(), LastHeartbeatAt: now.Unix(), ExpiresAt: exp.Unix(),
		})
		writeJSON(w, http.StatusOK, map[string]any{"status": status})
	})

	s.mux.HandleFunc("DELETE /api/v1/coordination/sessions/{id}", func(w http.ResponseWriter, r *http.Request) {
		sess, ok := cv.authSession(r)
		if !ok || sess.SessionID != r.PathValue("id") {
			writeError(w, r, http.StatusUnauthorized, "a valid bearer token is required", "", nil)
			return
		}
		cv.mu.Lock()
		delete(cv.sessionsByID, sess.SessionID)
		delete(cv.byToken, sess.Token)
		cv.mu.Unlock()
		_ = s.store.UpsertCoordSession(r.Context(), store.CoordSession{
			ID: sess.SessionID, PrincipalID: sess.AgentID, Generation: 1, TokenHash: sess.SessionID,
			Runtime: sess.Runtime, Repo: sess.Repository, Status: "ended",
			StartedAt: time.Now().Unix(), LastHeartbeatAt: time.Now().Unix(), ExpiresAt: time.Now().Add(-time.Second).Unix(),
		})
		writeJSON(w, http.StatusOK, map[string]any{})
	})
}

func (s *Server) registerCoordV1MailRoutes(cv *coordV1State) {
	s.mux.HandleFunc("GET /api/v1/coordination/agents", func(w http.ResponseWriter, r *http.Request) {
		var p hostconfig.CoordPrincipalSpec
		callerRepo := ""
		if sess, ok := cv.authSession(r); ok {
			p, _ = cv.principalOf(sess)
			callerRepo = sess.Repository
		} else if p, ok = cv.authPrincipal(r); !ok {
			writeError(w, r, http.StatusUnauthorized, "a valid bearer token is required", "", nil)
			return
		}
		if !p.Allows(hostconfig.ScopeDiscover) {
			writeScopeError(w, r, hostconfig.ScopeDiscover)
			return
		}
		rows, err := s.store.ListLiveCoordSessions(r.Context(), time.Now())
		if err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		out := make([]map[string]any, 0, len(rows))
		for _, a := range rows {
			visible, mailable := cv.rosterRow(p, callerRepo, a.ID, a.Repo)
			if !visible {
				continue
			}
			out = append(out, map[string]any{
				"sessionId":  a.ID,
				"agentId":    a.PrincipalID,
				"runtime":    a.Runtime,
				"repository": a.Repo,
				"status":     a.Status,
				"beadId":     a.BeadID,
				"online":     true,
				"mailable":   mailable,
			})
		}
		if r.URL.Query().Get("recent") == "1" {
			offline, err := s.offlineAgents(r.Context(), time.Now())
			if err != nil {
				writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
				return
			}
			for _, row := range offline {
				id, _ := row["sessionId"].(string)
				repo, _ := row["repository"].(string)
				visible, mailable := cv.rosterRow(p, callerRepo, id, repo)
				if !visible {
					continue
				}
				row["mailable"] = mailable
				out = append(out, row)
			}
		}
		writeJSON(w, http.StatusOK, out)
	})

	s.mux.HandleFunc("POST /api/v1/coordination/messages", s.coordV1Send(cv))
	s.mux.HandleFunc("GET /api/v1/coordination/mailboxes", s.handleStandingMailboxes(cv))

	s.mux.HandleFunc("GET /api/v1/coordination/inbox", func(w http.ResponseWriter, r *http.Request) {
		sess, ok := cv.sessionWith(w, r, hostconfig.ScopeMessage)
		if !ok {
			return
		}
		// ?after=<seq> is the cursor a previous read returned as nextCursor:
		// only unread mail sent after it comes back.
		var after int64
		if v := r.URL.Query().Get("after"); v != "" {
			n, err := strconv.ParseInt(v, 10, 64)
			if err != nil || n < 0 {
				writeError(w, r, http.StatusBadRequest, "after must be a message seq (a whole number)", "after", nil)
				return
			}
			after = n
		}
		now := time.Now()
		var all []store.CoordMail
		for _, key := range mailKeys(sess) {
			msgs, err := s.store.ListInboxMail(r.Context(), key, after, now)
			if err != nil {
				writeError(w, r, http.StatusInternalServerError, "could not read the inbox: "+err.Error(), "", nil)
				return
			}
			all = append(all, msgs...)
		}
		// Mail to the session and to its repository comes from separate
		// reads; seq orders it as one stream.
		sort.SliceStable(all, func(i, j int) bool { return all[i].Seq < all[j].Seq })
		seen := map[string]bool{}
		out := make([]map[string]any, 0, len(all))
		next := after
		for _, m := range all {
			if seen[m.ID] {
				continue
			}
			seen[m.ID] = true
			next = max(next, m.Seq)
			msg := map[string]any{
				"seq":        m.Seq,
				"messageId":  m.ID,
				"to":         m.RecipientKey,
				"state":      m.State,
				"from":       map[string]any{"agentId": m.SenderPrincipal, "sessionId": m.SenderSession},
				"repository": m.Repo,
				"body":       m.Body,
				"priority":   m.Priority,
				"createdAt":  float64(m.CreatedAt),
			}
			if m.Metadata != "" {
				msg["metadata"] = json.RawMessage(m.Metadata)
			}
			out = append(out, msg)
		}
		writeJSON(w, http.StatusOK, map[string]any{"messages": out, "nextCursor": next})
	})

	s.mux.HandleFunc("POST /api/v1/coordination/messages/{id}/ack", func(w http.ResponseWriter, r *http.Request) {
		sess, ok := cv.sessionWith(w, r, hostconfig.ScopeMessage)
		if !ok {
			return
		}
		var body struct {
			State string `json:"state"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		if body.State == "" {
			body.State = "read"
		}
		id := r.PathValue("id")
		// A session acks only mail its inbox shows.
		found, err := s.store.AckCoordMailFor(r.Context(), id, mailKeys(sess)...)
		if err != nil {
			writeError(w, r, http.StatusInternalServerError, "could not mark the message read: "+err.Error(), "", nil)
			return
		}
		if !found {
			writeError(w, r, http.StatusNotFound, "no message "+id+" in this session's inbox", "", nil)
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"messageId": id, "state": body.State})
	})
}

// coordV1Send stores one message from the calling session.
func (s *Server) coordV1Send(cv *coordV1State) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		sess, ok := cv.sessionWith(w, r, hostconfig.ScopeMessage)
		if !ok {
			return
		}
		var body struct {
			To struct {
				SessionID string `json:"sessionId"`
				AgentID   string `json:"agentId"`
				Mailbox   string `json:"mailbox"`
			} `json:"to"`
			Body      string          `json:"body"`
			Priority  string          `json:"priority"`
			ClientRef string          `json:"clientRef"`
			Metadata  json.RawMessage `json:"metadata"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			writeError(w, r, http.StatusBadRequest, "invalid JSON", "", nil)
			return
		}
		address := "s:" + body.To.SessionID
		if body.To.SessionID == "" {
			address = "a:" + body.To.AgentID
		}
		if body.To.Mailbox != "" {
			address = "m:" + body.To.Mailbox
		}
		if body.To.SessionID == "" && body.To.AgentID == "" && body.To.Mailbox == "" {
			writeError(w, r, http.StatusBadRequest, "recipient required", "", nil)
			return
		}
		if strings.TrimSpace(body.Body) == "" {
			writeError(w, r, http.StatusBadRequest, "body must be a non-empty string", "", nil)
			return
		}
		if len(body.Body) > maxMailBody {
			writeError(w, r, http.StatusRequestEntityTooLarge,
				fmt.Sprintf("body is %d bytes; a message may be up to %d", len(body.Body), maxMailBody), "", nil)
			return
		}
		metadata, err := signatureEnvelope(body.Metadata)
		if err != nil {
			writeError(w, r, http.StatusBadRequest, err.Error(), "", nil)
			return
		}
		prio := body.Priority
		if prio == "" {
			prio = "normal"
		}
		b := make([]byte, 8)
		_, _ = rand.Read(b)
		msgID := "cm-" + hex.EncodeToString(b)
		now := time.Now()
		var to string
		var held bool
		var life time.Duration
		if body.To.Mailbox != "" {
			// A standing mailbox (vap-9z5x) is in no repository: mail to it
			// crosses repositories and needs message:any-repo.
			if _, ok := s.standingMailboxes()[body.To.Mailbox]; !ok {
				writeError(w, r, http.StatusNotFound, "no standing mailbox "+body.To.Mailbox, "to", nil)
				return
			}
			if p, _ := cv.principalOf(sess); !mayMailStanding(p) {
				writeError(w, r, http.StatusForbidden, "this agent's credential does not allow mail to a standing mailbox: it needs message:any-repo", "to", nil)
				return
			}
			to, life = store.StandingMailboxKey(body.To.Mailbox), HeldMailWindow
		} else if to, held, life, err = s.mailRecipient(r.Context(), sess, body.To.SessionID, body.To.AgentID, now); err != nil {
			mailRecipientError(w, r, err)
			return
		} else if !s.mayMailSession(r, cv, sess, body.To.SessionID) {
			writeError(w, r, http.StatusForbidden, "this agent's credential does not allow mail to that session: mail across repositories needs message:any-repo on both sides", "to", nil)
			return
		}
		// A retry with the same clientRef gets the first send's id back
		// instead of a second copy.
		msgID, created, err := s.store.SendCoordMailOnce(r.Context(), store.CoordMail{
			ID: msgID, SenderSession: sess.SessionID, SenderPrincipal: sess.AgentID,
			RecipientKey: to, Repo: sess.Repository, Body: body.Body, Priority: prio, Metadata: metadata,
			State: "queued", CreatedAt: now.Unix(), ExpiresAt: now.Add(life).Unix(),
		}, address, body.ClientRef)
		if errors.Is(err, store.ErrMailRateLimited) || errors.Is(err, store.ErrMailboxFull) {
			w.Header().Set("Retry-After", "60")
			writeError(w, r, http.StatusTooManyRequests, err.Error()+"; nothing was sent, try again later", "", nil)
			return
		}
		if errors.Is(err, store.ErrClientRefReused) {
			writeError(w, r, http.StatusConflict, err.Error()+"; send it with a new clientRef", "", nil)
			return
		}
		if err != nil {
			writeError(w, r, http.StatusInternalServerError, "the message was not stored: "+err.Error(), "", nil)
			return
		}
		status := http.StatusCreated
		if !created {
			status = http.StatusOK
		}
		writeJSON(w, status, map[string]any{"messageId": msgID, "created": created, "held": held})
	}
}

func (s *Server) registerCoordV1ApprovalRoutes(cv *coordV1State) {
	s.mux.HandleFunc("POST /api/v1/coordination/approvals", func(w http.ResponseWriter, r *http.Request) {
		s.createApprovalBatch(cv, w, r)
	})

	s.mux.HandleFunc("GET /api/v1/coordination/approvals", func(w http.ResponseWriter, r *http.Request) {
		sess, ok := cv.sessionWith(w, r, hostconfig.ScopeMessage)
		if !ok {
			return
		}
		batches, _ := s.store.ListApprovalBatches(r.Context())
		out := make([]map[string]any, 0)
		for _, b := range batches {
			if ownsApprovalBatch(sess, b) {
				out = append(out, approvalBatchView(b))
			}
		}
		writeJSON(w, http.StatusOK, map[string]any{"batches": out})
	})

	// One batch of the asking agent's, withdrawn or not: check_answers with a batch id.
	s.mux.HandleFunc("GET /api/v1/coordination/approvals/{id}", func(w http.ResponseWriter, r *http.Request) {
		sess, ok := cv.sessionWith(w, r, hostconfig.ScopeMessage)
		if !ok {
			return
		}
		b, found, err := s.store.GetApprovalBatch(r.Context(), r.PathValue("id"))
		if err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		if !found || !ownsApprovalBatch(sess, b) {
			writeError(w, r, http.StatusNotFound, "no batch of yours has that id", "id", nil)
			return
		}
		writeJSON(w, http.StatusOK, approvalBatchView(b))
	})

	// withdraw_questions: the batch leaves the owner's Inbox. A session that reconnected
	// under a new id can still withdraw what its agent asked in this repository (vap-quw8).
	s.mux.HandleFunc("POST /api/v1/coordination/approvals/{id}/withdraw", func(w http.ResponseWriter, r *http.Request) {
		sess, ok := cv.sessionWith(w, r, hostconfig.ScopeMessage)
		if !ok {
			return
		}
		b, found, err := s.store.GetApprovalBatch(r.Context(), r.PathValue("id"))
		if err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		if !found || !ownsApprovalBatch(sess, b) {
			writeError(w, r, http.StatusNotFound, "no batch of yours has that id", "id", nil)
			return
		}
		if err := s.store.WithdrawApprovalBatch(r.Context(), b.ID, time.Now()); err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "id": b.ID})
	})

	s.mux.HandleFunc("POST /api/v1/coordination/approvals/items/{id}/acted", func(w http.ResponseWriter, r *http.Request) {
		sess, ok := cv.sessionWith(w, r, hostconfig.ScopeMessage)
		if !ok {
			return
		}
		var body struct {
			Text string `json:"text"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		batchID, found, err := s.store.ApprovalItemBatchID(r.Context(), r.PathValue("id"))
		var b store.ApprovalBatch
		if err == nil && found {
			b, found, err = s.store.GetApprovalBatch(r.Context(), batchID)
		}
		if err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		if !found || !ownsApprovalBatch(sess, b) {
			writeError(w, r, http.StatusNotFound, "no question of yours has that id", "id", nil)
			return
		}
		if err := s.store.MarkApprovalActed(r.Context(), r.PathValue("id"), body.Text); err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true})
	})
}

// ownsApprovalBatch says whether a session may read, withdraw or act on a batch: the session
// that asked, or a later session of the same agent in the same repository (a reconnect gets a
// new session id).
func ownsApprovalBatch(sess *coordV1Session, b store.ApprovalBatch) bool {
	if b.SessionID == sess.SessionID {
		return true
	}
	return b.PrincipalID != "" && b.PrincipalID == sess.AgentID && b.Repo == sess.Repository
}

// approvalBatchView is a batch as the mail clients read it (mail_mcp.py describe_batch).
func approvalBatchView(b store.ApprovalBatch) map[string]any {
	items := make([]map[string]any, 0, len(b.Items))
	answered := len(b.Items) > 0
	for _, it := range b.Items {
		if it.AnsweredAt == 0 && it.DismissedAt == 0 {
			answered = false
		}
		images := it.Images
		if images == nil {
			images = []store.ApprovalImage{}
		}
		item := map[string]any{
			"id": it.ID, "title": it.Title, "answer": it.Answer, "note": it.Note,
			"dismissed": it.DismissedAt > 0, "hands": it.Hands, "images": images,
		}
		if it.Acted != "" {
			item["acted"] = it.Acted
		}
		items = append(items, item)
	}
	return map[string]any{
		"id": b.ID, "repository": b.Repo, "answered": answered, "items": items,
		"withdrawn": b.WithdrawnAt > 0, "expired": b.ExpiredAt > 0,
	}
}

// coordSessionID names a coordination session. A client that sends an instanceId gets the
// same id every time it registers under the same principal, so its name (runtime plus the
// id's first hex digits) and its inbox survive a vapulad restart or a dropped heartbeat
// (vap-ojuw). The principal is part of the hash, so one principal cannot take another's
// session by sending its instanceId. A client that sends none gets a random id.
func coordSessionID(principalID, instanceID string) string {
	if instanceID == "" {
		b := make([]byte, 8)
		_, _ = rand.Read(b)
		return "cs-" + hex.EncodeToString(b)
	}
	sum := sha256.Sum256([]byte(principalID + "\x00" + instanceID))
	return "cs-" + hex.EncodeToString(sum[:8])
}

// createApprovalBatch queues an agent's questions for the owner: POST /api/v1/coordination/approvals.
func (s *Server) createApprovalBatch(cv *coordV1State, w http.ResponseWriter, r *http.Request) {
	sess, ok := cv.sessionWith(w, r, hostconfig.ScopeMessage)
	if !ok {
		return
	}
	var body struct {
		Label     string `json:"label"`
		ClientRef string `json:"clientRef"`
		Items     []struct {
			Title   string           `json:"title"`
			Body    []string         `json:"body"`
			Options []map[string]any `json:"options"`
			Hands   bool             `json:"hands"`
			Images  []string         `json:"images"`
		} `json:"items"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
		writeError(w, r, http.StatusBadRequest, "invalid JSON", "", nil)
		return
	}
	b := make([]byte, 6)
	_, _ = rand.Read(b)
	batchID := "ab-" + hex.EncodeToString(b)
	items := make([]store.ApprovalItem, 0, len(body.Items))
	itemIDs := make([]string, 0, len(body.Items))
	for idx, it := range body.Items {
		// The clients take a question id as "ai-" and hex digits only (vap-fc8t).
		ib := make([]byte, 6)
		_, _ = rand.Read(ib)
		id := "ai-" + hex.EncodeToString(ib)
		items = append(items, store.ApprovalItem{
			ID: id, BatchID: batchID, Position: idx, Title: it.Title, Body: it.Body, Options: it.Options,
			Hands: it.Hands, ImageIDs: it.Images,
		})
		itemIDs = append(itemIDs, id)
	}
	// A batch that was not saved must not look queued: the asking session would wait on
	// questions the owner never sees (vap-9qjw).
	existing, err := s.store.CreateApprovalBatch(r.Context(), store.ApprovalBatch{
		ID: batchID, SessionID: sess.SessionID, PrincipalID: sess.AgentID, Repo: sess.Repository,
		SessionLabel: body.Label, ClientRef: body.ClientRef, CreatedAt: time.Now().Unix(), Items: items,
	})
	if errors.Is(err, store.ErrApprovalRequest) {
		writeError(w, r, http.StatusBadRequest, err.Error(), "", nil)
		return
	} else if err != nil {
		writeError(w, r, http.StatusInternalServerError, "could not save the questions: "+err.Error(), "", nil)
		return
	}
	if existing != "" {
		// A retry of a request that was stored: answer with the first batch (vap-dqju.15).
		first, found, err := s.store.GetApprovalBatch(r.Context(), existing)
		if err != nil || !found {
			writeError(w, r, http.StatusInternalServerError, "could not read the earlier batch", "", nil)
			return
		}
		ids := make([]string, 0, len(first.Items))
		for _, it := range first.Items {
			ids = append(ids, it.ID)
		}
		writeJSON(w, http.StatusOK, map[string]any{"id": existing, "items": ids})
		return
	}
	writeJSON(w, http.StatusCreated, map[string]any{"id": batchID, "items": itemIDs})
}
