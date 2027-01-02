package main

import (
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/scheduler"
	"vapula.dev/vapula/internal/server"
	"vapula.dev/vapula/internal/store"
)

// The usage guard as vapulad serves it: the server is built by newServer,
// as main builds it, and the fake reader is chosen in config.json alone.

const guardToken = "tok-starter"

// guardStates are the five states of the shared test: the percent of the week
// Claude, Codex and Gemini have used, and the age of the reading.
var guardStates = map[string]struct {
	claude, codex, gemini float64
	age                   time.Duration
}{
	"claude-50":     {50, 14, 30, 0},
	"claude-91":     {91, 14, 30, 0},
	"both-91":       {91, 91, 100, 0},
	"two-hours-old": {50, 14, 30, 2 * time.Hour},
	"none":          {},
}

type guardHost struct {
	t                       *testing.T
	home, stateDir, reading string
}

// newGuardHost makes an empty home with a test configuration; fake chooses
// the fake reader.
func newGuardHost(t *testing.T, fake bool) guardHost {
	t.Helper()
	home := t.TempDir()
	t.Setenv("HOME", home)
	h := guardHost{t: t, home: home, stateDir: filepath.Join(home, "state"), reading: filepath.Join(home, "readings.json")}
	// A password, as production has: without one every route is open.
	cfg := map[string]any{"password_scrypt": "set", "api_clients": []map[string]any{{
		"name": "starter", "token_sha256": fmt.Sprintf("%x", sha256.Sum256([]byte(guardToken))),
	}}}
	if fake {
		cfg["usage_guard"] = map[string]string{"readings_file": h.reading}
	}
	h.write(filepath.Join(home, ".config", "vapula", "config.json"), cfg)
	return h
}

func (h guardHost) write(path string, v any) {
	h.t.Helper()
	raw, err := json.Marshal(v)
	if err != nil {
		h.t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		h.t.Fatal(err)
	}
	if err := os.WriteFile(path, raw, 0o600); err != nil {
		h.t.Fatal(err)
	}
}

// report makes the fake reader report state.
func (h guardHost) report(state string) {
	h.t.Helper()
	s, ok := guardStates[state]
	if !ok {
		h.t.Fatalf("no state %q", state)
	}
	if state == "none" {
		_ = os.Remove(h.reading)
		return
	}
	readings := map[string]any{}
	for name, used := range map[string]float64{"claude": s.claude, "codex": s.codex, "antigravity": s.gemini} {
		readings[name] = map[string]any{"used_percent": used,
			"resets_at": time.Now().Add(72 * time.Hour).UTC(), "read_at": time.Now().Add(-s.age).UTC()}
	}
	h.write(h.reading, readings)
}

// start builds the server as main does and serves it.
func (h guardHost) start() (url string, write func() error) {
	h.t.Helper()
	srv, base := h.serve()
	return base + "/api/v1/usage-guard", srv.WriteUsageAnswer
}

// serve is start with the server itself and its base address.
func (h guardHost) serve() (*server.Server, string) {
	h.t.Helper()
	if err := os.MkdirAll(h.stateDir, 0o700); err != nil {
		h.t.Fatal(err)
	}
	db := filepath.Join(h.stateDir, "vapula.db")
	st, err := store.Open(db)
	if err != nil {
		h.t.Fatal(err)
	}
	h.t.Cleanup(func() { _ = st.Close() })
	srv := newServer(config.Config{StateDir: h.stateDir, DBPath: db, RequireAuth: true}, st, config.LoadedLimits{},
		harnesses.NewSessionRegistry(), scheduler.NewJobStops(), nil, "", "")
	ts := httptest.NewServer(srv.Handler())
	h.t.Cleanup(ts.Close)
	return srv, ts.URL
}

type guardReply struct {
	Version   int    `json:"version"`
	Allowed   bool   `json:"allowed"`
	Provider  string `json:"provider"`
	Reason    string `json:"reason"`
	Providers map[string]struct {
		Used    *float64 `json:"used_percent"`
		Resets  *string  `json:"resets_at"`
		Age     *int64   `json:"age_seconds"`
		HasRoom bool     `json:"has_room"`
		Reason  string   `json:"reason"`
	} `json:"providers"`
}

func askGuard(t *testing.T, url, token string) (int, guardReply, []byte) {
	t.Helper()
	req, err := http.NewRequest(http.MethodGet, url, nil)
	if err != nil {
		t.Fatal(err)
	}
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	res, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	raw, err := io.ReadAll(res.Body)
	if err != nil {
		t.Fatal(err)
	}
	var reply guardReply
	if err := json.Unmarshal(raw, &reply); err != nil {
		t.Fatalf("%s: %v", raw, err)
	}
	return res.StatusCode, reply, raw
}

