package server

import (
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"
)

// The credentials status names what is set and never a secret or its hash
// (vap-dqju.7).
func TestCredentialStatusNamesWhatIsSetAndNoSecrets(t *testing.T) {
	_, ts, _ := newTestServer(t, WithAPIClients(VapulaAPIClient{Name: "desk", TokenSHA256: "feedbeef00", Owner: true}))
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
		Password   bool     `json:"password"`
		APIClients []string `json:"api_clients"`
		Forge      struct {
			Configured bool `json:"configured"`
		} `json:"forge"`
	}
	if err := json.Unmarshal(raw, &got); err != nil {
		t.Fatal(err)
	}
	if got.Password || got.Forge.Configured || len(got.APIClients) != 1 || got.APIClients[0] != "desk" {
		t.Fatalf("got %+v", got)
	}
}
