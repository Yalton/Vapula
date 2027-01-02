package harnesses

import (
	"bufio"
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"vapula.dev/vapula/internal/config"
)

// ACPBackend runs containerized coding agents over Agent Client Protocol (ACP)
// stdio JSON-RPC 2.0 (`opencode acp`, etc.), enabling structured tool_call /
// message streaming and live mid-run steering via SessionRegistry.
type ACPBackend struct {
	DockerBin    string
	ModelBaseURL string
	ModelID      string
	ModelAPIKey  string
	Registry     *SessionRegistry
	// ModelRetryWindow is how long a turn the model server fails is retried
	// before the job is handed back to the queue (default when zero). Each
	// retry is reported as activity, so it should be shorter than the idle
	// stop.
	ModelRetryWindow time.Duration
	// FrontierRetryWindow is the same for a provider reached through the
	// credential broker: another provider can take the job, so an outage
	// is retried only briefly (vap-m8ue). Zero means ModelRetryWindow.
	FrontierRetryWindow time.Duration
}

// SessionRegistry tracks live ACP sessions keyed by thread/run ID so the HTTP
// server can steer or cancel running workers in real time.
type SessionRegistry struct {
	mu       sync.RWMutex
	sessions map[string]*ACPSession
}

// NewSessionRegistry creates an empty SessionRegistry.
func NewSessionRegistry() *SessionRegistry {
	return &SessionRegistry{sessions: map[string]*ACPSession{}}
}

// Register binds a live ACPSession to key.
func (r *SessionRegistry) Register(key string, s *ACPSession) {
	if r == nil || key == "" || s == nil {
		return
	}
	r.mu.Lock()
	r.sessions[key] = s
	r.mu.Unlock()
}

// Unregister removes key from the registry.
func (r *SessionRegistry) Unregister(key string) {
	if r == nil || key == "" {
		return
	}
	r.mu.Lock()
	delete(r.sessions, key)
	r.mu.Unlock()
}

// Steer sends a live steering message to an active ACP session.
// Returns true if an active session accepted the steering message.
func (r *SessionRegistry) Steer(key, text string) bool {
	if r == nil || key == "" || strings.TrimSpace(text) == "" {
		return false
	}
	r.mu.RLock()
	s := r.sessions[key]
	r.mu.RUnlock()
	if s == nil {
		return false
	}
	return s.Steer(text)
}

// Cancel cancels an active ACP session.
func (r *SessionRegistry) Cancel(key string) bool {
	if r == nil || key == "" {
		return false
	}
	r.mu.RLock()
	s := r.sessions[key]
	r.mu.RUnlock()
	if s == nil {
		return false
	}
	s.Cancel()
	return true
}

// ACPSession manages one JSON-RPC 2.0 ACP stdio connection.
type ACPSession struct {
	w         io.Writer
	r         io.Reader
	wMu       sync.Mutex
	nextID    atomic.Int64
	sessionID string
	steerCh   chan string
	cancelFn  context.CancelFunc
	closed    atomic.Bool
	// modelRetryWindow and modelRetryBackoff bound how long a turn that the
	// model server rejected is retried in the same session (tests shorten them).
	modelRetryWindow  time.Duration
	modelRetryBackoff []time.Duration
	// afterTurn, when set, runs after a clean turn end with no steering
	// queued; a non-empty result is sent as the next prompt in this session.
	afterTurn func(ctx context.Context, emit func(Event)) string
	// background holds the pids of background commands started this turn
	// (acp_background.go); nudges counts the turns given to wait for them.
	background []string
	nudges     int

	thoughtOnly   bool // current turn's last update was reasoning with no reply or tool after
	thoughtNudges int
	// canLoad is the agent's loadSession capability; subagents are the
	// subagent sessions seen this run (acp_subagents.go).
	canLoad   bool
	subagents []subagentRun
	streamed  map[string]bool // subagent calls the agent streamed itself
	tools     toolNames       // each call's tool name, from its first update
	// sent holds the requests already written to the agent before this
	// session attached (its request log); RunPromptLoop continues from them.
	sent []map[string]any
	// loopLimit is how many identical stream chunks in a row cancel the
	// turn as a model stuck repeating itself (tests shorten it).
	loopLimit int
	// restarted is set once a fresh session has taken over from one whose
	// model kept repeating itself; a second loop then hands the job back.
	restarted bool
	// lineOff is the byte offset of the agent output line being handled;
	// event ids derive from it, so replaying the log records nothing twice.
	lineOff, readOff int64
	// earlier holds the prompts sent before this session attached whose
	// answers the log replay has not reached: output read until then
	// belongs to those turns, not to the one in progress.
	earlier map[int64]bool
}

