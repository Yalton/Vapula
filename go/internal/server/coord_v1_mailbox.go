package server

import (
	"context"
	"errors"
	"net/http"
	"time"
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

// mailboxKey is the recipient key of an agent's mailbox in a repository, the
// address mail_signing.mailbox_recipient signs held mail for.
func mailboxKey(agentID, repo string) string {
	if agentID == "" || repo == "" {
		return ""
	}
	return "p:" + agentID + ":" + repo
}

// mailKeys are the recipient keys a session reads and acks: its own id, its
// agent's mailbox in its repository, and the bare agent id older sends used.
func mailKeys(sess *coordV1Session) []string {
	keys := []string{sess.SessionID}
	if k := mailboxKey(sess.AgentID, sess.Repository); k != "" {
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
		k := mailboxKey(agentID, sender.Repository)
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
	k := mailboxKey(cs.PrincipalID, cs.Repo)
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
		if mailboxKey(a.PrincipalID, a.Repo) == "" {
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