func TestUsageGuardAnswersInTheFiveStates(t *testing.T) {
	for _, c := range []struct {
		state      string
		background bool // background work on Claude
		says       string
	}{
		{"claude-50", true, "Claude has room: 50 percent of its week used."},
		{"claude-91", false, "Codex can take it (14 percent of its week used)"},
		{"both-91", false, "Codex can take it (91 percent of its week used)"},
		{"two-hours-old", false, "120 minutes old. Codex can take it"},
		{"none", false, "There is no usage reading for Claude. Codex can take it"},
	} {
		t.Run(c.state, func(t *testing.T) {
			h := newGuardHost(t, true)
			h.report(c.state)
			url, _ := h.start()
			code, got, raw := askGuard(t, url+"?provider=claude", guardToken)
			if code != http.StatusOK || got.Version != 1 || got.Allowed != c.background || !strings.Contains(got.Reason, c.says) {
				t.Fatalf("background on claude = %d %s", code, raw)
			}
			for _, q := range []string{"?provider=codex", "?provider=claude&kind=basic",
				"?provider=claude&kind=owner-asked&reason=fix+the+login+page"} {
				if _, got, raw := askGuard(t, url+q, guardToken); !got.Allowed {
					t.Fatalf("%s = %s", q, raw)
				}
			}
			// With no provider named, background work is sent where there is room.
			want := "claude"
			if !c.background {
				want = "codex"
			}
			if _, got, raw := askGuard(t, url, guardToken); !got.Allowed || got.Provider != want {
				t.Fatalf("no provider named = %s; want %s", raw, want)
			}
		})
	}
}

func TestUsageGuardReportsEachProvider(t *testing.T) {
	h := newGuardHost(t, true)
	h.report("both-91")
	url, _ := h.start()
	_, got, raw := askGuard(t, url, guardToken)
	claude, gemini := got.Providers["claude"], got.Providers["gemini"]
	if claude.Used == nil || *claude.Used != 91 || claude.Resets == nil || claude.Age == nil || claude.HasRoom {
		t.Fatalf("claude = %s", raw)
	}
	// Without a limit a week at 100 percent has no room, so nobody is sent there.
	if gemini.HasRoom || gemini.Reason != "Gemini's week is used up" || !got.Providers["codex"].HasRoom {
		t.Fatalf("gemini = %s", raw)
	}
}

func TestUsageGuardKeepsTheLastReadingAcrossARestart(t *testing.T) {
	h := newGuardHost(t, true)
	h.report("claude-91")
	url, _ := h.start()
	askGuard(t, url, guardToken)
	h.report("none")
	url, _ = h.start()
	_, got, raw := askGuard(t, url+"?provider=claude", guardToken)
	if used := got.Providers["claude"].Used; got.Allowed || used == nil || *used != 91 {
		t.Fatalf("after the restart = %s", raw)
	}
}

func TestUsageGuardRefusesWhatItCannotAnswer(t *testing.T) {
	h := newGuardHost(t, true)
	url, _ := h.start()
	for q, want := range map[string]int{"?kind=urgent": 400, "?kind=owner-asked": 400, "?kind=owner-asked&reason=+": 400, "?provider=nobody": 400} {
		if code, _, raw := askGuard(t, url+q, guardToken); code != want {
			t.Errorf("%s = %d %s", q, code, raw)
		}
	}
	if code, _, raw := askGuard(t, url, ""); code != http.StatusUnauthorized {
		t.Errorf("no token = %d %s", code, raw)
	}
}

// The production source, with no broker to reach: no reading, and no crash.
func TestUsageGuardWithoutABroker(t *testing.T) {
	h := newGuardHost(t, false)
	url, write := h.start()
	code, got, raw := askGuard(t, url+"?provider=claude", guardToken)
	if code != http.StatusOK || got.Allowed || !strings.Contains(got.Reason, "credential broker cannot be read") {
		t.Fatalf("no broker = %d %s", code, raw)
	}
	if err := write(); err != nil {
		t.Fatal(err)
	}
	saved, err := os.ReadFile(filepath.Join(h.home, ".local", "state", "usage-guard", "answer.json"))
	if err != nil || strings.Contains(string(saved), "used_percent\":") {
		t.Fatalf("answer file = %s, %v", saved, err)
	}
}

// TestUsageAnswerWriter writes the hook's answer file in one state, for
// the usage hook's tests/usage_guard_together.py --writer
// (bin/tests/usage_guard_writer). USAGE_GUARD_VIA=address saves the reply of
// the address instead of the file vapulad writes.
func TestUsageAnswerWriter(t *testing.T) {
	state, file := os.Getenv("USAGE_GUARD_STATE"), os.Getenv("USAGE_GUARD_FILE")
	if state == "" || file == "" {
		t.Skip("run by bin/tests/usage_guard_writer")
	}
	h := newGuardHost(t, true)
	h.report(state)
	h.write(filepath.Join(h.stateDir, "settings.json"),
		map[string]any{"version": 1, "fleet": map[string]any{"usage_guard": map[string]any{"answer_file": file}}})
	url, write := h.start()
	if os.Getenv("USAGE_GUARD_VIA") != "address" {
		if err := write(); err != nil {
			t.Fatal(err)
		}
		return
	}
	_, _, raw := askGuard(t, url, guardToken)
	if err := os.WriteFile(file, raw, 0o600); err != nil {
		t.Fatal(err)
	}
}
