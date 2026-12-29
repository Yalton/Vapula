package broker

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"
)

// The fake vendor CLIs print what the real ones do (checked against Claude
// Code 2.1.289 and Codex 0.160.0 run through pipes in the worker image),
// plus markers that must never reach the page.
const (
	fakeClaude = `printf 'Opening browser to sign in\n'
printf 'If the browser did not open, visit: https://claude.com/cai/oauth/authorize?code=true&client_id=c&state=s1\n'
printf 'RAWOUTPUT-MARKER\n'
printf 'Paste code here if prompted > '
read code
if [ "$code" = "good#code" ]; then
  printf '{"claudeAiOauth":{"accessToken":"ACCESS-MARKER","refreshToken":"REFRESH-MARKER","expiresAt":4102444800000}}' > "$1/.claude/.credentials.json"
  echo "Login successful."
  exit 0
fi
echo "Login failed: Request failed with status code 400"
exit 1`
	fakeCodex = `printf '1. Open this link in your browser and sign in to your account\n   https://auth.openai.com/codex/device\n\n'
printf '2. Enter this one-time code (expires in 15 minutes)\n   \033[94mABCD-12345\033[0m\n'
sleep 0.3
printf '{"tokens":{"access_token":"ACCESS-MARKER","refresh_token":"REFRESH-MARKER"},"last_refresh":"2026-12-28T00:00:00Z"}' > "$1/.codex/auth.json"
exit 0`
	fakeHang = `printf 'visit: https://claude.com/cai/oauth/authorize?code=true&state=s2\nPaste code here if prompted > '
sleep 30`
	fakeCrash = `echo "npm error network unreachable"; exit 1`
)

type signInRig struct {
	m       *SignIns
	credDir string
	mu      sync.Mutex
	removed []string
}

func newSignInRig(t *testing.T, scripts map[string]string) *signInRig {
	t.Helper()
	home := t.TempDir()
	r := &signInRig{credDir: filepath.Join(home, "credentials")}
	r.m = &SignIns{Home: home, CredentialsDir: r.credDir, TTL: 10 * time.Second, Drivers: SignInDrivers,
		Poll: 20 * time.Millisecond,
		Command: func(d SignInDriver, scratch, name string) []string {
			return []string{"sh", "-c", scripts[d.Provider], "sh", scratch}
		},
		Remove: func(name string) { r.mu.Lock(); r.removed = append(r.removed, name); r.mu.Unlock() }}
	return r
}

