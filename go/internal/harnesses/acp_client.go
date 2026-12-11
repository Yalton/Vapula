package harnesses

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"strings"
	"sync"
	"sync/atomic"
	"time"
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
}

// NewACPSession constructs an ACPSession over raw reader/writer pipes.
func NewACPSession(r io.Reader, w io.Writer, cancel context.CancelFunc) *ACPSession {
	return &ACPSession{
		r:        r,
		w:        w,
		steerCh:  make(chan string, 8),
		cancelFn: cancel,

		modelRetryWindow:  DefaultModelRetryWindow,
		modelRetryBackoff: defaultModelRetryBackoff,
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

	oomBefore := oomKillCount(bin, spec.WorkerName)
	cmd := exec.Command(bin, workerExecArgs(spec.WorkerName, true, envNames, agentPIDFile,
		BuildRuntimeCommand(spec.Runtime, spec.Model, spec.Prompt)...)...)
	cmd.Env = env
	stdin, err := cmd.StdinPipe()
	if err != nil {
		return "", fmt.Errorf("%w: stdin pipe: %v", ErrStartupEnv, err)
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return "", fmt.Errorf("%w: stdout pipe: %v", ErrStartupEnv, err)
	}
	var stderrBuf strings.Builder
	cmd.Stderr = &stderrBuf
	if err := cmd.Start(); err != nil {
		return "", fmt.Errorf("%w: docker exec: %v", ErrStartupEnv, err)
	}
	// Killing the exec client does not stop the agent inside the container,
	// so a cancel or idle stop kills its process group directly.
	stopKill := context.AfterFunc(runCtx, func() {
		killWorkerExec(bin, spec.WorkerName, agentPIDFile)
		// If the kill inside the container missed, ending the client still
		// closes the stream so nothing here blocks.
		_ = cmd.Process.Kill()
	})
	defer stopKill()

	sess := NewACPSession(stdout, stdin, cancel)
	sess.afterTurn = spec.AfterTurn
	regKey := spec.Env["VAPULA_THREAD_ID"]
	if regKey == "" {
		regKey = spec.WorkerName
	}
	b.Registry.Register(regKey, sess)
	waitCh := make(chan error, 1)
	go func() { waitCh <- cmd.Wait() }()
	defer func() {
		sess.closed.Store(true)
		b.Registry.Unregister(regKey)
		_ = stdin.Close()
		killWorkerExec(bin, spec.WorkerName, agentPIDFile)
		_ = cmd.Process.Kill()
		<-waitCh
		reapWorkerProcesses(bin, spec.WorkerName)
	}()

	last, err := sess.RunPromptLoop(runCtx, "/workspace", spec.Prompt, onEvent)
	if err != nil {
		if runCtx.Err() != nil {
			return last, err
		}
		// The stream ending usually means the agent is exiting; give the exec
		// client a moment so its exit code is known.
		clientErr := waitForClientExit(waitCh, 10*time.Second)
		return last, workerExitError(err, clientErr, bin, spec.WorkerName, stderrBuf.String(), oomBefore)
	}
	return last, nil
}

// RunPromptLoop executes ACP initialize -> session/new -> session/prompt and
// continues with any queued steering prompts until the session settles.
func (s *ACPSession) RunPromptLoop(ctx context.Context, cwd, initialPrompt string, onEvent func(Event)) (string, error) {
	sc := bufio.NewScanner(s.r)
	sc.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)

	initID := s.nextID.Add(1)
	if err := s.sendJSON(map[string]any{
		"jsonrpc": "2.0", "id": initID, "method": "initialize",
		"params": map[string]any{"protocolVersion": 1, "clientCapabilities": map[string]any{}},
	}); err != nil {
		return "", fmt.Errorf("%w: acp initialize write: %v", ErrStartupEnv, err)
	}
	if _, err := s.waitForResponse(sc, initID, nil, nil); err != nil {
		return "", fmt.Errorf("%w: acp initialize: %v", ErrStartupEnv, err)
	}

	newID := s.nextID.Add(1)
	if err := s.sendJSON(map[string]any{
		"jsonrpc": "2.0", "id": newID, "method": "session/new",
		"params": map[string]any{"cwd": cwd, "mcpServers": []any{}},
	}); err != nil {
		return "", fmt.Errorf("%w: acp session/new write: %v", ErrStartupEnv, err)
	}
	res, err := s.waitForResponse(sc, newID, nil, nil)
	if err != nil {
		return "", fmt.Errorf("%w: acp session/new: %v", ErrStartupEnv, err)
	}
	sid, _ := res["sessionId"].(string)
	if sid == "" {
		return "", fmt.Errorf("%w: acp session/new missing sessionId", ErrStartupEnv)
	}
	s.sessionID = sid

	curPrompt := initialPrompt
	var lastMsg string
	var retryStart time.Time
	retries := 0
	for {
		if ctx.Err() != nil {
			return lastMsg, ctx.Err()
		}
		pID := s.nextID.Add(1)
		if err := s.sendJSON(map[string]any{
			"jsonrpc": "2.0", "id": pID, "method": "session/prompt",
			"params": map[string]any{
				"sessionId": s.sessionID,
				"prompt":    []map[string]string{{"type": "text", "text": curPrompt}},
			},
		}); err != nil {
			return lastMsg, err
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
					id = fmt.Sprintf("msg-%d", time.Now().UnixNano())
				}
				onEvent(Event{ID: id, Kind: "acp_message", Text: txt, Timestamp: time.Now()})
			}
			msgBuf.Reset()
			msgID = ""
		}

		_, err := s.waitForResponse(sc, pID, func(u map[string]any) {
			// Any output means the model server is answering again, so a
			// later failure starts a fresh retry window.
			retryStart, retries = time.Time{}, 0
			s.handleSessionUpdate(u, &msgBuf, &msgID, flushMsg, onEvent)
		}, func(reqID any, method string) {
			if method == "session/request_permission" {
				_ = s.sendJSON(map[string]any{
					"jsonrpc": "2.0", "id": reqID,
					"result": map[string]any{"outcome": map[string]any{"outcome": "selected", "optionId": "allow_once"}},
				})
			}
		})
		flushMsg()
		if err != nil {
			// If steered mid-turn, session/cancel causes a cancelled response; drain steerCh.
			select {
			case next := <-s.steerCh:
				curPrompt = next
				continue
			default:
			}
			// The model server failed the turn (restart, overload, malformed
			// history). The session and the work in it are intact: wait and
			// ask the model to carry on, as a person would in a live session.
			var rpcErr *acpRPCError
			if errors.As(err, &rpcErr) && !rpcErr.permanent() {
				if retryStart.IsZero() {
					retryStart = time.Now()
				}
				if time.Since(retryStart) >= s.modelRetryWindow {
					return lastMsg, fmt.Errorf("%w: model server kept failing for %s: %v", ErrModelUnavailable, s.modelRetryWindow, err)
				}
				wait := s.modelRetryBackoff[min(retries, len(s.modelRetryBackoff)-1)]
				retries++
				if onEvent != nil {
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
			return lastMsg, err
		}
		retryStart, retries = time.Time{}, 0
		select {
		case next := <-s.steerCh:
			curPrompt = next
			continue
		default:
		}
		if s.afterTurn != nil {
			if next := s.afterTurn(ctx, onEvent); next != "" && ctx.Err() == nil {
				curPrompt = next
				continue
			}
		}
		return lastMsg, ctx.Err()
	}
}

