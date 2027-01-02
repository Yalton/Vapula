package harnesses

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"strings"
	"sync"
	"testing"
	"time"
)

// loopingACPServer answers each session/prompt by playing turns[n]: it streams
// thought chunks, and either ends the turn or, when it loops, repeats its
// last chunk until the client sends session/cancel (vap-mn2g).
type loopingACPServer struct {
	mu       sync.Mutex
	prompts  []string
	sessions []string // the session each prompt was sent to
	news     int      // session/new requests
	cancels  int
}

type fakeTurn struct {
	chunks   []string // thought chunks streamed in order
	toolEach int      // a tool call after every toolEach chunks (0: none)
	loops    bool     // after chunks, repeat the last one until cancelled
	cycle    []string // when looping, repeat these in turn instead
}

func (f *loopingACPServer) serve(r io.Reader, w io.Writer, turns []fakeTurn) {
	sc := bufio.NewScanner(r)
	var wmu sync.Mutex
	enc := json.NewEncoder(w)
	var broken bool // the client went away: stop streaming
	send := func(v any) {
		wmu.Lock()
		if enc.Encode(v) != nil {
			broken = true
		}
		wmu.Unlock()
	}
	gone := func() bool { wmu.Lock(); defer wmu.Unlock(); return broken }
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
			f.mu.Lock()
			f.news++
			sid := fmt.Sprintf("ses_%d", f.news)
			f.mu.Unlock()
			send(map[string]any{"jsonrpc": "2.0", "id": id, "result": map[string]any{"sessionId": sid}})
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
			sid, _ := params["sessionId"].(string)
			f.mu.Lock()
			f.prompts = append(f.prompts, text)
			f.sessions = append(f.sessions, sid)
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
					i := 0
					for {
						select {
						case <-stop:
							send(map[string]any{"jsonrpc": "2.0", "id": id, "result": map[string]any{"stopReason": "cancelled"}})
							return
						default:
							if gone() {
								return
							}
							if len(turn.cycle) > 0 {
								thought(turn.cycle[i%len(turn.cycle)])
								i++
							} else {
								thought(turn.chunks[len(turn.chunks)-1])
							}
						}
					}
				}
				send(map[string]any{"jsonrpc": "2.0", "method": "session/update", "params": map[string]any{
					"sessionId": "ses_1", "update": map[string]any{"sessionUpdate": "agent_message_chunk", "messageId": "m-end", "content": map[string]any{"type": "text", "text": "done"}}}})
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
	// The session reads until the agent answers; end the stream at the
	// deadline so a guard that never trips fails the test instead of hanging.
	go func() { <-ctx.Done(); cliR.Close() }()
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
// slot forever. The owner asked that a looping job be restarted (vap-c9rd):
// the turn is cancelled and a fresh session, without the looping context,
// gets the task again in the same workspace.
func TestRepeatingModelIsCancelledAndRestartedInAFreshSession(t *testing.T) {
	f, events, err := runLoopingSession(t, []fakeTurn{
		{chunks: []string{"Let me look", "/////"}, loops: true},
		{chunks: []string{"Back on track"}},
	}, time.Minute)
	if err != nil {
		t.Fatalf("run failed: %v", err)
	}
	if f.cancels == 0 {
		t.Fatal("the looping turn was never cancelled")
	}
	if f.news != 2 || len(f.prompts) != 2 || f.sessions[0] != "ses_1" || f.sessions[1] != "ses_2" {
		t.Fatalf("session/new %d, prompts to %q; want the retry in a second, fresh session", f.news, f.sessions)
	}
	if !strings.HasPrefix(f.prompts[1], modelLoopRestartNote) || !strings.HasSuffix(f.prompts[1], "do the task") {
		t.Fatalf("fresh session prompt = %q; want the restart note and the task", f.prompts[1])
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

// A fresh session that loops too ends the run at once as degenerate output,
// without waiting out the model retry window (vap-39xd): the job fails with
// the reason instead of being requeued on the same model.
func TestModelThatLoopsInTheFreshSessionTooIsHandedBack(t *testing.T) {
	f, _, err := runLoopingSession(t, []fakeTurn{{chunks: []string{"/////"}, loops: true}}, time.Hour)
	if !errors.Is(err, ErrModelDegenerate) || errors.Is(err, ErrModelUnavailable) {
		t.Fatalf("err = %v, want ErrModelDegenerate so the job fails rather than being requeued", err)
	}
	if !strings.Contains(err.Error(), `"/////"`) {
		t.Fatalf("err = %v, want the repeated text in the reason", err)
	}
	if got := failedRunResult(err).Outcome; got != OutcomeModelDegenerate {
		t.Fatalf("outcome = %s, want %s", got, OutcomeModelDegenerate)
	}
	if f.news != 2 || len(f.prompts) != 2 {
		t.Fatalf("session/new %d, prompts %d; want one restart, then the hand-back", f.news, len(f.prompts))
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

// Seen 2026-12-11 on a bench job: the model streamed "/////", "//", "////"
// and "/" mixed, never more than 153 identical chunks in a row, so a guard
// comparing exact text never tripped.
func TestRepeatingMixedSymbolChunksIsCancelled(t *testing.T) {
	cycle := append(repeat("/////", 150), "//", "////", "/", "///")
	f, _, err := runLoopingSession(t, []fakeTurn{
		{chunks: []string{"Let me look"}, loops: true, cycle: cycle},
		{chunks: []string{"Back on track"}},
	}, time.Minute)
	if err != nil {
		t.Fatalf("run failed: %v", err)
	}
	if f.cancels == 0 || len(f.prompts) != 2 || !strings.HasPrefix(f.prompts[1], modelLoopRestartNote) {
		t.Fatalf("cancels=%d prompts=%q: mixed symbol chunks were not seen as a loop", f.cancels, f.prompts)
	}
}

func TestLoopKeyGroupsOnlySymbolRuns(t *testing.T) {
	same := [][2]string{{"/", "/////"}, {"//", "/ /"}, {"-=", "=-=-"}}
	for _, p := range same {
		if loopKey(p[0]) != loopKey(p[1]) {
			t.Errorf("%q and %q should repeat as one chunk", p[0], p[1])
		}
	}
	differ := [][2]string{{"ok", "okok"}, {"/", "/a"}, {"//", "-/+"}, {"1", "11"}}
	for _, p := range differ {
		if loopKey(p[0]) == loopKey(p[1]) {
			t.Errorf("%q and %q must not be treated as the same chunk", p[0], p[1])
		}
	}
}

// After a reattach the agent's log is replayed from its start. An earlier
// turn that the guard cancelled for repeating itself must not trip the guard
// again during the replay: that sent a real cancel to the live turn, whose
// cancelled answer then ended the job as if the agent had finished.
func TestReplayedLoopOfAnEarlierTurnDoesNotCancelTheCurrentOne(t *testing.T) {
	thought := func(text string) string {
		b, _ := json.Marshal(map[string]any{"jsonrpc": "2.0", "method": "session/update", "params": map[string]any{
			"update": map[string]any{"sessionUpdate": "agent_thought_chunk", "content": map[string]any{"type": "text", "text": text}}}})
		return string(b) + "\n"
	}
	log := `{"jsonrpc":"2.0","id":1,"result":{}}` + "\n" + `{"jsonrpc":"2.0","id":2,"result":{"sessionId":"ses-1"}}` + "\n"
	for range 600 {
		log += thought("/////")
	}
	log += `{"jsonrpc":"2.0","id":3,"result":{"stopReason":"cancelled"}}` + "\n"
	for range 300 {
		log += thought("//")
	}
	log += `{"jsonrpc":"2.0","method":"session/update","params":{"update":{"sessionUpdate":"agent_message_chunk","content":{"text":"done"}}}}` + "\n"
	log += `{"jsonrpc":"2.0","id":4,"result":{"stopReason":"end_turn"}}` + "\n"
	var wrote strings.Builder
	s := NewACPSession(strings.NewReader(log), &wrote, nil)
	s.sent = []map[string]any{
		{"id": 1.0, "method": "initialize"}, {"id": 2.0, "method": "session/new"},
		{"id": 3.0, "method": "session/prompt"}, {"method": "session/cancel"}, {"id": 4.0, "method": "session/prompt"},
	}
	last, err := s.RunPromptLoop(context.Background(), "/workspace", "unused", nil)
	if err != nil || last != "done" || wrote.Len() != 0 {
		t.Fatalf("RunPromptLoop = %q, %v; wrote %q", last, err, wrote.String())
	}
}

// vapulad restarted after the fresh session took over: the reattached run
// knows the one restart was made, so a loop in the live turn hands the job
// back instead of opening a third session.
func TestReattachAfterARestartDoesNotRestartAgain(t *testing.T) {
	thought := func(text string) string {
		b, _ := json.Marshal(map[string]any{"jsonrpc": "2.0", "method": "session/update", "params": map[string]any{
			"update": map[string]any{"sessionUpdate": "agent_thought_chunk", "content": map[string]any{"type": "text", "text": text}}}})
		return string(b) + "\n"
	}
	log := `{"jsonrpc":"2.0","id":1,"result":{}}` + "\n" + `{"jsonrpc":"2.0","id":2,"result":{"sessionId":"ses-1"}}` + "\n"
	log += `{"jsonrpc":"2.0","id":3,"result":{"stopReason":"cancelled"}}` + "\n"
	log += `{"jsonrpc":"2.0","id":4,"result":{"sessionId":"ses-2"}}` + "\n"
	for range 600 {
		log += thought("/////")
	}
	// The session's cancel can still be writing when the loop returns.
	wrote := &lockedBuilder{}
	s := NewACPSession(strings.NewReader(log), wrote, nil)
	s.loopLimit = 200
	s.sent = []map[string]any{
		{"id": 1.0, "method": "initialize"}, {"id": 2.0, "method": "session/new"},
		{"id": 3.0, "method": "session/prompt"}, {"method": "session/cancel"},
		{"id": 4.0, "method": "session/new"}, {"id": 5.0, "method": "session/prompt"},
	}
	_, err := s.RunPromptLoop(context.Background(), "/workspace", "do the task", nil)
	if !errors.Is(err, ErrModelDegenerate) || strings.Contains(wrote.String(), "session/new") {
		t.Fatalf("err = %v, wrote %q; want the hand-back and no third session", err, wrote.String())
	}
}

// lockedBuilder is a strings.Builder safe to read while the session writes.
type lockedBuilder struct {
	mu sync.Mutex
	b  strings.Builder
}

func (l *lockedBuilder) Write(p []byte) (int, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.b.Write(p)
}

func (l *lockedBuilder) String() string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.b.String()
}
