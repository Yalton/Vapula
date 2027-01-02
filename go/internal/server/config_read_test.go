package server

import (
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/store"
)

// The password of storedHash is "s3cret-pw"; the token of tokenHash is "tok".
func testConfig(t *testing.T, body string) string {
	t.Helper()
	hash, err := hostconfig.HashPassword("s3cret-pw")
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
