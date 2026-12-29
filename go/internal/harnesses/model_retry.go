package harnesses

import (
	"bufio"
	"errors"
	"fmt"
	"slices"
	"strings"
	"time"
	"unicode"
)

var defaultModelRetryBackoff = []time.Duration{5 * time.Second, 15 * time.Second, 30 * time.Second, 60 * time.Second, 2 * time.Minute}

// modelRetryPrompt is sent into the same session after the model server failed
// a turn. It is a user message, so it also repairs a history that ended with
// two assistant messages.
const modelRetryPrompt = "The model server returned an error and your last turn was interrupted. Nothing in the workspace was lost. Continue the task from where you left off."

// ErrModelUnavailable marks a run handed back because the model server kept
// failing; it is an infrastructure fault, never charged to the job.
var ErrModelUnavailable = errors.New("model server unavailable")

// acpRPCError is a JSON-RPC error returned for an ACP request.
type acpRPCError struct {
	Code    int
	Message string
	raw     any
}

func newACPRPCError(obj any) *acpRPCError {
	e := &acpRPCError{raw: obj}
	if m, ok := obj.(map[string]any); ok {
		if c, ok := m["code"].(float64); ok {
			e.Code = int(c)
		}
		e.Message, _ = m["message"].(string)
	}
	return e
}

func (e *acpRPCError) Error() string { return fmt.Sprintf("acp error: %v", e.raw) }

// permanent reports errors that a retry cannot fix: the configured model or
// its credentials are wrong.
func (e *acpRPCError) permanent() bool {
	msg := strings.ToLower(e.Message)
	for _, s := range []string{"unknown model", "model not found", "no such model", "invalid api key", "unauthorized", "forbidden", "method not found"} {
		if strings.Contains(msg, s) {
			return true
		}
	}
	return e.Code == -32601 || e.Code == -32602
}

// defaultLoopLimit is how many identical stream chunks in a row mark a model
// stuck repeating itself. On 2026-12-11 a local model streamed the thought
// chunk "/////" 18,682 times; real reasoning does not repeat one chunk this
// often.
const defaultLoopLimit = 500

// loopQuiet is how many identical chunks in a row still count as activity.
const loopQuiet = 20

// modelLoopRestartNote heads the task when a fresh session takes over from
// one whose model kept repeating itself: the looping context is dropped, the
// workspace is not.
const modelLoopRestartNote = "An earlier session on this task was stopped because the model kept repeating the same output. " +
	"This is a fresh session in the same workspace: its changes so far are still there. " +
	"Start by checking them (git status, git diff), then finish the task.\n\nThe task:\n\n"

type chunkVerdict int

const (
	chunkNew chunkVerdict = iota
	chunkRepeated
	chunkLoopDetected
)

// loopGuard spots one turn's stream degenerating: one chunk repeated limit
// times in a row, or (noveltyGuard) text that stops bringing anything new
// between tool calls.
type loopGuard struct {
	limit   int
	last    string // kind and text of the chunk being repeated
	text    string // its text, for the event
	repeats int
	tripped bool
	novelty noveltyGuard
}

// see classifies one session update. Only message and thought chunks with
// text can repeat; anything else starts the repeat count over, and a tool
// call also starts the novelty window over.
func (l *loopGuard) see(u map[string]any) chunkVerdict {
	kind, _ := u["sessionUpdate"].(string)
	text := ""
	if content, ok := u["content"].(map[string]any); ok {
		text, _ = content["text"].(string)
	}
	if kind == "tool_call" || kind == "tool_call_update" {
		l.novelty.toolCall()
	}
	if (kind != "agent_thought_chunk" && kind != "agent_message_chunk") || text == "" {
		l.last, l.repeats = "", 0
		return chunkNew
	}
	if !l.tripped && l.limit > 0 && l.novelty.text(text) {
		l.tripped = true
		return chunkLoopDetected
	}
	key := kind + "\x00" + loopKey(text)
	if key != l.last {
		l.last, l.text, l.repeats = key, text, 1
		return chunkNew
	}
	l.repeats++
	switch {
	case l.tripped:
		return chunkRepeated
	case l.limit > 0 && l.repeats >= l.limit:
		l.tripped = true
		return chunkLoopDetected
	case l.repeats > loopQuiet:
		return chunkRepeated
	}
	return chunkNew
}

// reason says how the turn degenerated, for the event and the job's reason.
func (l *loopGuard) reason() string {
	if l.novelty.tripped {
		return l.novelty.reason()
	}
	return fmt.Sprintf("the model repeated %q %d times in a row", l.text, l.limit)
}

// loopKey is what a chunk is compared by. A chunk made only of one or two
// symbols (and spaces), with no letters or digits, is keyed by those symbols, so "/",
// "//" and "/////" count as one chunk repeating. On 2026-12-11 a local model
// streamed these mixed, and never more than 153 identical chunks in a row.
func loopKey(text string) string {
	var set []rune
	for _, r := range text {
		if unicode.IsSpace(r) {
			continue
		}
		if unicode.IsLetter(r) || unicode.IsDigit(r) {
			return text
		}
		if !slices.Contains(set, r) {
			if len(set) == 2 {
				return text
			}
			set = append(set, r)
		}
	}
	if len(set) == 0 {
		return text
	}
	slices.Sort(set)
	return "\x01" + string(set)
}

// counts handles one session update for the loop guard and reports whether
// it is progress. A repeated chunk is not: it neither resets the model retry
// window nor counts as activity, so the idle stop still fires if the agent
// ignores the cancel. The update that trips the guard sends cancel.
func (l *loopGuard) counts(u map[string]any, cancel func()) bool {
	switch l.see(u) {
	case chunkLoopDetected:
		go cancel()
		return false
	case chunkRepeated:
		kind, _ := u["sessionUpdate"].(string)
		return kind != "agent_thought_chunk"
	}
	return true
}

// loopRestart decides what follows a turn cancelled for degenerate output
// (vap-c9rd): the first time, a fresh session takes over, since the same
// context tends to loop again; if the fresh session degenerates too, the run
// ends with ErrModelDegenerate: the job fails with the reason and is not run
// on this model again (vap-39xd).
func (s *ACPSession) loopRestart(sc *bufio.Scanner, cwd string, loop *loopGuard, onEvent func(Event)) error {
	if s.restarted {
		return fmt.Errorf("%w: in a fresh session too, %s", ErrModelDegenerate, loop.reason())
	}
	if err := s.newSession(sc, cwd, 0); err != nil {
		return fmt.Errorf("%w: fresh session after a model loop: %v", ErrModelUnavailable, err)
	}
	s.restarted = true
	if onEvent != nil {
		onEvent(Event{ID: fmt.Sprintf("model-loop-%d", time.Now().UnixNano()), Kind: "model_retry",
			Text: loop.reason() + "; stopped that session and started a fresh one in the same workspace", Timestamp: time.Now()})
	}
	return nil
}