// NewACPSession constructs an ACPSession over raw reader/writer pipes.
func NewACPSession(r io.Reader, w io.Writer, cancel context.CancelFunc) *ACPSession {
	return &ACPSession{
		r:        r,
		w:        w,
		steerCh:  make(chan string, 8),
		cancelFn: cancel,

		modelRetryWindow:  config.DefaultLimits().ModelRetryWindow,
		modelRetryBackoff: defaultModelRetryBackoff,
		loopLimit:         defaultLoopLimit,
	}
}

// Steer cancels the in-flight prompt turn and queues text as the next prompt in
// the same ACP session.
func (s *ACPSession) Steer(text string) bool {
	if s.closed.Load() {
		return false
	}
	select {
	case s.steerCh <- text:
		go s.sendCancel()
		return true
	default:
		return false
	}
}

// Cancel sends session/cancel and cancels the session context.
func (s *ACPSession) Cancel() {
	s.sendCancel()
	if s.cancelFn != nil {
		s.cancelFn()
	}
}

func (s *ACPSession) sendCancel() {
	if s.sessionID == "" || s.closed.Load() {
		return
	}
	_ = s.sendJSON(map[string]any{
		"jsonrpc": "2.0",
		"method":  "session/cancel",
		"params":  map[string]any{"sessionId": s.sessionID},
	})
}

func (s *ACPSession) sendJSON(v any) error {
	raw, err := json.Marshal(v)
	if err != nil {
		return err
	}
	s.wMu.Lock()
	defer s.wMu.Unlock()
	_, err = s.w.Write(append(raw, '\n'))
	return err
}

// RunCLI launches a containerized agent: uses ACP stdio (`opencode acp`) for
// OpenCode runtimes (with live steering via Registry) and streaming CLI output
// for claude-code / antigravity runtimes.
func (b ACPBackend) RunCLI(ctx context.Context, spec RunSpec, onEvent func(Event)) (string, error) {
	last, err := b.runCLI(ctx, spec, onEvent)
	if errors.Is(err, ErrModelDegenerate) {
		// Name the model in the job's reason (vap-39xd).
		model := spec.Model
		if model == "" && (spec.Runtime == "opencode" || spec.Runtime == "") {
			model = cmp.Or(b.ModelID, "deep")
		}
		err = fmt.Errorf("%s on model %s: %w", cmp.Or(spec.Runtime, "opencode"), cmp.Or(model, "(default)"), err)
	}
	return last, err
}

