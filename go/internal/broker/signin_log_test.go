package broker

import (
	"encoding/json"
	"strings"
	"sync"
	"testing"
)

// vap-mcxm: each page sign-in's end is logged with the step it reached,
// the tool's exit code and its error, and the page says which step failed.
// The log never carries the pasted code, the link or a token.
func TestGeminiSignInEndsAreLoggedByStep(t *testing.T) {
	for _, c := range []struct {
		name, code, msg string
		exit            int
		taken           bool
		toolError       string
	}{
		{"refused code", "bad-code", msgCodeRefused, 1, false, `token exchange failed: oauth2: "invalid_grant" "Malformed auth code."`},
		{"older page", "https://antigravity.google/oauth-callback?code=4%2F0Aold&state=old", msgOtherPage, 1, false, "oauth callback state mismatch"},
		{"no file", "nofile#code", msgNoFile, 4, true, ""},
		{"saved", "good#code", msgDone, 0, true, ""},
	} {
		t.Run(c.name, func(t *testing.T) {
			r := newAgyRig(t, false)
			var mu sync.Mutex
			var lines []map[string]any
			r.m.Log = func(l map[string]any) { mu.Lock(); lines = append(lines, l); mu.Unlock() }
			v, err := r.m.Start("antigravity")
			if err != nil {
				t.Fatal(err)
			}
			v = r.waitFor(t, v.ID, SignInWaiting)
			if _, err := r.m.Code(v.ID, c.code); err != nil {
				t.Fatal(err)
			}
			v = r.waitFor(t, v.ID, SignInFailed, SignInDone)
			if v.Message != c.msg {
				t.Fatalf("message %q, want %q", v.Message, c.msg)
			}
			r.waitClean(t)
			mu.Lock()
			defer mu.Unlock()
			if len(lines) != 1 {
				t.Fatalf("log lines %v", lines)
			}
			l := lines[0]
			if l["step"] != SignInChecking || l["exit"] != c.exit || l["code_taken"] != c.taken || l["tool_error"] != c.toolError || l["message"] != c.msg {
				t.Fatalf("log %v", l)
			}
			raw, _ := json.Marshal(l)
			for _, secret := range []string{c.code, "4%2F0Aold", "accounts.google.com", "ACCESS-MARKER", "REFRESH-MARKER"} {
				if strings.Contains(string(raw), secret) {
					t.Fatalf("log carries %q: %s", secret, raw)
				}
			}
		})
	}
}

func TestToolErrorLineHidesCodesAndAddresses(t *testing.T) {
	got := toolErrorLine([]byte("Paste:\nError: exchange of 4/0AeanS0aBcDeFgHiJkLmNoPqRsTuVwXyZ at https://oauth2.googleapis.com/token failed\n"))
	if got != "exchange of <hidden> at <address> failed" {
		t.Fatalf("got %q", got)
	}
}
