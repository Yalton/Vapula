package server

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/broker"
	"vapula.dev/vapula/internal/harnesses"
)

// fakeClaudeSignIn prints what Claude Code's `auth login --claudeai` prints
// without a terminal, and writes a login for the code "good#code".
const fakeClaudeSignIn = `printf 'If the browser did not open, visit: https://claude.com/cai/oauth/authorize?code=true&state=s\n'
printf 'RAWOUTPUT-MARKER\nPaste code here if prompted > '
read code
[ "$code" = "good#code" ] || { echo "Login failed: 400"; exit 1; }
printf '{"claudeAiOauth":{"accessToken":"ACCESS-MARKER","refreshToken":"REFRESH-MARKER","expiresAt":4102444800000}}' > "$1/.claude/.credentials.json"`

// signInFixture is a vapulad wired to a real broker admin socket whose
// sign-ins run fakeClaudeSignIn, with Clio on Claude alone and Claude
// signed out.
func signInFixture(t *testing.T) (*Server, string) {
	t.Helper()
	srv, ts, _ := newTestServer(t)
	settings := `{"version":1,"agents":[{"id":"clio","name":"Clio","engine":{"runtime":"claude-code","provider":"claude","model":"opus"}},
		{"id":"nova","name":"Nova","engine":{"runtime":"auto","models":{"claude":"opus","codex":"gpt-6.3-astra"}}}]}`
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(settings), 0o600); err != nil {
		t.Fatal(err)
	}
	dir, err := os.MkdirTemp("", "si")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	credDir := filepath.Join(dir, "credentials")
	creds := broker.NewCredentialStore(credDir, time.Minute)
	// No vendor is called: every token or usage request gets a usage reply.
	creds.SetHTTP(func(method, url string, headers map[string]string, body []byte) (int, []byte, error) {
		return http.StatusOK, []byte(`{"five_hour":{"utilization":1},"seven_day":{"utilization":1}}`), nil
	})
	signIns := &broker.SignIns{Home: dir, CredentialsDir: credDir, TTL: 10 * time.Second,
		Drivers: map[string]broker.SignInDriver{"claude": broker.SignInDrivers["claude"]},
		Command: func(d broker.SignInDriver, scratch, name string) []string {
			return []string{"sh", "-c", fakeClaudeSignIn, "sh", scratch}
		},
		Remove: func(string) {}, Poll: 20 * time.Millisecond, Installed: creds.ForgetUsage}
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	sock := filepath.Join(dir, "admin.sock")
	if _, err := (broker.Admin{Creds: creds, SignIns: signIns}).ServeAdmin(ctx, sock); err != nil {
		t.Fatal(err)
	}
	srv.broker = harnesses.BrokerAdminClient{SocketPath: sock}
	// Claude's state is the real broker's; Codex is signed in.
	srv.usageStatus = func() (map[string]harnesses.BrokerProviderStatus, error) {
		st, err := srv.broker.Status()
		if st != nil {
			st["codex"] = harnesses.BrokerProviderStatus{State: "ok"}
		}
		return st, err
	}
	return srv, ts.URL
}