func (b ACPBackend) runCLI(ctx context.Context, spec RunSpec, onEvent func(Event)) (string, error) {
	if spec.Runtime == "claude-code" || spec.Runtime == "claude" || spec.Runtime == "antigravity" {
		return (DockerCLIBackend{
			DockerBin:    b.DockerBin,
			ModelBaseURL: b.ModelBaseURL,
			ModelID:      b.ModelID,
			ModelAPIKey:  b.ModelAPIKey,
		}).RunCLI(ctx, spec, onEvent)
	}
	bin := dockerOrDefault(b.DockerBin)
	runCtx, cancel := context.WithCancel(ctx)
	defer cancel()
	if err := EnsureWorkerContainer(runCtx, bin, spec); err != nil {
		return "", err
	}

	env, envNames := os.Environ(), []string(nil)
	if spec.Runtime == "opencode" || spec.Runtime == "" {
		modelID := spec.Model
		if modelID == "" {
			modelID = b.ModelID
		}
		if modelID == "" {
			modelID = "deep"
		}
		cfg := ""
		if spec.BrokerURL != "" && spec.BrokerToken != "" {
			cfg = BuildCodexOpenCodeConfig(modelID, spec.BrokerURL, spec.BrokerToken)
		} else if b.ModelBaseURL != "" {
			cfg = BuildOpenCodeConfig(modelID, b.ModelBaseURL, b.ModelAPIKey)
		}
		if cfg != "" {
			env = append(env, "OPENCODE_CONFIG_CONTENT="+cfg)
			envNames = append(envNames, "OPENCODE_CONFIG_CONTENT")
		}
	}

	run := agentRun{hostDir: spec.ControlDir, name: "agent"}
	if spec.RunName != "" {
		run.name = spec.RunName
	}
	if err := PrepareControlDir(spec.ControlDir); err != nil {
		return "", err
	}
	if !run.started() {
		if err := startAgent(runCtx, bin, spec.WorkerName, run, env, envNames, true,
			BuildRuntimeCommand(spec.Runtime, spec.Model, spec.Prompt)); err != nil {
			return "", err
		}
	}
	out, err := newOutFollower(runCtx, run, func() bool { return agentAlive(bin, spec.WorkerName, run) })
	if err != nil {
		return "", err
	}
	defer out.Close()
	// Stopping the job ends the agent inside the container; no client
	// process carries it.
	stopKill := context.AfterFunc(runCtx, func() { stopAgent(bin, spec.WorkerName, run) })
	defer stopKill()

	sess := NewACPSession(out, appendWriter{path: run.host("in")}, cancel)
	sess.afterTurn = spec.AfterTurn
	if b.ModelRetryWindow > 0 {
		sess.modelRetryWindow = b.ModelRetryWindow
	}
	if spec.BrokerURL != "" && b.FrontierRetryWindow > 0 {
		sess.modelRetryWindow = b.FrontierRetryWindow
	}
	sess.sent = readSentRequests(run.host("in"))
	regKey := spec.Env["VAPULA_THREAD_ID"]
	if regKey == "" {
		regKey = spec.WorkerName
	}
	b.Registry.Register(regKey, sess)
	defer func() {
		sess.closed.Store(true)
		b.Registry.Unregister(regKey)
		stopAgent(bin, spec.WorkerName, run)
	}()

	last, err := sess.RunPromptLoop(runCtx, "/workspace", spec.Prompt, onEvent)
	if err != nil {
		if runCtx.Err() != nil || errors.Is(err, errMidThoughtEnd) {
			return last, err
		}
		// The stream ending usually means the agent is exiting; give it a
		// moment to record its exit code.
		code, known := waitForExit(run, 10*time.Second)
		return last, workerExitError(err, agentExit{code: code, known: known}, bin, spec.WorkerName, run.errTail(2000), run.oomBaseline())
	}
	return last, nil
}

