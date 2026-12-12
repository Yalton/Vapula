package harnesses

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"io"
	"sync"
	"testing"
	"time"
)

// loopingACPServer answers each session/prompt by playing turns[n]: it streams
// thought chunks, and either ends the turn or, when it loops, repeats its
// last chunk until the client sends session/cancel (vap-mn2g).
type loopingACPServer struct {
	mu      sync.Mutex
	prompts []string
	cancels int
}

type fakeTurn struct {
	chunks   []string // thought chunks streamed in order
	toolEach int      // a tool call after every toolEach chunks (0: none)
	loops    bool     // after chunks, repeat the last one until cancelled
}

func (f *loopingACPServer) serve(r io.Reader, w io.Writer, turns []fakeTurn) {
	sc := bufio.NewScanner(r)
	var wmu sync.Mutex
	enc := json.NewEncoder(w)
	send := func(v any) { wmu.Lock(); _ = enc.Encode(v); wmu.Unlock() }
	thought := func(text string) {
		send(map[string]any{"jsonrpc": "2.0", "method": "session/update", "params": map[string]any{
			"sessionId": "ses_1", "update": map[string]any{"sessionUpdate": "agent_thought_chunk", "content": map[string]any{"type": "text", "text": text}}}})
	}
	var cancelled chan struct{}
	n := 0
	for sc.Scan() {
		var req map[string]any
		if json.Unmarshal(sc.Bytes(), &req) != nil {
			continue
		}
		id := req["id"]
		switch req["method"] {
		case "initialize":
			send(map[string]any{"jsonrpc": "2.0", "id": id, "result": map[string]any{}})
		case "session/new":
			send(map[string]any{"jsonrpc": "2.0", "id": id, "result": map[string]any{"sessionId": "ses_1"}})
		case "session/cancel":
			f.mu.Lock()
			f.cancels++
			f.mu.Unlock()
			if cancelled != nil {
				close(cancelled)
				cancelled = nil
			}
		case "session/prompt":
			params, _ := req["params"].(map[string]any)
			parts, _ := params["prompt"].([]any)
			p, _ := parts[0].(map[string]any)
			text, _ := p["text"].(string)
			f.mu.Lock()
			f.prompts = append(f.prompts, text)
			f.mu.Unlock()
			turn := turns[min(n, len(turns)-1)]
			n++
			stop := make(chan struct{})
			cancelled = stop
			go func() {
				for i, c := range turn.chunks {
					thought(c)
					if turn.toolEach > 0 && (i+1)%turn.toolEach == 0 {
						send(map[string]any{"jsonrpc": "2.0", "method": "session/update", "params": map[string]any{
							"sessionId": "ses_1", "update": map[string]any{"sessionUpdate": "tool_call", "toolCallId": "c", "kind": "read", "status": "completed"}}})
					}
				}
				if turn.loops {
					for {
						select {
						case <-stop:
							send(map[string]any{"jsonrpc": "2.0", "id": id, "result": map[string]any{"stopReason": "cancelled"}})
							return
						default:
							thought(turn.chunks[len(turn.chunks)-1])
						}
					}
				}
				send(map[string]any{"jsonrpc": "2.0", "id": id, "result": map[string]any{"stopReason": "end_turn"}})
			}()
		}
	}
}

func runLoopingSession(t *testing.T, turns []fakeTurn, window time.Duration) (*loopingACPServer, []Event, error) {
	t.Helper()
	srvR, cliW := io.Pipe()
	cliR, srvW := io.Pipe()
	t.Cleanup(func() { srvR.Close(); cliW.Close(); cliR.Close(); srvW.Close() })
	f := &loopingACPServer{}
	go f.serve(srvR, srvW, turns)
	s := NewACPSession(cliR, cliW, nil)
	s.modelRetryWindow = window
	s.loopLimit = 200
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	var events []Event
	_, err := s.RunPromptLoop(ctx, "/workspace", "do the task", func(ev Event) { events = append(events, ev) })
	return f, events, err
}

func repeat(s string, n int) []string {
	out := make([]string, n)
	for i := range out {
		out[i] = s
	}
	return out
}

func count(events []Event, kind string) int {
	n := 0
	for _, ev := range events {
		if ev.Kind == kind {
			n++
		}
	}
	return n
}

// Seen 2026-12-11 on bead-map-62ii: a local model streamed the thought chunk
// "/////" for 40 minutes; every chunk reset the idle stop, so the job held its
// slot forever.
func TestRepeatingModelIsCancelledAndContinuesTheSameSession(t *testing.T) {
	f, events, err := runLoopingSession(t, []fakeTurn{
		{chunks: []string{"Let me look", "/////"}, loops: true},
		{chunks: []string{"Back on track"}},
	}, time.Minute)
	if err != nil {
		t.Fatalf("run failed: %v", err)
	}
	if len(f.prompts) != 2 || f.prompts[1] != modelLoopPrompt {
		t.Fatalf("prompts = %q, want the task then the loop prompt", f.prompts)
	}
	if f.cancels == 0 {
		t.Fatal("the looping turn was never cancelled")
	}
	if got := count(events, "model_retry"); got != 1 {
		t.Fatalf("model_retry events = %d, want 1", got)
	}
	// Repeats past loopQuiet are not activity: the idle stop still fires if
	// the agent ignores the cancel.
	if got := count(events, "acp_thought"); got > loopQuiet+3 {
		t.Fatalf("acp_thought events = %d, want at most %d: repeated chunks must not count as activity", got, loopQuiet+3)
	}
}

func TestModelThatKeepsLoopingIsHandedBack(t *testing.T) {
	_, _, err := runLoopingSession(t, []fakeTurn{{chunks: []string{"/////"}, loops: true}}, time.Nanosecond)
	if !errors.Is(err, ErrModelUnavailable) {
		t.Fatalf("err = %v, want ErrModelUnavailable so the job is requeued, not failed", err)
	}
}

func TestRepetitionBrokenByToolCallsIsLeftAlone(t *testing.T) {
	f, events, err := runLoopingSession(t, []fakeTurn{{chunks: repeat("checking", 1000), toolEach: 100}}, time.Minute)
	if err != nil {
		t.Fatalf("run failed: %v", err)
	}
	if len(f.prompts) != 1 || f.cancels != 0 || count(events, "model_retry") != 0 {
		t.Fatalf("prompts=%d cancels=%d retries=%d: a model making tool calls was treated as stuck",
			len(f.prompts), f.cancels, count(events, "model_retry"))
	}
}
