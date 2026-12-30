package broker

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"regexp"
	"strings"
)

// logEnd writes one log line for an attempt's end (vap-mcxm): the step it
// had reached, the page's message, the tool's exit code and its last
// error line. Never the link, the code or a token: the error line is
// cleaned of addresses and long strings first.
func (m *SignIns) logEnd(a *signInAttempt, step string) {
	line := map[string]any{"event": "signin_end", "provider": a.view.Provider, "attempt": a.view.ID[:min(12, len(a.view.ID))],
		"step": step, "state": a.view.State, "message": a.view.Message, "exit": a.exit,
		"code_taken": a.exchanged, "saved": a.saved, "tool_error": a.toolError}
	if m.Log != nil {
		m.Log(line)
		return
	}
	raw, _ := json.Marshal(line)
	fmt.Fprintln(os.Stdout, string(raw))
}

var (
	errorLine  = regexp.MustCompile(`(?m)^(?:Error|E\d{4} [^\]]*\]) *:? *(.+)$`)
	addressRe  = regexp.MustCompile(`[a-z]+://[^\s"']+`)
	longString = regexp.MustCompile(`[A-Za-z0-9_\-./+=%#]{24,}`)
)

// toolErrorLine is the tool's last "Error: ..." line with addresses and
// long strings (a code or a token) replaced, at most 200 characters.
func toolErrorLine(text []byte) string {
	all := errorLine.FindAllSubmatch(text, -1)
	if len(all) == 0 {
		return ""
	}
	s := string(all[len(all)-1][1])
	s = addressRe.ReplaceAllString(s, "<address>")
	s = longString.ReplaceAllString(s, "<hidden>")
	if r := []rune(strings.TrimSpace(s)); len(r) > 200 {
		s = string(r[:200])
	}
	return strings.TrimSpace(s)
}

// exitCode is a finished command's exit code: 0, the code, or -1 when it
// did not exit on its own.
func exitCode(err error) int {
	var ee *exec.ExitError
	switch {
	case err == nil:
		return 0
	case errors.As(err, &ee):
		return ee.ExitCode()
	}
	return -1
}
