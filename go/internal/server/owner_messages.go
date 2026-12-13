package server

import (
	"context"
	"encoding/json"
	"strings"
	"time"
)

// The owner's messages to a job (POST /api/threads/{id}/messages) are kept
// as "owner-…" MessageEvents with a delivery field: "delivered" when the
// running agent took the message, "queued" when the job's next run carries
// it. The thread view lists them as messages (vap-wbar.2). Every prompt also
// reaches the agent as a user MessageEvent, and the agent's stream echoes it
// back: the events routes tag each user message with its origin, "owner"
// when its text is one of the owner's messages and "controller" otherwise,
// so the web app shows the owner's message once and Vapula's own prompts as
// instructions, not as the owner's words.

// ownerMessagePrefix starts the event id of the owner's messages.
const ownerMessagePrefix = "owner-"

// userText is a user MessageEvent's text, or false for any other event.
func userText(ev map[string]any) (string, bool) {
	if ev["kind"] != "MessageEvent" {
		return "", false
	}
	msg, _ := ev["llm_message"].(map[string]any)
	if msg == nil || msg["role"] != "user" {
		return "", false
	}
	var b strings.Builder
	switch c := msg["content"].(type) {
	case string:
		b.WriteString(c)
	case []any:
		for _, part := range c {
			if p, _ := part.(map[string]any); p != nil {
				if t, _ := p["text"].(string); t != "" {
					b.WriteString(t)
				}
			}
		}
	}
	return strings.TrimSpace(b.String()), true
}

// ownerMessages is the thread's messages from the owner, for the thread
// view. A queued message counts as delivered once a run started after it.
func (s *Server) ownerMessages(ctx context.Context, threadID string) []map[string]any {
	evs, err := s.store.OwnerMessageEvents(ctx, threadID, ownerMessagePrefix)
	if err != nil || len(evs) == 0 {
		return []map[string]any{}
	}
	var started time.Time
	if a, err := s.store.LatestAttempt(ctx, threadID); err == nil && a != nil {
		started, _ = time.Parse(time.RFC3339, a.StartedAt)
	}
	out := make([]map[string]any, 0, len(evs))
	for _, ev := range evs {
		body := normalizeEventBody(ev.EventID, ev.BodyJSON)
		text, ok := userText(body)
		if !ok {
			continue
		}
		at, _ := time.Parse(time.RFC3339, ev.CreatedAt)
		delivered := body["delivery"] == "delivered" || (!started.IsZero() && started.Unix() > at.Unix())
		out = append(out, map[string]any{"text": text, "created_at": ev.CreatedAt, "delivered": delivered})
	}
	return out
}

// ownerTexts is the set of the owner's message texts in a thread.
func (s *Server) ownerTexts(ctx context.Context, threadID string) map[string]bool {
	sent := map[string]bool{}
	for _, m := range s.ownerMessages(ctx, threadID) {
		sent[m["text"].(string)] = true
	}
	return sent
}

// tagOrigin marks who wrote a user MessageEvent in frame (an events item or
// stream frame), given the owner's message texts.
func tagOrigin(frame map[string]any, sent map[string]bool) {
	ev, _ := frame["event"].(map[string]any)
	text, ok := userText(ev)
	if !ok {
		return
	}
	if sent[text] {
		frame["origin"] = "owner"
	} else {
		frame["origin"] = "controller"
	}
}

// ownerMessageEvent is the event that keeps an owner's message.
func ownerMessageEvent(text, delivery string, now time.Time) (string, map[string]any, string) {
	id := ownerMessagePrefix + now.UTC().Format("20060102T150405.000000000")
	payload := map[string]any{
		"id":   id,
		"kind": "MessageEvent",
		"llm_message": map[string]any{
			"role":    "user",
			"content": []map[string]string{{"type": "text", "text": text}},
		},
		"delivery":  delivery,
		"timestamp": now.UTC().UnixMilli(),
	}
	raw, _ := json.Marshal(payload)
	return id, payload, string(raw)
}

// PublishEvent sends a scheduler's live event frame to the thread's
// watchers, with a user message's origin tagged as the events routes tag it.
func (s *Server) PublishEvent(threadID string, frame any) {
	if f, ok := frame.(map[string]any); ok {
		if ev, _ := f["event"].(map[string]any); ev != nil {
			if _, user := userText(ev); user {
				tagOrigin(f, s.ownerTexts(context.Background(), threadID))
			}
		}
	}
	s.hub.Publish(threadID, frame)
}
