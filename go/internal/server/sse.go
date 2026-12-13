package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"strconv"
	"sync"
	"time"
)

// SSEHub fans out thread and event updates to connected EventSource clients.
type SSEHub struct {
	mu   sync.RWMutex
	subs map[string]map[chan []byte]struct{}
}

// NewSSEHub creates an empty SSEHub.
func NewSSEHub() *SSEHub {
	return &SSEHub{subs: make(map[string]map[chan []byte]struct{})}
}

// Subscribe registers a buffered channel for threadID.
func (h *SSEHub) Subscribe(threadID string) (chan []byte, func()) {
	ch := make(chan []byte, 32)
	h.mu.Lock()
	if h.subs[threadID] == nil {
		h.subs[threadID] = make(map[chan []byte]struct{})
	}
	h.subs[threadID][ch] = struct{}{}
	h.mu.Unlock()

	cancel := func() {
		h.mu.Lock()
		if m, ok := h.subs[threadID]; ok {
			delete(m, ch)
			if len(m) == 0 {
				delete(h.subs, threadID)
			}
		}
		h.mu.Unlock()
	}
	return ch, cancel
}

// Publish broadcasts a JSON payload to all subscribers of threadID without blocking.
func (h *SSEHub) Publish(threadID string, payload any) {
	raw, err := json.Marshal(payload)
	if err != nil {
		return
	}
	h.mu.RLock()
	for ch := range h.subs[threadID] {
		select {
		case ch <- raw:
		default:
		}
	}
	h.mu.RUnlock()
}

func normalizeEventBody(eventID string, raw string) map[string]any {
	var body map[string]any
	_ = json.Unmarshal([]byte(raw), &body)
	if body == nil {
		body = map[string]any{}
	}
	if _, ok := body["id"]; !ok {
		body["id"] = eventID
	}
	if kind, _ := body["kind"].(string); kind == "log" {
		if txt, _ := body["text"].(string); txt != "" {
			delete(body, "kind")
			body["type"] = "tool_call"
			body["tool"] = "worker"
			body["status"] = "completed"
			body["output"] = txt
		}
	}
	return body
}

func (s *Server) handleThreadEvents(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	after, _ := strconv.ParseInt(r.URL.Query().Get("after"), 10, 64)
	evs, err := s.store.ListEventsAfter(r.Context(), id, after)
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	items := make([]map[string]any, 0, len(evs))
	sent := s.ownerTexts(r.Context(), id)
	nextSeq := after
	for _, ev := range evs {
		role := ev.Role
		if role == "worker" {
			role = ""
		}
		item := map[string]any{
			"seq":      ev.Seq,
			"series":   ev.Series,
			"bead_seq": ev.BeadSeq,
			"piece_id": ev.PieceID,
			"role":     role,
			"event":    normalizeEventBody(ev.EventID, ev.BodyJSON),
		}
		tagOrigin(item, sent)
		items = append(items, item)
		if ev.Seq > nextSeq {
			nextSeq = ev.Seq
		}
	}
	writeJSON(w, http.StatusOK, map[string]any{"items": items, "next": nextSeq})
}

func (s *Server) handleThreadStream(w http.ResponseWriter, r *http.Request) {
	fl, ok := w.(http.Flusher)
	if !ok {
		writeError(w, r, http.StatusInternalServerError, "streaming unsupported", "", nil)
		return
	}
	id := r.PathValue("id")
	after, _ := strconv.ParseInt(r.URL.Query().Get("after"), 10, 64)

	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "no-cache")
	w.Header().Set("Connection", "keep-alive")

	ch, unsub := s.hub.Subscribe(id)
	defer unsub()

	if th, err := s.store.GetThread(r.Context(), id); err == nil && th != nil {
		view := s.threadToUI(*th)
		view["messages"] = s.ownerMessages(r.Context(), th.ID)
		if raw, err := json.Marshal(map[string]any{"type": "thread", "thread": view}); err == nil {
			_, _ = fmt.Fprintf(w, "data: %s\n\n", raw)
		}
	}
	if evs, err := s.store.ListEventsAfter(r.Context(), id, after); err == nil {
		sent := s.ownerTexts(r.Context(), id)
		for _, ev := range evs {
			role := ev.Role
			if role == "worker" {
				role = ""
			}
			frame := map[string]any{
				"type":     "event",
				"seq":      ev.Seq,
				"series":   ev.Series,
				"bead_seq": ev.BeadSeq,
				"piece_id": ev.PieceID,
				"role":     role,
				"event":    normalizeEventBody(ev.EventID, ev.BodyJSON),
			}
			tagOrigin(frame, sent)
			if raw, err := json.Marshal(frame); err == nil {
				_, _ = fmt.Fprintf(w, "data: %s\n\n", raw)
			}
		}
	}
	fl.Flush()

	keepalive := time.NewTicker(25 * time.Second)
	defer keepalive.Stop()

	for {
		select {
		case <-r.Context().Done():
			return
		case raw := <-ch:
			_, _ = fmt.Fprintf(w, "data: %s\n\n", raw)
			fl.Flush()
		case <-keepalive.C:
			_, _ = fmt.Fprint(w, ": ping\n\n")
			fl.Flush()
		}
	}
}
