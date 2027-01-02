package server

import (
	"encoding/json"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/hostconfig"
)

// The credentials status names what is set and never a secret or its hash
// (vap-dqju.7).
func TestCredentialStatusNamesWhatIsSetAndNoSecrets(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	cfgPath := filepath.Join(home, ".config", "vapula", "config.json")
	if err := os.MkdirAll(filepath.Dir(cfgPath), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(cfgPath, []byte(`{"api_clients":[{"name":"desk","token_sha256":"feedbeef00","owner":true}]}`), 0o600); err != nil {
		t.Fatal(err)
	}
	_, ts, _ := newTestServer(t)
	// A client added after start shows, and says a restart is pending.
	if _, err := hostconfig.EditAPIClient(cfgPath, hostconfig.APIClientEdit{Name: "later", Repos: []string{"a/b"}}); err != nil {
		t.Fatal(err)
	}
	resp, err := http.Get(ts.URL + "/api/operator-credentials")
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(resp.Body)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status %d: %s", resp.StatusCode, raw)
	}
	if strings.Contains(string(raw), "feedbeef00") {
		t.Fatalf("a token hash leaked: %s", raw)
	}
	var got struct {
		Password       bool `json:"password"`
		PendingRestart bool `json:"pending_restart"`
		APIClients     []struct {
			Name  string `json:"name"`
			Owner bool   `json:"owner"`
		} `json:"api_clients"`
		Forge struct {
			Configured bool `json:"configured"`
		} `json:"forge"`
	}
	if err := json.Unmarshal(raw, &got); err != nil {
		t.Fatal(err)
	}
	if got.Password || got.Forge.Configured || !got.PendingRestart || len(got.APIClients) != 2 || got.APIClients[0].Name != "desk" || !got.APIClients[0].Owner || got.APIClients[1].Name != "later" {
		t.Fatalf("got %+v", got)
	}
}
