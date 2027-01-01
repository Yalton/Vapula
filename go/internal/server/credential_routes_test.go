package server

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/cookiejar"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/store"
)

// credServer starts a vapulad from the config.json in a fresh $HOME with the
// owner password "owner password", signed in, and returns its URL and client.
func credServer(t *testing.T, forgeURL, tokenFile string) (string, *http.Client) {
	t.Helper()
	home := t.TempDir()
	t.Setenv("HOME", home)
	path := filepath.Join(home, ".config", "vapula", "config.json")
	if err := hostconfig.SetOwnerPassword(path, "owner password"); err != nil {
		t.Fatal(err)
	}
	if _, err := hostconfig.EditAPIClient(path, hostconfig.APIClientEdit{Name: "scoped", Repos: []string{"a/b"}}); err != nil {
		t.Fatal(err)
	}
	st, err := store.Open(filepath.Join(home, "v.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { st.Close() })
	cfg := config.Config{StateDir: home, DBPath: filepath.Join(home, "v.db"), UIDir: home, RequireAuth: true,
		ForgeURL: forgeURL, ForgeTokenFile: tokenFile}
	ts := httptest.NewServer(New(cfg, st, WithScryptAuth()).Handler())
	t.Cleanup(ts.Close)
	jar, _ := cookiejar.New(nil)
	c := &http.Client{Jar: jar}
	resp, err := c.Post(ts.URL+"/login", "application/json", strings.NewReader(`{"password":"owner password"}`))
	if err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("login: %v %v", err, resp)
	}
	resp.Body.Close()
	return ts.URL, c
}

func postCred(t *testing.T, c *http.Client, url string, body map[string]any, bearer string) (int, map[string]any, http.Header) {
	t.Helper()
	b, _ := json.Marshal(body)
	req, _ := http.NewRequest(http.MethodPost, url+"/api/operator-credentials", bytes.NewReader(b))
	req.Header.Set("Content-Type", "application/json")
	if bearer != "" {
		req.Header.Set("Authorization", "Bearer "+bearer)
	}
	resp, err := c.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(resp.Body)
	out := map[string]any{}
	_ = json.Unmarshal(raw, &out)
	return resp.StatusCode, out, resp.Header
}

// The owner changes the password, a client token and a forge token from
// Settings; each needs the current password, a token is in the reply once
// and uncached, and API tokens cannot change secrets (vap-dqju.7).
func TestTheOwnerChangesSecretsFromSettings(t *testing.T) {
	forge := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "token good-token" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		_, _ = w.Write([]byte(`{"login":"vapula-bot"}`))
	}))
	defer forge.Close()
	tokenFile := filepath.Join(t.TempDir(), "forge-token")
	url, c := credServer(t, forge.URL, tokenFile)

	req, _ := http.NewRequest(http.MethodPost, url+"/api/operator-credentials", strings.NewReader(`{"kind":"api-client","current_password":"owner password","name":"x","owner":true}`))
	req.Header.Set("Content-Type", "text/plain")
	if resp, err := c.Do(req); err != nil || resp.StatusCode != http.StatusUnsupportedMediaType {
		t.Fatalf("a text/plain body (a cross-site form) must be refused: %v %v", err, resp)
	}
	if code, out, _ := postCred(t, c, url, map[string]any{"kind": "password", "current_password": "wrong", "new_password": "a new password"}, ""); code != http.StatusForbidden {
		t.Fatalf("a wrong current password: %d %v", code, out)
	}
	code, out, hdr := postCred(t, c, url, map[string]any{"kind": "api-client", "current_password": "owner password", "name": "desk", "owner": true}, "")
	token, _ := out["token"].(string)
	if code != http.StatusOK || !strings.HasPrefix(token, "vap_") || hdr.Get("Cache-Control") != "no-store" {
		t.Fatalf("api-client: %d %v %q", code, out, hdr.Get("Cache-Control"))
	}
	// The owner token it made still cannot change secrets.
	if code, _, _ := postCred(t, http.DefaultClient, url, map[string]any{"kind": "password", "current_password": "owner password", "new_password": "a new password"}, token); code != http.StatusUnauthorized && code != http.StatusForbidden {
		t.Fatalf("a bearer token changed a secret: %d", code)
	}
	if code, out, _ := postCred(t, c, url, map[string]any{"kind": "forge", "current_password": "owner password", "token": "bad-token"}, ""); code != http.StatusBadRequest {
		t.Fatalf("a refused forge token: %d %v", code, out)
	}
	if _, err := os.Stat(tokenFile); err == nil {
		t.Fatal("a refused forge token was stored")
	}
	if code, out, _ := postCred(t, c, url, map[string]any{"kind": "forge", "current_password": "owner password", "token": "good-token"}, ""); code != http.StatusOK || out["login"] != "vapula-bot" {
		t.Fatalf("a good forge token: %d %v", code, out)
	}
	if b, _ := os.ReadFile(tokenFile); string(b) != "good-token\n" {
		t.Fatalf("token file %q", b)
	}
	if code, out, _ := postCred(t, c, url, map[string]any{"kind": "password", "current_password": "owner password", "new_password": "a new password"}, ""); code != http.StatusOK {
		t.Fatalf("password: %d %v", code, out)
	}
	cfg, _ := hostconfig.LoadVapulaConfig("")
	if !CheckScryptPassword(cfg.PasswordScrypt, "a new password") || len(cfg.APIClients) != 2 {
		t.Fatalf("config after the changes: %d clients", len(cfg.APIClients))
	}
	raw, _ := os.ReadFile(filepath.Join(os.Getenv("HOME"), ".config", "vapula", "config.json"))
	if strings.Contains(string(raw), token) || strings.Contains(string(raw), "a new password") {
		t.Fatal("config.json must keep only hashes")
	}
}