func signInCall(t *testing.T, method, url, body string, out any) int {
	t.Helper()
	req, _ := http.NewRequest(method, url, strings.NewReader(body))
	if method == http.MethodPost {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(resp.Body)
	for _, mark := range []string{"RAWOUTPUT-MARKER", "ACCESS-MARKER", "REFRESH-MARKER", "Login failed"} {
		if bytes.Contains(raw, []byte(mark)) {
			t.Fatalf("%s %s sent %q to the page: %s", method, url, mark, raw)
		}
	}
	if resp.Header.Get("Cache-Control") != "no-store" {
		t.Fatalf("%s %s is cacheable", method, url)
	}
	if out != nil {
		_ = json.Unmarshal(raw, out)
	}
	return resp.StatusCode
}

func waitSignIn(t *testing.T, url, id string, states ...string) harnesses.BrokerSignIn {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for {
		var v harnesses.BrokerSignIn
		if code := signInCall(t, "GET", url+"/api/sign-ins/"+id, "", &v); code != http.StatusOK {
			t.Fatalf("status = %d", code)
		}
		for _, s := range states {
			if v.State == s {
				return v
			}
		}
		if time.Now().After(deadline) {
			t.Fatalf("sign-in %q, want %v", v.State, states)
		}
		time.Sleep(20 * time.Millisecond)
	}
}

// The whole sign-in through vapulad and a real broker socket: Claude is
// signed out and Clio's jobs wait; after the sign-in they no longer do.
func TestSignInAgainFromThePageLetsWaitingJobsGo(t *testing.T) {
	srv, url := signInFixture(t)
	srv.ProviderSignedOut("claude")
	if !srv.WaitsForSignIn("clio") {
		t.Fatal("Clio does not wait with Claude signed out")
	}
	var list struct{ Providers []ProviderSignIn }
	signInCall(t, "GET", url+"/api/provider-sign-ins", "", &list)
	// Codex has a usable login here, so Nova switches; Clio has only Claude.
	claude := list.Providers[0]
	if claude.Provider != "claude" || !claude.SignedOut || !claude.CanSignIn ||
		strings.Join(claude.Waiting, ",") != "Clio" || strings.Join(claude.Switching, ",") != "Nova" {
		t.Fatalf("providers = %+v", list.Providers)
	}

	var v harnesses.BrokerSignIn
	if code := signInCall(t, "POST", url+"/api/provider-sign-ins/claude", "{}", &v); code != http.StatusOK {
		t.Fatalf("start = %d", code)
	}
	v = waitSignIn(t, url, v.ID, "waiting")
	if !strings.HasPrefix(v.Link, "https://claude.com/cai/oauth/authorize?") || !v.NeedsCode {
		t.Fatalf("waiting = %+v", v)
	}
	if code := signInCall(t, "POST", url+"/api/sign-ins/"+v.ID+"/code", `{"code":"good#code"}`, nil); code != http.StatusOK {
		t.Fatalf("code = %d", code)
	}
	if v = waitSignIn(t, url, v.ID, "done", "failed"); v.State != "done" {
		t.Fatalf("after the code: %+v", v)
	}
	if srv.WaitsForSignIn("clio") {
		t.Fatal("Clio still waits after Claude was signed in again")
	}
	signInCall(t, "GET", url+"/api/provider-sign-ins", "", &list)
	if list.Providers[0].SignedOut || list.Providers[0].State != "ok" {
		t.Fatalf("after the sign-in: %+v", list.Providers[0])
	}
}

func TestAWrongSignInCodeSaysSoAndKeepsJobsWaiting(t *testing.T) {
	srv, url := signInFixture(t)
	var v harnesses.BrokerSignIn
	signInCall(t, "POST", url+"/api/provider-sign-ins/claude", "{}", &v)
	v = waitSignIn(t, url, v.ID, "waiting")
	signInCall(t, "POST", url+"/api/sign-ins/"+v.ID+"/code", `{"code":"bad#code"}`, nil)
	if v = waitSignIn(t, url, v.ID, "done", "failed"); v.State != "failed" || !strings.Contains(v.Message, "old sign-in is unchanged") {
		t.Fatalf("after a wrong code: %+v", v)
	}
	if !srv.WaitsForSignIn("clio") {
		t.Fatal("a failed sign-in let Clio's jobs go")
	}
	if code := signInCall(t, "POST", url+"/api/provider-sign-ins/antigravity", "{}", nil); code != http.StatusConflict {
		t.Fatalf("a provider with no button = %d", code)
	}
	if code := signInCall(t, "POST", url+"/api/sign-ins/"+v.ID+"/code", `code=x`, nil); code != http.StatusBadRequest {
		t.Fatalf("a non-JSON code = %d", code)
	}
}