func (s *ACPSession) waitForResponse(sc *bufio.Scanner, wantID int64, onUpdate func(map[string]any), onRequest func(any, string)) (map[string]any, error) {
	for sc.Scan() {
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
		if idFloat, ok := msg["id"].(float64); ok && int64(idFloat) == wantID {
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
		if onEvent != nil {
			onEvent(Event{ID: fmt.Sprintf("th-%d", time.Now().UnixNano()), Kind: "acp_thought", Timestamp: time.Now()})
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
				msgBuf.WriteString(txt)
			}
		}
	case "tool_call", "tool_call_update":
		flushMsg()
		if onEvent == nil {
			return
		}
		callID, _ := u["toolCallId"].(string)
		tool, _ := u["kind"].(string)
		title, _ := u["title"].(string)
		if tool == "" {
			tool = title
		}
		status, _ := u["status"].(string)
		if status == "" {
			status = "in_progress"
		}
		outText := extractACPContent(u["content"])
		payload, _ := json.Marshal(map[string]any{
			"id":        "tc-" + callID + "-" + status,
			"type":      "tool_call",
			"tool":      tool,
			"callId":    callID,
			"messageId": s.sessionID,
			"status":    status,
			"args":      u["rawInput"],
			"output":    outText,
			"title":     title,
			"timestamp": time.Now().UTC().UnixMilli(),
		})
		onEvent(Event{ID: "tc-" + callID + "-" + status, Kind: "acp_tool_call", Text: string(payload), Timestamp: time.Now()})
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