// A client the deployed api-clients.json sets keeps its scopes: Settings may
// only rotate or revoke its token.
func TestSettingsLeavesAPolicyFileClientsScopes(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	dir := filepath.Join(home, ".config", "vapula")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := hostconfig.SetOwnerPassword(filepath.Join(dir, "config.json"), "owner password"); err != nil {
		t.Fatal(err)
	}
	if _, err := hostconfig.EditAPIClient(filepath.Join(dir, "config.json"), hostconfig.APIClientEdit{Name: "ci", Repos: []string{"a/b"}}); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "api-clients.json"), []byte(`{"clients":[{"name":"ci","repos":["a/b"]}]}`), 0o600); err != nil {
		t.Fatal(err)
	}
	if cfg, _ := hostconfig.LoadVapulaConfig(""); len(cfg.APIClients) != 1 || !cfg.APIClients[0].FromPolicyFile {
		t.Fatal("api-clients.json did not mark the client")
	}
	st, err := store.Open(filepath.Join(home, "v.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	ts := httptest.NewServer(New(config.Config{StateDir: home, DBPath: filepath.Join(home, "v.db"), UIDir: home, RequireAuth: true}, st, WithScryptAuth()).Handler())
	defer ts.Close()
	jar, _ := cookiejar.New(nil)
	c := &http.Client{Jar: jar}
	resp, _ := c.Post(ts.URL+"/login", "application/json", strings.NewReader(`{"password":"owner password"}`))
	resp.Body.Close()
	if code, _, _ := postCred(t, c, ts.URL, map[string]any{"kind": "api-client", "current_password": "owner password", "name": "ci", "repos": []string{"x/y"}}, ""); code != http.StatusConflict {
		t.Fatalf("changing a policy-file client's scopes: %d", code)
	}
	if code, out, _ := postCred(t, c, ts.URL, map[string]any{"kind": "api-client", "current_password": "owner password", "name": "ci"}, ""); code != http.StatusOK || out["token"] == nil {
		t.Fatalf("rotating its token: %d %v", code, out)
	}
}

// What a Settings change takes away works at once, without a restart: a
// changed password ends other logins and the old password, a replaced or
// revoked token stops working, and guessing the current password is limited
// (vap-dqju.7 security review).
func TestSettingsChangesThatEndAccessApplyAtOnce(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	path := filepath.Join(home, ".config", "vapula", "config.json")
	if err := hostconfig.SetOwnerPassword(path, "owner password"); err != nil {
		t.Fatal(err)
	}
	clientToken, err := hostconfig.EditAPIClient(path, hostconfig.APIClientEdit{Name: "pre", Owner: true})
	if err != nil {
		t.Fatal(err)
	}
	principalToken, err := hostconfig.EditCoordPrincipal(path, hostconfig.CoordPrincipalEdit{ID: "desk", Repos: []string{"a/b"}, Enable: true})
	if err != nil {
		t.Fatal(err)
	}
	st, err := store.Open(filepath.Join(home, "v.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	ts := httptest.NewServer(New(config.Config{StateDir: home, DBPath: filepath.Join(home, "v.db"), UIDir: home, RequireAuth: true}, st, WithScryptAuth()).Handler())
	defer ts.Close()
	login := func(pw string) (*http.Client, int) {
		jar, _ := cookiejar.New(nil)
		c := &http.Client{Jar: jar}
		resp, err := c.Post(ts.URL+"/login", "application/json", strings.NewReader(`{"password":"`+pw+`"}`))
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		return c, resp.StatusCode
	}
	get := func(c *http.Client, bearer string) int {
		req, _ := http.NewRequest(http.MethodGet, ts.URL+"/api/contacts", nil)
		if bearer != "" {
			req.Header.Set("Authorization", "Bearer "+bearer)
		}
		resp, err := c.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		return resp.StatusCode
	}
	register := func() int {
		req, _ := http.NewRequest(http.MethodPost, ts.URL+"/api/v1/coordination/sessions", strings.NewReader(`{"agentId":"a1","runtime":"claude","repository":"a/b","instanceId":"i1"}`))
		req.Header.Set("Authorization", "Bearer "+principalToken)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		return resp.StatusCode
	}
	owner, _ := login("owner password")
	other, _ := login("owner password")

	if code := get(http.DefaultClient, clientToken); code != http.StatusOK {
		t.Fatalf("the client token before: %d", code)
	}
	if code, out, _ := postCred(t, owner, ts.URL, map[string]any{"kind": "api-client", "current_password": "owner password", "name": "pre", "revoke": true}, ""); code != http.StatusOK || out["old_token_ended"] != true {
		t.Fatalf("revoke: %d %v", code, out)
	}
	if code := get(http.DefaultClient, clientToken); code != http.StatusUnauthorized {
		t.Fatalf("a revoked token still works: %d", code)
	}

	if code := register(); code >= 300 {
		t.Fatalf("the principal before: %d", code)
	}
	if code, out, _ := postCred(t, owner, ts.URL, map[string]any{"kind": "coordination", "current_password": "owner password", "name": "desk"}, ""); code != http.StatusOK || out["token"] == nil {
		t.Fatalf("replace the principal's token: %d %v", code, out)
	}
	if code := register(); code != http.StatusUnauthorized {
		t.Fatalf("a replaced principal token still works: %d", code)
	}

	if code, out, _ := postCred(t, owner, ts.URL, map[string]any{"kind": "password", "current_password": "owner password", "new_password": "a new password"}, ""); code != http.StatusOK || out["pending_restart"] != false {
		t.Fatalf("password: %d %v", code, out)
	}
	if code := get(other, ""); code != http.StatusUnauthorized {
		t.Fatalf("another login survived the password change: %d", code)
	}
	if code := get(owner, ""); code != http.StatusOK {
		t.Fatalf("the login that changed it was ended: %d", code)
	}
	if _, code := login("owner password"); code == http.StatusOK {
		t.Fatal("the old password still logs in")
	}
	if _, code := login("a new password"); code != http.StatusOK {
		t.Fatalf("the new password before a restart: %d", code)
	}

	// Guesses sent all at once still stop at the limit.
	codes := make(chan int, 2*credentialGuessLimit)
	var wg sync.WaitGroup
	for i := 0; i < 2*credentialGuessLimit; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			code, _, _ := postCred(t, owner, ts.URL, map[string]any{"kind": "password", "current_password": "guess", "new_password": "x23456789"}, "")
			codes <- code
		}()
	}
	wg.Wait()
	close(codes)
	checked := 0
	for code := range codes {
		if code == http.StatusForbidden {
			checked++
		}
	}
	if checked != credentialGuessLimit {
		t.Fatalf("%d parallel guesses were checked, want %d", checked, credentialGuessLimit)
	}
	if code, _, _ := postCred(t, owner, ts.URL, map[string]any{"kind": "password", "current_password": "a new password", "new_password": "another password"}, ""); code != http.StatusTooManyRequests {
		t.Fatalf("after %d wrong guesses the right password must wait: %d", credentialGuessLimit, code)
	}
}

// A login made before the password was last set is refused once vapulad
// restarts with the new config.
func TestALoginFromBeforeAPasswordChangeEnds(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	path := filepath.Join(home, ".config", "vapula", "config.json")
	if err := hostconfig.SetOwnerPassword(path, "first password"); err != nil {
		t.Fatal(err)
	}
	cfg, _ := hostconfig.LoadVapulaConfig(path)
	if cfg.PasswordSetAt == 0 {
		t.Fatal("password_set_at not stored")
	}
	_, ts, st := newTestServer(t, WithScryptAuth())
	// A login saved a minute before the password was set.
	cookie := "old-session"
	old := time.Unix(cfg.PasswordSetAt, 0).Add(-time.Minute)
	if err := st.SaveWebSession(t.Context(), tokenSHA256(cookie), old, old.Add(24*time.Hour)); err != nil {
		t.Fatal(err)
	}
	req, _ := http.NewRequest(http.MethodGet, ts.URL+"/api/threads", nil)
	req.AddCookie(&http.Cookie{Name: sessionCookieName, Value: cookie})
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("an old login got %d", resp.StatusCode)
	}
	// A login made after it still works.
	cookie = "new-session"
	now := time.Now()
	if err := st.SaveWebSession(t.Context(), tokenSHA256(cookie), now, now.Add(time.Hour)); err != nil {
		t.Fatal(err)
	}
	req, _ = http.NewRequest(http.MethodGet, ts.URL+"/api/threads", nil)
	req.AddCookie(&http.Cookie{Name: sessionCookieName, Value: cookie})
	if resp, err = http.DefaultClient.Do(req); err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("a new login got %d", resp.StatusCode)
	}
}