// RunPromptLoop executes ACP initialize -> session/new -> session/prompt and
// continues with any queued steering prompts until the session settles.
func (s *ACPSession) RunPromptLoop(ctx context.Context, cwd, initialPrompt string, onEvent func(Event)) (string, error) {
	sc := bufio.NewScanner(s.r)
	sc.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)

	// Requests sent before this session attached are not sent again: their
	// answers are read from the agent's output log, from its start.
	prior := recoverACPRequests(s.sent)
	s.nextID.Store(prior.maxID)
	s.earlier = prior.earlierPrompts()
	s.thoughtNudges = prior.thoughtNudges
	answered := prior.answered
	answerPermission := func(reqID any, method string) {
		if method != "session/request_permission" || answered[fmt.Sprint(reqID)] {
			return
		}
		answered[fmt.Sprint(reqID)] = true
		_ = s.sendJSON(map[string]any{
			"jsonrpc": "2.0", "id": reqID,
			"result": map[string]any{"outcome": map[string]any{"outcome": "selected", "optionId": "allow_once"}},
		})
	}

	if err := s.openSession(sc, cwd, prior); err != nil {
		return "", err
	}

	curPrompt, pendingPrompt := initialPrompt, prior.promptID
	var lastMsg string
	retryStart, retries := time.Time{}, 0
	for {
		if ctx.Err() != nil {
			return lastMsg, ctx.Err()
		}
		// The last prompt sent before attaching is still the turn in
		// progress (or just finished): wait for its answer, do not resend.
		pID := pendingPrompt
		pendingPrompt = 0
		if pID == 0 {
			pID = s.nextID.Add(1)
			if err := s.sendJSON(map[string]any{
				"jsonrpc": "2.0", "id": pID, "method": "session/prompt",
				"params": map[string]any{
					"sessionId": s.sessionID,
					"prompt":    []map[string]string{{"type": "text", "text": curPrompt}},
				},
			}); err != nil {
				return lastMsg, err
			}
		}
		var msgBuf strings.Builder
		var msgID string
		flushMsg := func() {
			txt := strings.TrimSpace(msgBuf.String())
			if txt == "" {
				msgBuf.Reset()
				return
			}
			lastMsg = txt
			if onEvent != nil {
				id := msgID
				if id == "" {
					id = fmt.Sprintf("msg-o%d", s.lineOff)
				}
				onEvent(Event{ID: id, Kind: "acp_message", Text: txt, Timestamp: time.Now()})
			}
			msgBuf.Reset()
			msgID = ""
		}

		loop := loopGuard{limit: s.loopLimit}
		_, err := s.waitForResponse(sc, pID, func(u map[string]any) {
			// An earlier turn replayed after a reattach was already handled;
			// its repeats must not cancel the turn in progress.
			if len(s.earlier) == 0 && !loop.counts(u, s.sendCancel) {
				return
			}
			// Any output means the model server is answering again, so a
			// later failure starts a fresh retry window.
			retryStart, retries = time.Time{}, 0
			s.handleSessionUpdate(u, &msgBuf, &msgID, flushMsg, onEvent)
		}, answerPermission)
		flushMsg()
		if loop.tripped {
			if next, ok := s.steered(); ok {
				curPrompt = next
				continue
			}
			if err := s.loopRestart(sc, cwd, &loop, onEvent); err != nil {
				return lastMsg, err
			}
			curPrompt = modelLoopRestartNote + initialPrompt
			continue
		}
		if err != nil {
			// If steered mid-turn, session/cancel causes a cancelled response; drain steerCh.
			if next, ok := s.steered(); ok {
				curPrompt = next
				continue
			}
			// The model server failed the turn (restart, overload, malformed
			// history). The session and the work in it are intact: wait and
			// ask the model to carry on, as a person would in a live session.
			end := turnEnd(err)
			if end == nil {
				if retryStart.IsZero() {
					retryStart = time.Now()
				}
				if time.Since(retryStart) >= s.modelRetryWindow {
					return lastMsg, fmt.Errorf("%w: model server kept failing for %s: %v", ErrModelUnavailable, s.modelRetryWindow, err)
				}
				wait := s.modelRetryBackoff[min(retries, len(s.modelRetryBackoff)-1)]
				retries++
				if onEvent != nil {
					var rpcErr *acpRPCError // end is nil only for one
					errors.As(err, &rpcErr)
					onEvent(Event{ID: fmt.Sprintf("model-retry-%d", time.Now().UnixNano()), Kind: "model_retry",
						Text: fmt.Sprintf("model server error, continuing the same session in %s (retry %d): %s", wait, retries, rpcErr.Message), Timestamp: time.Now()})
				}
				select {
				case <-ctx.Done():
					return lastMsg, ctx.Err()
				case <-time.After(wait):
				}
				curPrompt = modelRetryPrompt
				continue
			}
			return lastMsg, end
		}
		retryStart, retries = time.Time{}, 0
		if next, ok := s.steered(); ok {
			curPrompt = next
			continue
		}
		if next, err := s.turnNudge(onEvent); err != nil {
			return "", err
		} else if next != "" {
			curPrompt = next
			continue
		}
		if s.afterTurn != nil {
			if next := s.afterTurn(ctx, onEvent); next != "" && ctx.Err() == nil {
				curPrompt = next
				continue
			}
		}
		s.replaySubagents(sc, cwd, onEvent)
		return lastMsg, ctx.Err()
	}
}

