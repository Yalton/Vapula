package server

import (
	"encoding/json"
	"net/http"
	"testing"

	"vapula.dev/vapula/internal/harnesses"
)

// Settings reads the named models Vapula does not use now and the
// medium-tier model it uses instead; the shipped tier table is loaded.
func TestSettingsListsTheModelSubstitutes(t *testing.T) {
	srv, ts, _ := newTestServer(t)
	if len(srv.Models().Tiers.Medium("codex")) == 0 {
		t.Fatal("the shipped tier table was not loaded")
	}
	srv.Models().Refused("codex", "gpt-5.6-terra", "model is not supported")
	resp, err := http.Get(ts.URL + "/api/model-substitutes")
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var body struct {
		Substitutes []harnesses.ModelSubstitute `json:"substitutes"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&body); err != nil {
		t.Fatal(err)
	}
	if len(body.Substitutes) != 1 || body.Substitutes[0].Named != "gpt-5.6-terra" || body.Substitutes[0].Use != srv.Models().Tiers.Medium("codex")[0] ||
		body.Substitutes[0].Reason != harnesses.ModelRefused {
		t.Fatalf("substitutes = %+v", body.Substitutes)
	}
}
