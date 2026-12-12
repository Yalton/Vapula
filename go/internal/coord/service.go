package coord

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"time"

	"vapula.dev/vapula/internal/store"
)

// Service implements connected agent presence, peer mail, and owner Inbox approvals.
type Service struct {
	Store *store.Store
	Now   func() time.Time
}

func (s Service) now() time.Time {
	if s.Now != nil {
		return s.Now()
	}
	return time.Now()
}

// ListConnectedAgents returns active sessions shaped for controller/vapula-ui/src/api.ts ConnectedAgent.
func (s Service) ListConnectedAgents(ctx context.Context) ([]map[string]any, error) {
	sessions, err := s.Store.ListLiveCoordSessions(ctx, s.now())
	if err != nil {
		return nil, err
	}
	out := make([]map[string]any, 0, len(sessions))
	for _, cs := range sessions {
		var caps map[string]any
		_ = json.Unmarshal([]byte(cs.CapabilitiesJSON), &caps)
		if caps == nil {
			caps = map[string]any{}
		}
		var repoPtr, beadPtr *string
		if cs.Repo != "" {
			r := cs.Repo
			repoPtr = &r
		}
		if cs.BeadID != "" {
			b := cs.BeadID
			beadPtr = &b
		}
		out = append(out, map[string]any{
			"sessionId":           cs.ID,
			"agentId":             cs.PrincipalID,
			"runtime":             cs.Runtime,
			"model":               map[string]string{"provider": cs.ModelProvider, "id": cs.ModelID},
			"repository":          repoPtr,
			"status":              cs.Status,
			"beadId":              beadPtr,
			"currentWorkVerified": false,
			"capabilities":        caps,
			"lastHeartbeatAt":     cs.LastHeartbeatAt,
			"expiresAt":           cs.ExpiresAt,
		})
	}
	return out, nil
}

// SendMail enqueues a message from sender to recipient with a 24-hour default TTL.
func (s Service) SendMail(ctx context.Context, senderSession, senderPrincipal, recipient, repo, body, priority string) (store.CoordMail, error) {
	if recipient == "" || body == "" {
		return store.CoordMail{}, errors.New("recipient and body are required")
	}
	now := s.now()
	m := store.CoordMail{
		ID:              "mail-" + randomHex(6),
		SenderSession:   senderSession,
		SenderPrincipal: senderPrincipal,
		RecipientKey:    recipient,
		Repo:            repo,
		Body:            body,
		Priority:        priority,
		State:           "queued",
		CreatedAt:       now.Unix(),
		ExpiresAt:       now.Add(24 * time.Hour).Unix(),
	}
	seq, err := s.Store.SendCoordMail(ctx, m)
	if err != nil {
		return store.CoordMail{}, err
	}
	m.Seq = seq
	return m, nil
}

// InboxReply builds the /api/inbox payload matching controller/vapula-ui/src/api.ts InboxReply.
func (s Service) InboxReply(ctx context.Context) (map[string]any, error) {
	batches, err := s.Store.ListApprovalBatches(ctx)
	if err != nil {
		return nil, err
	}
	openBatches := make([]map[string]any, 0)
	answeredItems := make([]map[string]any, 0)

	for _, b := range batches {
		hasUnanswered := false
		itemsOut := make([]map[string]any, 0, len(b.Items))
		for _, it := range b.Items {
			answered := it.Answer != "" || it.Note != "" || it.DismissedAt > 0
			if !answered {
				hasUnanswered = true
			}
			var ansAt *int64
			if it.AnsweredAt > 0 {
				v := it.AnsweredAt
				ansAt = &v
			}
			var acted *string
			if it.Acted != "" {
				v := it.Acted
				acted = &v
			}
			opts := it.Options
			if opts == nil {
				opts = []map[string]any{}
			}
			body := it.Body
			if body == nil {
				body = []string{}
			}
			images := it.Images
			if images == nil {
				images = []store.ApprovalImage{}
			}
			m := map[string]any{
				"id":          it.ID,
				"batch_id":    it.BatchID,
				"title":       it.Title,
				"body":        body,
				"hands":       it.Hands,
				"options":     opts,
				"images":      images,
				"answer":      it.Answer,
				"note":        it.Note,
				"answered_at": ansAt,
				"dismissed":   it.DismissedAt > 0,
				"acted":       acted,
			}
			itemsOut = append(itemsOut, m)
			if answered {
				am := make(map[string]any, len(m)+2)
				for k, v := range m {
					am[k] = v
				}
				am["repo"] = b.Repo
				am["session_label"] = b.SessionLabel
				answeredItems = append(answeredItems, am)
			}
		}
		if hasUnanswered {
			openBatches = append(openBatches, map[string]any{
				"id":            b.ID,
				"repo":          b.Repo,
				"session_label": b.SessionLabel,
				"created_at":    b.CreatedAt,
				"items":         itemsOut,
			})
		}
	}
	return map[string]any{
		"items": []any{},
		"approvals": map[string]any{
			"open":     openBatches,
			"answered": answeredItems,
		},
	}, nil
}

func randomHex(n int) string {
	b := make([]byte, n)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}
