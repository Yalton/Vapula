package main

import (
	"bytes"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/server"
	"vapula.dev/vapula/internal/store"
)

// startVapulad starts a vapulad that requires a login, from the config.json
// in $HOME, as vapulad reads it at start.
func startVapulad(t *testing.T) *httptest.Server {
	t.Helper()
	tmp := t.TempDir()
	st, err := store.Open(filepath.Join(tmp, "v.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { st.Close() })
	cfg := config.Config{StateDir: tmp, DBPath: filepath.Join(tmp, "v.db"), UIDir: tmp, RequireAuth: true}
	ts := httptest.NewServer(server.New(cfg, st, server.WithScryptAuth()).Handler())
	t.Cleanup(ts.Close)
	return ts
}

func stdinWith(t *testing.T, text string) *os.File {
	t.Helper()
	p := filepath.Join(t.TempDir(), "stdin")
	if err := os.WriteFile(p, []byte(text), 0o600); err != nil {
		t.Fatal(err)
	}
	f, err := os.Open(p)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { f.Close() })
	return f
}

func status(t *testing.T, req *http.Request) int {
	t.Helper()
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	return resp.StatusCode
}

// The password, API client and forge token commands change secrets on the
// host, where vapulad picks them up at start, since the web UI never takes
// them (vap-dqju.7).
func TestCredentialCommandsSetSecretsVapuladAccepts(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	cfgPath := filepath.Join(home, ".config", "vapula", "config.json")
	if err := os.MkdirAll(filepath.Dir(cfgPath), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(cfgPath, []byte(`{"other":{"n":10},"api_clients":[{"name":"keep","token_sha256":"ab","max_open_jobs":3}]}`), 0o600); err != nil {
		t.Fatal(err)
	}
	var errb bytes.Buffer

	if code := passwordCommand(nil, stdinWith(t, "short\n"), &errb); code != 1 || !strings.Contains(errb.String(), "8 to 1024") {
		t.Fatalf("short password: code %d, %q", code, errb.String())
	}
	if code := passwordCommand(nil, stdinWith(t, "correct horse battery\n"), &errb); code != 0 {
		t.Fatalf("password: code %d, %s", code, errb.String())
	}

	var out bytes.Buffer
	if code := clientTokenCommand([]string{"desk", "--owner"}, &out, &errb); code != 0 {
		t.Fatalf("client-token: code %d, %s", code, errb.String())
	}
	token := strings.TrimSpace(out.String())
	if !strings.HasPrefix(token, "vap_") || strings.Contains(errb.String(), token) {
		t.Fatalf("token %q must be on stdout only", token)
	}
	if code := clientTokenCommand([]string{"nobody"}, &out, &errb); code != 1 {
		t.Fatalf("a new client with no scope must be refused, got %d", code)
	}

	raw, _ := os.ReadFile(cfgPath)
	for _, keep := range []string{`"n": 10`, `"max_open_jobs": 3`, `"password_scrypt"`} {
		if !strings.Contains(string(raw), keep) {
			t.Fatalf("config lost %s:\n%s", keep, raw)
		}
	}
	if strings.Contains(string(raw), token) || strings.Contains(string(raw), "correct horse") {
		t.Fatal("config.json must keep only hashes")
	}
	if fi, _ := os.Stat(cfgPath); fi.Mode().Perm() != 0o600 {
		t.Fatalf("config.json mode %v, want 0600", fi.Mode().Perm())
	}

	ts := startVapulad(t)
	login := func(pw string) int {
		req, _ := http.NewRequest(http.MethodPost, ts.URL+"/login", strings.NewReader(`{"password":"`+pw+`"}`))
		req.Header.Set("Content-Type", "application/json")
		return status(t, req)
	}
	if got := login("correct horse battery"); got != http.StatusOK {
		t.Fatalf("login with the new password: %d", got)
	}
	if got := login("wrong password"); got != http.StatusUnauthorized {
		t.Fatalf("login with a wrong password: %d", got)
	}
	threads := func(bearer string) int {
		req, _ := http.NewRequest(http.MethodGet, ts.URL+"/api/threads", nil)
		req.Header.Set("Authorization", "Bearer "+bearer)
		return status(t, req)
	}
	if got := threads(token); got != http.StatusOK {
		t.Fatalf("the new client token: %d", got)
	}
	if got := threads("vap_" + strings.Repeat("0", 64)); got != http.StatusUnauthorized {
		t.Fatalf("an unknown token: %d", got)
	}

	if code := clientTokenCommand([]string{"desk", "--revoke"}, &out, &errb); code != 0 {
		t.Fatalf("revoke: code %d, %s", code, errb.String())
	}
	ts = startVapulad(t)
	if got := threads(token); got != http.StatusUnauthorized {
		t.Fatalf("a revoked token after restart: %d", got)
	}

	tokenFile := filepath.Join(home, "forge-token")
	if code := forgeTokenCommand([]string{"--file", tokenFile, "--forge-url", ""}, stdinWith(t, "two words\n"), &errb); code != 1 {
		t.Fatalf("a token with a space must be refused, got %d", code)
	}
	if code := forgeTokenCommand([]string{"--file", tokenFile, "--forge-url", ""}, stdinWith(t, "abc123\n"), &errb); code != 0 {
		t.Fatalf("forge-token: code %d, %s", code, errb.String())
	}
	if b, _ := os.ReadFile(tokenFile); string(b) != "abc123\n" {
		t.Fatalf("token file %q", b)
	}
	forge := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "token good" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		_, _ = w.Write([]byte(`{"login":"vapula-bot"}`))
	}))
	defer forge.Close()
	if code := forgeTokenCommand([]string{"--file", tokenFile, "--forge-url", forge.URL}, stdinWith(t, "bad\n"), &errb); code != 1 {
		t.Fatalf("a token the forge refuses must not be stored, got %d", code)
	}
	if b, _ := os.ReadFile(tokenFile); string(b) != "abc123\n" {
		t.Fatalf("a refused token replaced the file: %q", b)
	}
	errb.Reset()
	if code := forgeTokenCommand([]string{"--file", tokenFile, "--forge-url", forge.URL}, stdinWith(t, "good\n"), &errb); code != 0 || !strings.Contains(errb.String(), "vapula-bot") {
		t.Fatalf("a good token: code %d, %s", code, errb.String())
	}
}
