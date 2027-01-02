package server

import (
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/store"
)

// The password of storedHash is "s3cret-pw"; the token of tokenHash is "tok".
func testConfig(t *testing.T, body string) string {
	t.Helper()
	hash, err := HashPassword("s3cret-pw")
	if err != nil {
		t.Fatal(err)
	}
	return strings.NewReplacer("HASH", hash, "TOKSUM", tokenSHA256("tok")).Replace(body)
}

// serverWithConfig is a server as vapulad starts one with VAPULA_REQUIRE_AUTH
// and body as config.json ("" for no file).
func serverWithConfig(t *testing.T, body string) *Server {
	t.Helper()
	home := t.TempDir()
	t.Setenv("HOME", home)
	if body != "" {
		writeHomeConfig(t, home, testConfig(t, body))
	}
	st, err := store.Open(t.TempDir() + "/vapula.db")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { st.Close() })
	return New(config.Config{StateDir: t.TempDir()}, st, WithScryptAuth())
}

func writeHomeConfig(t *testing.T, home, body string) {
	t.Helper()
	dir := filepath.Join(home, ".config", "vapula")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "config.json"), []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
}

func statusOf(s *Server, method, path, token, body string) int {
	req := httptest.NewRequest(method, path, strings.NewReader(body))
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	w := httptest.NewRecorder()
	s.Handler().ServeHTTP(w, req)
	return w.Code
}

// No mistake in config.json opens the server (vap-b9dfp).
func TestAConfigMistakeNeverOpensTheServer(t *testing.T) {
	client := `"api_clients":[{"name":"a","token_sha256":"TOKSUM","owner":true}]`
	for name, c := range map[string]struct {
		body               string
		anonymous, byToken int
	}{
		"wrong type":              {`{"password_scrypt":"HASH","repos":"o/x",` + client + `}`, 503, 503},
		"misspelled client key":   {`{"password_scrypt":"HASH","api_clients":[{"name":"a","token_sha256":"TOKSUM","may_submit_job":false}]}`, 503, 503},
		"two clients of one name": {`{"password_scrypt":"HASH","api_clients":[{"name":"a","token_sha256":"TOKSUM"},{"name":"a","token_sha256":"x"}]}`, 503, 503},
		"misspelled password key": {`{"passwrd_scrypt":"HASH",` + client + `}`, 401, 200},
		"no file":                 {"", 401, 401},
		"no password":             {`{` + client + `}`, 401, 200},
	} {
		s := serverWithConfig(t, c.body)
		if got := statusOf(s, "GET", "/api/contacts", "", ""); got != c.anonymous {
			t.Errorf("%s: anonymous got %d, want %d", name, got, c.anonymous)
		}
		if got := statusOf(s, "GET", "/api/contacts", "tok", ""); got != c.byToken {
			t.Errorf("%s: token got %d, want %d", name, got, c.byToken)
		}
		if got := statusOf(s, "POST", "/login", "", `{"password":"anything"}`); got == http.StatusOK {
			t.Errorf("%s: a login with any password was accepted", name)
		}
	}
}

// What today's installs carry from the Python controller is no mistake.
func TestRetiredKeysAreNotMistakes(t *testing.T) {
	_, unknown, err := parseVapulaConfig([]byte(`{"password_scrypt":"a:b","contacts":[{"id":"x"}],
		"team":{"budget":1},"max_direct_workers":2,"limits":{"max_batch":1},
		"orchestrator":{"timezone":"UTC","daily_cap":3,"max_daily_weekly_pct":5,"digest_interval_seconds":60},
		"api_clients":[{"name":"a","token_sha256":"h","callback_secret":"s","may_merge_review":true,
			"may_report_outcomes":true,"max_compute_runs":2}],
		"coordination":{"enabled":true,"principals":[{"id":"p","token_sha256":"h","scopes":[],"repos":[]}]}}`))
	if err != nil || unknown != nil {
		t.Fatalf("err %v, unknown %v", err, unknown)
	}
}

func TestAMistakeIsNamedWithoutItsValue(t *testing.T) {
	_, _, err := parseVapulaConfig([]byte(`{"password_set_at":1234567.5}`))
	if err == nil || !strings.Contains(err.Error(), "password_set_at") || strings.Contains(err.Error(), "1234567") {
		t.Fatalf("got %v", err)
	}
	_, unknown, err := parseVapulaConfig([]byte(`{"passwrd_scrypt":"hunter2"}`))
	if err != nil || unknown == nil || !strings.Contains(unknown.Error(), "passwrd_scrypt") ||
		strings.Contains(unknown.Error(), "hunter2") {
		t.Fatalf("got %v / %v", err, unknown)
	}
}

// A file that goes wrong while vapulad runs changes nothing, and the mistake
// is filed once.
func TestALaterReadOfABrokenFileKeepsTheSettingsInUse(t *testing.T) {
	s := serverWithConfig(t, `{"password_scrypt":"HASH","api_clients":[{"name":"a","token_sha256":"TOKSUM","owner":true}],
		"canary":{"fault_database":"`+t.TempDir()+`"}}`)
	beads := &fakeFaultBeads{}
	s.faultBeads = beads
	home, _ := os.UserHomeDir()
	writeHomeConfig(t, home, `{"api_clients":"oops"}`)
	for range 2 {
		cfg := s.rereadConfig(t.Context())
		if cfg.PasswordScrypt == "" || len(cfg.APIClients) != 1 {
			t.Fatalf("the settings in use were dropped: %+v", cfg)
		}
	}
	if got := statusOf(s, "GET", "/api/contacts", "", ""); got != http.StatusUnauthorized {
		t.Fatalf("anonymous got %d", got)
	}
	if len(beads.created) != 1 || len(beads.notes) != 0 {
		t.Fatalf("filed %d, noted %d", len(beads.created), len(beads.notes))
	}
	if d := beads.created[0].Description; !strings.Contains(d, `"api_clients"`) {
		t.Fatalf("the bead does not name the key: %s", d)
	}
}

// A mistake already in the file must not keep a leaked token alive.
func TestARevokeWorksOnAFileWithAMistake(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.json")
	body := `{"api_clients": [{"name": "leaked", "token_sha256": "aa"}, {"name": "other", "token_sha256": "bb", "may_submit_job": true}]}`
	if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := EditAPIClient(path, APIClientEdit{Name: "leaked", Revoke: true}); err != nil {
		t.Fatal(err)
	}
	raw, err := os.ReadFile(path)
	if err != nil || strings.Contains(string(raw), "leaked") {
		t.Fatalf("not revoked (%v): %s", err, raw)
	}
}
