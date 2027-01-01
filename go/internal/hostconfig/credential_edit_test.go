package hostconfig

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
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
