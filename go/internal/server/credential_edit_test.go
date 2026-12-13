package server

import (
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

// Narrowing an owner client with --repo takes its owner power away, and an
// owner client cannot also be given repositories.
func TestAnAPIClientNarrowedToARepoIsNoLongerTheOwner(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.json")
	if _, err := EditAPIClient(path, APIClientEdit{Name: "desk", Owner: true}); err != nil {
		t.Fatal(err)
	}
	if _, err := EditAPIClient(path, APIClientEdit{Name: "desk", Owner: true, Repos: []string{"a/b"}}); err == nil {
		t.Fatal("--owner with --repo must be refused")
	}
	if _, err := EditAPIClient(path, APIClientEdit{Name: "desk", Repos: []string{"a/b"}}); err != nil {
		t.Fatal(err)
	}
	cfg, ok := LoadVapulaConfig(path)
	if !ok {
		t.Fatal("config did not load")
	}
	if len(cfg.APIClients) != 1 || cfg.APIClients[0].Owner || cfg.APIClients[0].Repos[0] != "a/b" {
		t.Fatalf("got %+v", cfg.APIClients)
	}
}

// Edits at once all land; numbers stay as written; a symlinked config.json
// is edited through the link.
func TestConfigEditsAreLockedKeepNumbersAndFollowLinks(t *testing.T) {
	dir := t.TempDir()
	real := filepath.Join(dir, "real.json")
	if err := os.WriteFile(real, []byte(`{"big":9007199254740993}`), 0o600); err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(dir, "config.json")
	if err := os.Symlink(real, link); err != nil {
		t.Fatal(err)
	}
	var wg sync.WaitGroup
	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			if _, err := EditAPIClient(link, APIClientEdit{Name: "c" + string(rune('a'+i)), Repos: []string{"a/b"}}); err != nil {
				t.Error(err)
			}
		}(i)
	}
	wg.Wait()
	if fi, err := os.Lstat(link); err != nil || fi.Mode()&os.ModeSymlink == 0 {
		t.Fatal("the link was replaced by a file")
	}
	raw, _ := os.ReadFile(real)
	if !strings.Contains(string(raw), "9007199254740993") {
		t.Fatalf("a number changed: %s", raw)
	}
	var cfg VapulaConfig
	if err := json.Unmarshal(raw, &cfg); err != nil || len(cfg.APIClients) != 8 {
		t.Fatalf("want 8 clients, got %d (%v)", len(cfg.APIClients), err)
	}
}

// A login made before the password was last set is refused once vapulad
// restarts with the new config.
func TestALoginFromBeforeAPasswordChangeEnds(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	path := filepath.Join(home, ".config", "vapula", "config.json")
	if err := SetOwnerPassword(path, "first password"); err != nil {
		t.Fatal(err)
	}
	cfg, _ := LoadVapulaConfig(path)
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
