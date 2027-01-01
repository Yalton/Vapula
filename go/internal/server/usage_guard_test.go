package server

import (
	"encoding/json"
	"net/http"
	"testing"

	"vapula.dev/vapula/internal/harnesses"
)

// A provider that cannot take work now is not offered, whatever its week says:
// Codex and Gemini have no limit, but signed out, refused or out of credits
// they are no place to send background work.
func TestAProviderThatCannotWorkHasNoRoom(t *testing.T) {
	week := map[string]any{"seven_day": 91.0}
	for _, state := range []string{signedOutState, refusedState, creditsState} {
		t.Run(state, func(t *testing.T) {
			srv, web, _ := newTestServer(t)
			withUsage(srv, map[string]harnesses.BrokerProviderStatus{
				"claude":      {State: "ok", Window: week},
				"codex":       {State: state},
				"antigravity": {State: state},
			}, nil)
			res, err := http.Get(web.URL + "/api/v1/usage-guard")
			if err != nil {
				t.Fatal(err)
			}
			defer res.Body.Close()
			var got usageAnswer
			if err := json.NewDecoder(res.Body).Decode(&got); err != nil {
				t.Fatal(err)
			}
			for _, name := range []string{"codex", "gemini"} {
				if p := got.Providers[name]; p.HasRoom || p.Reason == "" {
					t.Fatalf("%s = %+v; want no room and why", name, p)
				}
			}
			if got.Allowed {
				t.Fatalf("background work was sent to %q: %s", got.Provider, got.Reason)
			}
		})
	}
}
