package harnesses

import (
	"errors"
	"fmt"
	"strings"
	"time"
)

// An agent's shell tool can start a command in the background (OpenCode
// answers with metadata status "running" and a pid) and the agent can then
// end its turn without waiting for it: "the full verify run is underway in
// the background; I'll report as soon as it completes". Nothing reports
// later, so the job ended done with no result (vap-ygek.31). A turn that
// started background commands gets another turn to wait for them and
// report, at most maxBackgroundNudges times a session.
const maxBackgroundNudges = 2

// backgroundStarted returns the pid of a background command a tool update
// reports as started, or "".
func backgroundStarted(u map[string]any) string {
	out, _ := u["rawOutput"].(map[string]any)
	meta, _ := out["metadata"].(map[string]any)
	if st, _ := meta["status"].(string); st != "running" {
		return ""
	}
	if id, _ := meta["shellID"].(string); id == "" {
		if _, ok := meta["pid"]; !ok {
			return ""
		}
	}
	return fmt.Sprint(meta["pid"])
}

// backgroundNudge is the prompt for a turn that ended with background
// commands started in it.
func backgroundNudge(pids []string) string {
	return "You started a command in the background (pid " + strings.Join(pids, ", ") +
		") and ended your turn without its result. Nothing will report it later: this session ends when you stop. " +
		"Wait for the command to finish, read its output, and then give your final answer based on what it showed."
}

// backgroundWait returns the prompt for another turn when the turn that just
// ended started background commands and nudges remain. It clears the
// turn's record either way.
func (s *ACPSession) backgroundWait(onEvent func(Event)) (string, bool) {
	started := s.background
	s.background = nil
	if len(started) == 0 || s.nudges >= maxBackgroundNudges {
		return "", false
	}
	s.nudges++
	if onEvent != nil {
		onEvent(Event{ID: fmt.Sprintf("background-wait-%d", s.nudges), Kind: "background_wait",
			Text: "the turn ended with background commands started in it; asking the agent to wait for them", Timestamp: time.Now()})
	}
	return backgroundNudge(started), true
}

const thoughtCutoffPrompt = "Your previous turn ended mid-reasoning before you called a tool or wrote a final answer (likely at the output limit). Keep reasoning brief: apply your changes now or write your final answer."

var errMidThoughtEnd = errors.New("the agent stopped mid-reasoning without replying or calling a tool")

// turnNudge nudges for unfinished background commands or a mid-reasoning cutoff (vap-dtcsx).
func (s *ACPSession) turnNudge(onEvent func(Event)) (string, error) {
	if next, ok := s.backgroundWait(onEvent); ok {
		return next, nil
	} else if !s.thoughtOnly {
		return "", nil
	} else if s.thoughtNudges >= 1 {
		return "", errMidThoughtEnd
	}
	s.thoughtNudges++
	if onEvent != nil {
		onEvent(Event{ID: fmt.Sprintf("thought-cutoff-%d", s.thoughtNudges), Kind: "thought_cutoff", Text: "the turn ended mid-reasoning with no reply or tool call; asking the agent to continue briefly", Timestamp: time.Now()})
	}
	return thoughtCutoffPrompt, nil
}
