package harnesses

import (
	"bufio"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"strings"
	"sync"
	"time"
)

// An OpenCode agent can hand work to a subagent, which runs in a session of
// its own. Over ACP the agent streams only its own session: the subagent
// call shows (rawOutput.metadata.sessionID names the child session), but
// the subagent's own tool calls never arrive (vap-wbar.5). After the run,
// each child session is loaded (session/load replays its history) and its
// tool calls are recorded with parentCallId set to the call that started
// it, so the job page nests them under that call.

// While the agent waits for its subagent, OpenCode also streams the
// subagent's calls in the parent session, with callId
// "<child session>:<call>". Those are nested as they arrive, and the replay
// skips them so no call is shown twice.

// subagentRun is a subagent call and the session its work ran in.
type subagentRun struct{ session, call string }

// noteSubagent records the child session a tool update reports, once.
func (s *ACPSession) noteSubagent(u map[string]any) {
	out, _ := u["rawOutput"].(map[string]any)
	meta, _ := out["metadata"].(map[string]any)
	child, _ := meta["sessionID"].(string)
	call, _ := u["toolCallId"].(string)
	if child == "" || child == s.sessionID || call == "" {
		return
	}
	for _, r := range s.subagents {
		if r.session == child {
			return
		}
	}
	s.subagents = append(s.subagents, subagentRun{session: child, call: call})
}

// toolUpdate is the event for a tool update in the agent's own stream.
func (s *ACPSession) toolUpdate(u map[string]any) Event {
	call, _ := u["toolCallId"].(string)
	if child, _, ok := strings.Cut(call, ":"); ok {
		for _, r := range s.subagents {
			if r.session == child {
				if s.streamed == nil {
					s.streamed = map[string]bool{}
				}
				s.streamed[call] = true
				return toolCallEvent(u, child, r.call)
			}
		}
	}
	return toolCallEvent(u, s.sessionID, "")
}

// replaySubagents loads each noted child session and records its tool
// calls under the subagent call. An agent that cannot load sessions, or
// fails to, leaves the subagent call shown alone.
func (s *ACPSession) replaySubagents(sc *bufio.Scanner, cwd string, onEvent func(Event)) {
	runs := s.subagents
	s.subagents = nil
	if !s.canLoad || onEvent == nil {
		return
	}
	for _, r := range runs {
		if !s.loadSubagent(sc, cwd, r, onEvent) {
			return
		}
	}
}

// subagentLoadTimeout bounds one session/load: the run is over, and an
// agent that never answers must not hold the job open.
var subagentLoadTimeout = 2 * time.Minute

var errLoadTimeout = errors.New("no answer to session/load")

// loadSubagent replays one child session; false means stop reading the
// agent (it closed its output, or did not answer in time).
func (s *ACPSession) loadSubagent(sc *bufio.Scanner, cwd string, r subagentRun, onEvent func(Event)) bool {
	id := s.nextID.Add(1)
	if err := s.sendJSON(map[string]any{
		"jsonrpc": "2.0", "id": id, "method": "session/load",
		"params": map[string]any{"sessionId": r.session, "cwd": cwd, "mcpServers": []any{}},
	}); err != nil {
		return false
	}
	// Events from a load that ran out of time are dropped, not sent after
	// the run has returned.
	var mu sync.Mutex
	open := true
	emit := func(ev Event) {
		mu.Lock()
		defer mu.Unlock()
		if open {
			onEvent(ev)
		}
	}
	done := make(chan error, 1)
	go func() {
		_, err := s.waitForResponse(sc, id, func(u map[string]any) {
			call, _ := u["toolCallId"].(string)
			if s.streamed[r.session+":"+call] {
				return
			}
			if kind, _ := u["sessionUpdate"].(string); kind == "tool_call" || kind == "tool_call_update" {
				emit(toolCallEvent(u, r.session, r.call))
			}
		}, nil)
		done <- err
	}()
	var err error
	select {
	case err = <-done:
	case <-time.After(subagentLoadTimeout):
		err = fmt.Errorf("%w in %s", errLoadTimeout, subagentLoadTimeout)
	}
	stop := errors.Is(err, io.EOF) || errors.Is(err, errLoadTimeout)
	if err != nil && !errors.Is(err, io.EOF) {
		emit(Event{ID: "subagent-load-" + r.session, Kind: "subagent_load",
			Text: fmt.Sprintf("could not read subagent session %s: %v", r.session, err), Timestamp: time.Now()})
	}
	if stop {
		mu.Lock()
		open = false
		mu.Unlock()
	}
	return !stop
}

// toolCallEvent is the timeline event for one ACP tool update. messageID is
// the session it ran in; parentCallID, for a subagent's call, is the call
// that started the subagent.
func toolCallEvent(u map[string]any, messageID, parentCallID string) Event {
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
	ev := map[string]any{
		"id":        "tc-" + callID + "-" + status,
		"type":      "tool_call",
		"tool":      tool,
		"callId":    callID,
		"messageId": messageID,
		"status":    status,
		"args":      u["rawInput"],
		"output":    extractACPContent(u["content"]),
		"title":     title,
		"timestamp": time.Now().UTC().UnixMilli(),
	}
	if parentCallID != "" {
		ev["parentCallId"] = parentCallID
	}
	payload, _ := json.Marshal(ev)
	return Event{ID: "tc-" + callID + "-" + status, Kind: "acp_tool_call", Text: string(payload), Timestamp: time.Now()}
}
