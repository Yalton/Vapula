package server

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"regexp"
	"strconv"
	"time"

	"vapula.dev/vapula/internal/store"
)

// Held mail (vap-ygek.29, first built in Python as vap-z4yi): mail to a
// session that went offline in the last HeldMailWindow goes to its agent's
// mailbox in that session's repository, which every later session of that
// agent there reads.

// HeldMailWindow is how long after a session goes offline mail is still held
// for its agent, and how long held mail lives.
const HeldMailWindow = 7 * 24 * time.Hour

// liveMailLife is how long mail to a live session lives.
const liveMailLife = 24 * time.Hour

// mailKeys are the recipient keys a session reads and acks: its own id, its
// agent's mailbox in its repository, and the bare agent id older sends used.
func mailKeys(sess *coordV1Session) []string {
	keys := []string{sess.SessionID}
	if k := store.MailboxKey(sess.AgentID, sess.Repository); k != "" {
		keys = append(keys, k)
	}
	return append(keys, sess.AgentID)
}

// errRecipientUnavailable is a send to a session that does not exist or went
// offline longer ago than HeldMailWindow.
var errRecipientUnavailable = errors.New("recipient unavailable")

// errNoSenderRepo is an agent-addressed send from a session with no
// repository: an agent's mailbox is per repository.
var errNoSenderRepo = errors.New("this session has no repository, so it cannot mail an agent by name; address a session")

// mailRecipient resolves the address of a send to the recipient key the
// message is stored under, whether it is held for an offline session, and
// how long it lives.
func (s *Server) mailRecipient(ctx context.Context, sender *coordV1Session, sessionID, agentID string, now time.Time) (string, bool, time.Duration, error) {
	if sessionID == "" {
		k := store.MailboxKey(agentID, sender.Repository)
		if k == "" {
			return "", false, 0, errNoSenderRepo
		}
		return k, false, HeldMailWindow, nil
	}
	cs, endedAt, ok, err := s.store.GetCoordSession(ctx, sessionID)
	if err != nil {
		return "", false, 0, err
	}
	if !ok {
		return "", false, 0, errRecipientUnavailable
	}
	if endedAt == 0 && cs.ExpiresAt > now.Unix() {
		return sessionID, false, liveMailLife, nil
	}
	k := store.MailboxKey(cs.PrincipalID, cs.Repo)
	if k == "" || cs.LastHeartbeatAt <= now.Add(-HeldMailWindow).Unix() {
		return "", false, 0, errRecipientUnavailable
	}
	return k, true, HeldMailWindow, nil
}

// mailRecipientError answers a send whose recipient could not be resolved.
func mailRecipientError(w http.ResponseWriter, r *http.Request, err error) {
	switch {
	case errors.Is(err, errRecipientUnavailable):
		writeError(w, r, http.StatusNotFound, err.Error(), "", nil)
	case errors.Is(err, errNoSenderRepo):
		writeError(w, r, http.StatusForbidden, err.Error(), "", nil)
	default:
		writeError(w, r, http.StatusInternalServerError, "could not look up the recipient: "+err.Error(), "", nil)
	}
}

// offlineAgents lists sessions that went offline within HeldMailWindow,
// newest first, for GET agents?recent=1: mail to them is held.
func (s *Server) offlineAgents(ctx context.Context, now time.Time) ([]map[string]any, error) {
	rows, err := s.store.ListOfflineCoordSessions(ctx, now, now.Add(-HeldMailWindow), 200)
	if err != nil {
		return nil, err
	}
	out := make([]map[string]any, 0, len(rows))
	for _, a := range rows {
		if store.MailboxKey(a.PrincipalID, a.Repo) == "" {
			continue // no repository: nowhere to hold its mail
		}
		out = append(out, map[string]any{
			"sessionId": a.ID, "agentId": a.PrincipalID, "runtime": a.Runtime,
			"repository": a.Repo, "status": a.Status, "beadId": a.BeadID,
			"online": false, "mailable": true, "offlineSince": a.LastHeartbeatAt,
		})
	}
	return out, nil
}

var (
	envelopeKeyID = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$`)
	envelopeNonce = regexp.MustCompile(`^[0-9a-f]{32}$`)
)

// signatureEnvelope checks a send's optional signature metadata and returns
// it as compact JSON ("" when absent). The coordinator does not verify the
// signature: it keeps the envelope and hands it to the recipient, whose hook
// checks it against its own trusted signers (mail_signing.verify). The shape
// is the one that check accepts: exactly keyId, signature (88 base64
// characters), sentAt (integer seconds) and nonce (32 lowercase hex).
func signatureEnvelope(raw json.RawMessage) (string, error) {
	if len(raw) == 0 || string(raw) == "null" {
		return "", nil
	}
	var env map[string]json.RawMessage
	if err := json.Unmarshal(raw, &env); err != nil || len(env) != 4 {
		return "", errors.New("metadata must be an object with keyId, signature, sentAt and nonce")
	}
	var keyID, signature, nonce string
	var sentAt json.Number
	dec := func(k string, v any) bool { return env[k] != nil && json.Unmarshal(env[k], v) == nil }
	if !dec("keyId", &keyID) || !dec("signature", &signature) || !dec("nonce", &nonce) || !dec("sentAt", &sentAt) {
		return "", errors.New("metadata must be an object with keyId, signature, sentAt and nonce")
	}
	if _, err := strconv.ParseInt(sentAt.String(), 10, 64); err != nil ||
		!envelopeKeyID.MatchString(keyID) || !envelopeNonce.MatchString(nonce) || len(signature) != 88 {
		return "", errors.New("metadata has a malformed keyId, signature, sentAt or nonce")
	}
	out, _ := json.Marshal(map[string]any{"keyId": keyID, "signature": signature, "sentAt": json.Number(sentAt.String()), "nonce": nonce})
	return string(out), nil
}