// steered returns a steering message sent during the turn, if any.
func (s *ACPSession) steered() (string, bool) {
	select {
	case next := <-s.steerCh:
		return next, true
	default:
		return "", false
	}
}

// waitForResponse reads until the response to wantID. Session updates go to
// onUpdate; a response to an earlier prompt (replayed after a reattach) ends
// that prompt's turn in s.earlier.
func (s *ACPSession) waitForResponse(sc *bufio.Scanner, wantID int64, onUpdate func(map[string]any), onRequest func(any, string)) (map[string]any, error) {
	s.thoughtOnly = false
	for sc.Scan() {
		s.lineOff = s.readOff
		s.readOff += int64(len(sc.Bytes())) + 1
		line := strings.TrimSpace(sc.Text())
		if line == "" || !strings.HasPrefix(line, "{") {
			continue
		}
		var msg map[string]any
		if err := json.Unmarshal([]byte(line), &msg); err != nil {
			continue
		}
		if method, ok := msg["method"].(string); ok {
			if method == "session/update" && onUpdate != nil {
				if params, ok := msg["params"].(map[string]any); ok {
					if u, ok := params["update"].(map[string]any); ok {
						onUpdate(u)
					}
				}
			} else if reqID, hasID := msg["id"]; hasID && onRequest != nil {
				onRequest(reqID, method)
			}
			continue
		}
		idFloat, ok := msg["id"].(float64)
		delete(s.earlier, int64(idFloat))
		if ok && int64(idFloat) == wantID {
			if errObj, hasErr := msg["error"]; hasErr && errObj != nil {
				return nil, newACPRPCError(errObj)
			}
			res, _ := msg["result"].(map[string]any)
			return res, nil
		}
	}
	if err := sc.Err(); err != nil {
		return nil, err
	}
	return nil, io.EOF
}

func (s *ACPSession) handleSessionUpdate(u map[string]any, msgBuf *strings.Builder, msgID *string, flushMsg func(), onEvent func(Event)) {
	kind, _ := u["sessionUpdate"].(string)
	switch kind {
	case "agent_thought_chunk":
		s.thoughtOnly = len(s.earlier) == 0
		if onEvent != nil {
			onEvent(Event{ID: fmt.Sprintf("th-o%d", s.lineOff), Kind: "acp_thought", Timestamp: time.Now()})
		}
	case "agent_message_chunk":
		if id, _ := u["messageId"].(string); id != "" && *msgID != "" && id != *msgID {
			flushMsg()
		}
		if id, _ := u["messageId"].(string); id != "" {
			*msgID = id
		}
		if content, ok := u["content"].(map[string]any); ok {
			if txt, _ := content["text"].(string); txt != "" {
				s.thoughtOnly = s.thoughtOnly && strings.TrimSpace(txt) == ""
				msgBuf.WriteString(txt)
			}
		}
	case "tool_call", "tool_call_update":
		s.thoughtOnly = false
		flushMsg()
		if pid := backgroundStarted(u); pid != "" {
			s.background = append(s.background, pid)
		}
		s.noteSubagent(u)
		if onEvent == nil {
			return
		}
		onEvent(s.toolUpdate(u))
	}
}

func extractACPContent(v any) string {
	arr, ok := v.([]any)
	if !ok {
		return ""
	}
	var b strings.Builder
	for _, item := range arr {
		m, ok := item.(map[string]any)
		if !ok {
			continue
		}
		if inner, ok := m["content"].(map[string]any); ok {
			if txt, _ := inner["text"].(string); txt != "" {
				b.WriteString(txt)
			}
		} else if txt, _ := m["text"].(string); txt != "" {
			b.WriteString(txt)
		}
	}
	return b.String()
}