func (r *signInRig) waitFor(t *testing.T, id string, states ...string) SignInView {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for {
		v, err := r.m.Status(id)
		if err != nil {
			t.Fatal(err)
		}
		if slices.Contains(states, v.State) {
			return v
		}
		if time.Now().After(deadline) {
			t.Fatalf("sign-in state %q, want one of %v (%s)", v.State, states, v.Message)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

// noLeak fails when a view carries CLI output or a credential.
func noLeak(t *testing.T, v any) {
	t.Helper()
	b, _ := json.Marshal(v)
	for _, mark := range []string{"RAWOUTPUT-MARKER", "ACCESS-MARKER", "REFRESH-MARKER", "good#code", "Login failed", "npm error"} {
		if strings.Contains(string(b), mark) {
			t.Fatalf("the page would see %q: %s", mark, b)
		}
	}
}

// scratchHomes is the sign-in scratch homes still on disk.
func (r *signInRig) scratchHomes() []string {
	m, _ := filepath.Glob(filepath.Join(r.m.Home, signInPrefix+"*"))
	return m
}

func (r *signInRig) waitClean(t *testing.T) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for len(r.scratchHomes()) > 0 || len(r.removedNames()) == 0 {
		if time.Now().After(deadline) {
			t.Fatalf("attempt left scratch %v, removed containers %v", r.scratchHomes(), r.removedNames())
		}
		time.Sleep(10 * time.Millisecond)
	}
}

func (r *signInRig) removedNames() []string {
	r.mu.Lock()
	defer r.mu.Unlock()
	return slices.Clone(r.removed)
}

func TestClaudeSignInFromThePage(t *testing.T) {
	r := newSignInRig(t, map[string]string{"claude": fakeClaude})
	var told []string
	r.m.Installed = func(p string) { told = append(told, p) }
	v, err := r.m.Start("claude")
	if err != nil {
		t.Fatal(err)
	}
	v = r.waitFor(t, v.ID, SignInWaiting)
	if v.Link != "https://claude.com/cai/oauth/authorize?code=true&client_id=c&state=s1" || !v.NeedsCode || v.DeviceCode != "" {
		t.Fatalf("waiting view = %+v", v)
	}
	noLeak(t, v)
	if _, err := r.m.Code(v.ID, "has space"); err == nil {
		t.Fatal("a code with a space was sent to the CLI")
	}
	if v, err = r.m.Code(v.ID, " good#code \n"); err != nil || v.State != SignInChecking {
		t.Fatalf("code: %+v %v", v, err)
	}
	v = r.waitFor(t, v.ID, SignInDone, SignInFailed)
	if v.State != SignInDone || v.Link != "" {
		t.Fatalf("after a good code: %+v", v)
	}
	noLeak(t, v)
	data, err := os.ReadFile(filepath.Join(r.credDir, "claude", ".credentials.json"))
	if err != nil || !strings.Contains(string(data), "REFRESH-MARKER") {
		t.Fatalf("login not installed: %v %s", err, data)
	}
	r.waitClean(t)
	if !slices.Equal(told, []string{"claude"}) {
		t.Fatalf("broker told of %v", told)
	}
	creds := NewCredentialStore(r.credDir, time.Minute)
	if got := creds.State("claude"); got != "ok" {
		t.Fatalf("claude state after sign-in = %q", got)
	}
}

func TestAWrongCodeKeepsTheOldLogin(t *testing.T) {
	r := newSignInRig(t, map[string]string{"claude": fakeClaude})
	old := filepath.Join(r.credDir, "claude", ".credentials.json")
	_ = os.MkdirAll(filepath.Dir(old), 0o700)
	_ = os.WriteFile(old, []byte(`{"claudeAiOauth":{"accessToken":"old","refreshToken":"old"}}`), 0o600)
	v, _ := r.m.Start("claude")
	v = r.waitFor(t, v.ID, SignInWaiting)
	if _, err := r.m.Code(v.ID, "bad#code"); err != nil {
		t.Fatal(err)
	}
	v = r.waitFor(t, v.ID, SignInDone, SignInFailed)
	if v.State != SignInFailed || v.Message != msgCodeRefused {
		t.Fatalf("after a wrong code: %+v", v)
	}
	noLeak(t, v)
	if data, _ := os.ReadFile(old); string(data) != `{"claudeAiOauth":{"accessToken":"old","refreshToken":"old"}}` {
		t.Fatalf("old login changed: %s", data)
	}
	if _, err := r.m.Code(v.ID, "good#code"); err == nil {
		t.Fatal("a finished sign-in took a code")
	}
	r.waitClean(t)
}

func TestCodexSignInShowsItsDeviceCode(t *testing.T) {
	r := newSignInRig(t, map[string]string{"codex": fakeCodex})
	v, _ := r.m.Start("codex")
	v = r.waitFor(t, v.ID, SignInWaiting, SignInDone)
	if v.State == SignInWaiting && (v.Link != "https://auth.openai.com/codex/device" || v.DeviceCode != "ABCD-12345" || v.NeedsCode) {
		t.Fatalf("waiting view = %+v", v)
	}
	if _, err := r.m.Code(v.ID, "ABCD-12345"); err == nil {
		t.Fatal("codex took a pasted code")
	}
	v = r.waitFor(t, v.ID, SignInDone, SignInFailed)
	if v.State != SignInDone {
		t.Fatalf("codex: %+v", v)
	}
	if _, err := os.Stat(filepath.Join(r.credDir, "codex", "auth.json")); err != nil {
		t.Fatal(err)
	}
	r.waitClean(t)
}

func TestAnUnfinishedSignInExpires(t *testing.T) {
	r := newSignInRig(t, map[string]string{"claude": fakeHang})
	r.m.TTL = 400 * time.Millisecond
	v, _ := r.m.Start("claude")
	r.waitFor(t, v.ID, SignInWaiting)
	v = r.waitFor(t, v.ID, SignInExpired)
	if v.Message != msgExpired || v.Link != "" {
		t.Fatalf("expired view = %+v", v)
	}
	r.waitClean(t)
	if _, err := os.Stat(filepath.Join(r.credDir, "claude")); !os.IsNotExist(err) {
		t.Fatalf("an expired sign-in wrote a login: %v", err)
	}
}

func TestCancelAndRestartEndTheOldAttempt(t *testing.T) {
	r := newSignInRig(t, map[string]string{"claude": fakeHang})
	first, _ := r.m.Start("claude")
	r.waitFor(t, first.ID, SignInWaiting)
	second, err := r.m.Start("claude")
	if err != nil {
		t.Fatal(err)
	}
	if v, _ := r.m.Status(first.ID); v.State != SignInCancelled {
		t.Fatalf("a new start left the old attempt %q", v.State)
	}
	r.waitFor(t, second.ID, SignInWaiting)
	if v, err := r.m.Cancel(second.ID); err != nil || v.State != SignInCancelled || v.Message != msgCancelled {
		t.Fatalf("cancel: %+v %v", v, err)
	}
	r.waitClean(t)
}

func TestASignInToolThatDiesSaysSoPlainly(t *testing.T) {
	r := newSignInRig(t, map[string]string{"claude": fakeCrash})
	v, _ := r.m.Start("claude")
	v = r.waitFor(t, v.ID, SignInFailed)
	if v.Message != msgNoStart {
		t.Fatalf("crash view = %+v", v)
	}
	noLeak(t, v)
	if _, err := r.m.Start("antigravity"); err == nil {
		t.Fatal("a provider with no driver started a sign-in")
	}
}

func TestTheAdminSocketRunsASignIn(t *testing.T) {
	r := newSignInRig(t, map[string]string{"claude": fakeClaude})
	ad := Admin{SignIns: r.m}
	reply := ad.HandleAdmin(context.Background(), AdminRequest{Op: "signin-start", Provider: "claude"})
	v, ok := reply["signin"].(SignInView)
	if !ok {
		t.Fatalf("start reply %v", reply)
	}
	r.waitFor(t, v.ID, SignInWaiting)
	reply = ad.HandleAdmin(context.Background(), AdminRequest{Op: "signin-code", ID: v.ID, Code: "good#code"})
	if reply["ok"] != true {
		t.Fatalf("code reply %v", reply)
	}
	r.waitFor(t, v.ID, SignInDone)
	reply = ad.HandleAdmin(context.Background(), AdminRequest{Op: "signin-status", ID: v.ID})
	noLeak(t, reply)
	if reply["signin"].(SignInView).State != SignInDone {
		t.Fatalf("status reply %v", reply)
	}
	reply = ad.HandleAdmin(context.Background(), AdminRequest{Op: "signin-providers"})
	if ps, _ := reply["providers"].([]string); !slices.Contains(ps, "claude") || !slices.Contains(ps, "codex") {
		t.Fatalf("providers reply %v", reply)
	}
	if reply := ad.HandleAdmin(context.Background(), AdminRequest{Op: "signin-status", ID: "nope"}); reply["ok"] != false {
		t.Fatalf("unknown id reply %v", reply)
	}
}

func TestSweepRemovesWhatARestartLeft(t *testing.T) {
	r := newSignInRig(t, nil)
	left := filepath.Join(r.m.Home, signInPrefix+"claude-123")
	keep := filepath.Join(r.m.Home, "login-claude-456") // `vapula-broker login`'s
	_ = os.MkdirAll(left, 0o700)
	_ = os.MkdirAll(keep, 0o700)
	r.m.Sweep([]string{signInPrefix + "claude-abc", "fleet-worker-1"})
	if _, err := os.Stat(left); !os.IsNotExist(err) {
		t.Fatal("sweep kept a sign-in scratch home")
	}
	if _, err := os.Stat(keep); err != nil {
		t.Fatal("sweep removed a terminal login's scratch home")
	}
	if got := r.removedNames(); !slices.Equal(got, []string{signInPrefix + "claude-abc"}) {
		t.Fatalf("removed %v", got)
	}
}

func TestDockerSignInCommandHasNoTerminalOrBrowser(t *testing.T) {
	argv := DockerSignInCommand("fleet-worker:test")(SignInDrivers["claude"], "/s", "vapula-signin-claude-x")
	joined := strings.Join(argv, " ")
	for _, want := range []string{"run -i --rm --name vapula-signin-claude-x", "src=/s,dst=/home/worker", "BROWSER=/bin/false",
		"CLAUDE_CONFIG_DIR=/home/worker/.claude", "--entrypoint npx fleet-worker:test -y " + ClaudeLoginCLI + " auth login --claudeai"} {
		if !strings.Contains(joined, want) {
			t.Fatalf("argv %q lacks %q", joined, want)
		}
	}
	if regexp.MustCompile(`(^| )-(it|t)( |$)`).MatchString(joined) {
		t.Fatalf("argv asks for a terminal: %q", joined)
	}
}
