package server

import (
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/hostconfig"
)

// The owner config is served read-only, from what vapulad loaded, without
// token hashes or the password (vap-dqju.6).
func TestOperatorConfigShowsAccessWithoutSecrets(t *testing.T) {
	no := false
	_, ts, _ := newTestServer(t, WithAPIClients(
		hostconfig.VapulaAPIClient{Name: "paperclip", TokenSHA256: "aaaa1111secrethash", Contacts: []string{"local"},
			Repos: []string{"homelab/*"}, MaySubmitJobs: &no, MayWriteBeads: true},
	), func(s *Server) {
		s.vapulaCfg.Coordination = hostconfig.CoordPrincipalsCfg{Enabled: true, Principals: []hostconfig.CoordPrincipalSpec{
			{ID: "desk-1", TokenSHA256: "bbbb2222secrethash", Scopes: []string{"mail:send"}, BeadsActor: "desk"}}}
		s.vapulaCfg.PasswordScrypt = "salt:digest-secret"
	})
	resp, err := http.Get(ts.URL + "/api/operator-config")
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(resp.Body)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status %d: %s", resp.StatusCode, raw)
	}
	for _, secret := range []string{"secrethash", "token_sha256", "digest-secret", "password_scrypt"} {
		if strings.Contains(string(raw), secret) {
			t.Fatalf("reply contains %q: %s", secret, raw)
		}
	}
	var got struct {
		ReadOnly bool `json:"read_only"`
		Config   struct {
			APIClients   []map[string]any `json:"api_clients"`
			Coordination struct {
				Enabled    bool             `json:"enabled"`
				Principals []map[string]any `json:"principals"`
			} `json:"coordination"`
		} `json:"config"`
	}
	if err := json.Unmarshal(raw, &got); err != nil {
		t.Fatal(err)
	}
	if !got.ReadOnly || len(got.Config.APIClients) != 1 || !got.Config.Coordination.Enabled || len(got.Config.Coordination.Principals) != 1 {
		t.Fatalf("reply %s", raw)
	}
	c := got.Config.APIClients[0]
	if c["name"] != "paperclip" || c["may_submit_jobs"] != false || c["may_write_beads"] != true {
		t.Fatalf("client %v", c)
	}
	if got.Config.Coordination.Principals[0]["id"] != "desk-1" {
		t.Fatalf("principal %v", got.Config.Coordination.Principals[0])
	}
}

// Nothing saves the owner or host configuration from the web app.
func TestOperatorConfigCannotBeSaved(t *testing.T) {
	_, ts, _ := newTestServer(t)
	for _, path := range []string{"/api/operator-config", "/api/operator-install"} {
		req, _ := http.NewRequest(http.MethodPut, ts.URL+path, strings.NewReader(`{}`))
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		if resp.StatusCode < 400 {
			t.Fatalf("PUT %s: %d", path, resp.StatusCode)
		}
	}
}