// openSession runs initialize and session/new, or, when the request log
// shows they were sent before this session attached, reads their answers.
func (s *ACPSession) openSession(sc *bufio.Scanner, cwd string, prior acpPrior) error {
	initID := prior.initID
	if initID == 0 {
		initID = s.nextID.Add(1)
		if err := s.sendJSON(map[string]any{
			"jsonrpc": "2.0", "id": initID, "method": "initialize",
			"params": map[string]any{"protocolVersion": 1, "clientCapabilities": map[string]any{}},
		}); err != nil {
			return fmt.Errorf("%w: acp initialize write: %v", ErrStartupEnv, err)
		}
	}
	res, err := s.waitForResponse(sc, initID, nil, nil)
	if err != nil {
		return fmt.Errorf("%w: acp initialize: %v", ErrStartupEnv, err)
	}
	caps, _ := res["agentCapabilities"].(map[string]any)
	s.canLoad, _ = caps["loadSession"].(bool)

	// A second session/new in the log is a fresh session that took over
	// from a looping one (vap-c9rd); only one such restart is made.
	s.restarted = prior.sessions > 1
	return s.newSession(sc, cwd, prior.newID)
}

// newSession sends session/new (or, when newID is set, reads the answer to
// the one already sent) and makes its session the current one.
func (s *ACPSession) newSession(sc *bufio.Scanner, cwd string, newID int64) error {
	if newID == 0 {
		newID = s.nextID.Add(1)
		if err := s.sendJSON(map[string]any{
			"jsonrpc": "2.0", "id": newID, "method": "session/new",
			"params": map[string]any{"cwd": cwd, "mcpServers": []any{}},
		}); err != nil {
			return fmt.Errorf("%w: acp session/new write: %v", ErrStartupEnv, err)
		}
	}
	res, err := s.waitForResponse(sc, newID, nil, nil)
	if err != nil {
		return fmt.Errorf("%w: acp session/new: %v", ErrStartupEnv, err)
	}
	sid, _ := res["sessionId"].(string)
	if sid == "" {
		return fmt.Errorf("%w: acp session/new missing sessionId", ErrStartupEnv)
	}
	s.sessionID = sid
	return nil
}

// acpPrior is what an agent's request log says was already sent to it.
type acpPrior struct {
	maxID, initID, newID, promptID int64
	sessions                       int             // session/new requests sent
	thoughtNudges                  int             // mid-thought nudges already sent
	prompts                        []int64         // every session/prompt sent, in order
	answered                       map[string]bool // agent requests already answered
}

// earlierPrompts are the prompts sent before the last one.
func (p acpPrior) earlierPrompts() map[int64]bool {
	m := map[int64]bool{}
	for _, id := range p.prompts {
		if id != p.promptID {
			m[id] = true
		}
	}
	return m
}

// recoverACPRequests reads a request log in order.
func recoverACPRequests(sent []map[string]any) acpPrior {
	p := acpPrior{answered: map[string]bool{}}
	for _, m := range sent {
		idf, _ := m["id"].(float64)
		method, _ := m["method"].(string)
		if method == "" {
			if id, ok := m["id"]; ok {
				p.answered[fmt.Sprint(id)] = true // a reply to the agent's request
			}
			continue
		}
		id := int64(idf)
		p.maxID = max(p.maxID, id)
		switch method {
		case "initialize":
			p.initID = id
		case "session/new":
			p.newID = id
			p.sessions++
		case "session/prompt":
			p.promptID = id
			p.prompts = append(p.prompts, id)
			if ps, _ := m["params"].(map[string]any); extractACPContent(ps["prompt"]) == thoughtCutoffPrompt {
				p.thoughtNudges++
			}
		}
	}
	return p
}

// readSentRequests parses a request log; a torn last line is skipped.
func readSentRequests(path string) []map[string]any {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	var out []map[string]any
	for _, line := range strings.Split(string(raw), "\n") {
		var m map[string]any
		if json.Unmarshal([]byte(strings.TrimSpace(line)), &m) == nil {
			out = append(out, m)
		}
	}
	return out
}
