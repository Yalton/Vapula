package main

import (
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/server"
)

// Vapula's own jobs against the usage lines (vap-3m4zc), on a server built as
// main builds it: jobs are queued through the API and each says through the
// API whether it waits. No scheduler runs, so no agent is started.

const linesSettings = `{"version":7,"agents":[
	{"id":"claude","engine":{"runtime":"claude-code","provider":"claude","model":"opus"}},
	{"id":"nova","name":"Nova","engine":{"runtime":"auto","provider":"frontier","models":{"claude":"opus","codex":"gpt-x"}}},
	{"id":"qwen","engine":{"runtime":"opencode","provider":"local","model":"deep"}}],
	"fleet":%s}`

// linesHost is a guard host with a token for a bot, one for the client the
// settings name as basic work, and one for the owner.
func linesHost(t *testing.T, fleet string) guardHost {
	t.Helper()
	h := newGuardHost(t, true)
	var clients []map[string]any
	for _, name := range []string{"bot", "backups", "owner"} {
		c := map[string]any{"name": name, "token_sha256": fmt.Sprintf("%x", sha256.Sum256([]byte("tok-"+name)))}
		if name == "owner" {
			c["owner"] = true
		} else {
			c["contacts"], c["repos"] = []string{"claude", "nova", "qwen"}, []string{"o/*"}
		}
		clients = append(clients, c)
	}
	h.write(filepath.Join(h.home, ".config", "vapula", "config.json"), map[string]any{
		"password_scrypt": "set", "api_clients": clients, "usage_guard": map[string]string{"readings_file": h.reading}})
	if err := os.MkdirAll(h.stateDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(h.stateDir, "settings.json"), []byte(fmt.Sprintf(linesSettings, fleet)), 0o600); err != nil {
		t.Fatal(err)
	}
	return h
}

func call(t *testing.T, method, url, client, body string, out any) {
	t.Helper()
	req, err := http.NewRequest(method, url, strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Authorization", "Bearer tok-"+client)
	res, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	raw, _ := io.ReadAll(res.Body)
	if res.StatusCode >= 300 {
		t.Fatalf("%s %s as %s = %d: %s", method, url, client, res.StatusCode, raw)
	}
	if err := json.Unmarshal(raw, out); err != nil {
		t.Fatalf("%s: %v: %s", url, err, raw)
	}
}

// queueFive queues the four jobs of the check and a marked one, and returns
// how to read why each waits ("" when it would start).
func queueFive(t *testing.T, base string) func() map[string]string {
	t.Helper()
	jobs := map[string]struct{ client, agent, extra string }{
		"pinned": {"bot", "claude", ""},
		"picks":  {"bot", "nova", ""},
		"local":  {"bot", "qwen", ""},
		"basic":  {"backups", "claude", ""},
		"marked": {"owner", "claude", `,"owner_asked":"the owner asked for this fix"`},
	}
	ids := map[string]string{}
	for name, j := range jobs {
		var th struct {
			ID string `json:"id"`
		}
		call(t, http.MethodPost, base+"/api/contacts/"+j.agent+"/threads", j.client,
			`{"repo":"o/r","instruction":"do `+name+`"`+j.extra+`}`, &th)
		ids[name] = th.ID
	}
	return func() map[string]string {
		t.Helper()
		out := map[string]string{}
		for name, id := range ids {
			var th struct {
				Queue struct {
					Blocker string `json:"blocker"`
					Reason  string `json:"reason"`
				} `json:"queue"`
			}
			call(t, http.MethodGet, base+"/api/threads/"+id, jobs[name].client, "", &th)
			out[name] = ""
			if th.Queue.Blocker == "usage" {
				out[name] = th.Queue.Reason
			}
		}
		return out
	}
}

func picked(srv *server.Server) string {
	_, provider, _ := harnesses.ResolveRuntime(srv.ResolveAgent("nova"), "deep", true)
	return provider
}

const linesFleet = `{"usage_threshold":70,"usage_guard":{"basic_clients":["backups"]}}`

func TestOwnJobsFollowTheFiveStates(t *testing.T) {
	for state, want := range map[string]struct{ pinned, picks string }{
		"claude-50":     {"", "claude"},
		"claude-91":     {"Claude has used 91 percent of its week", "codex"},
		"both-91":       {"Claude has used 91 percent of its week", "codex"},
		"two-hours-old": {"The last usage reading for Claude is 120 minutes old", "codex"},
		"none":          {"There is no usage reading for Claude", "codex"},
	} {
		t.Run(state, func(t *testing.T) {
			h := linesHost(t, linesFleet)
			h.report(state)
			srv, base := h.serve()
			waits := queueFive(t, base)()
			if got := waits["pinned"]; (want.pinned == "") != (got == "") || !strings.Contains(got, want.pinned) {
				t.Errorf("pinned Claude job: %q, want %q", got, want.pinned)
			}
			for _, name := range []string{"picks", "local", "basic", "marked"} {
				if waits[name] != "" {
					t.Errorf("%s job is held: %s", name, waits[name])
				}
			}
			if got := picked(srv); got != want.picks {
				t.Errorf("the picking job runs on %s, want %s", got, want.picks)
			}
			t.Logf("pinned: %q; picking job on %s; local, basic and marked start", waits["pinned"], picked(srv))
		})
	}
}

// The five-hour line holds a marked job and not a basic one.
func TestAMarkedJobPassesOnlyTheWeeklyLine(t *testing.T) {
	h := linesHost(t, linesFleet)
	h.write(h.reading, map[string]any{"claude": map[string]any{"used_percent": 95,
		"read_at": time.Now().UTC(), "five_hour_percent": 75, "five_hour_resets_at": time.Now().Add(time.Hour).UTC()}})
	srv, base := h.serve()
	waits := queueFive(t, base)()
	if got := waits["marked"]; !strings.Contains(got, "75% of its five-hour window (gate 70%)") ||
		!strings.Contains(got, "A job the owner asked for passes only the weekly line") {
		t.Errorf("marked job: %q", got)
	}
	if waits["basic"] != "" || waits["pinned"] == "" {
		t.Errorf("basic %q, pinned %q", waits["basic"], waits["pinned"])
	}
	if got := picked(srv); got != "codex" {
		t.Errorf("the picking job runs on %s", got)
	}
}

// The live settings hold one fleet.usage_threshold, alone or beside the guard
// settings an earlier release saved. Both load unchanged on disk.
func TestTheLiveSettingsGiveBothLines(t *testing.T) {
	for name, fleet := range map[string]string{
		"the threshold alone": `{"usage_threshold":70}`,
		"after a save of the guard": `{"usage_threshold":70,"usage_guard":{"max_age_minutes":30,"providers":[
			{"name":"claude","limit_percent":90},{"name":"codex"},{"name":"gemini","source":"antigravity"}]}}`,
	} {
		t.Run(name, func(t *testing.T) {
			h := linesHost(t, fleet)
			path := filepath.Join(h.stateDir, "settings.json")
			before, err := os.ReadFile(path)
			if err != nil {
				t.Fatal(err)
			}
			_, base := h.serve()
			var got struct {
				Settings server.FleetSettings `json:"settings"`
			}
			call(t, http.MethodGet, base+"/api/settings", "owner", "", &got)
			if got.Settings.Fleet.LegacyUsageThreshold != nil {
				t.Errorf("the old threshold is still served: %v", *got.Settings.Fleet.LegacyUsageThreshold)
			}
			lines := map[string]string{}
			for _, p := range got.Settings.Fleet.UsageGuard.Providers {
				week := "none"
				if p.LimitPercent != nil {
					week = fmt.Sprint(*p.LimitPercent)
				}
				lines[p.Name] = fmt.Sprintf("week %s, five hours %v", week, *p.FiveHourLimitPercent)
			}
			want := map[string]string{"claude": "week 90, five hours 70", "codex": "week none, five hours 70",
				"gemini": "week none, five hours 70"}
			if fmt.Sprint(lines) != fmt.Sprint(want) {
				t.Errorf("lines = %v, want %v", lines, want)
			}
			if after, err := os.ReadFile(path); err != nil || string(after) != string(before) {
				t.Errorf("the settings file was changed (%v)", err)
			}
		})
	}
}

// A usage gate switched off with threshold 0 stays off: only a used-up
// five-hour window holds.
func TestAThresholdOfZeroStaysOff(t *testing.T) {
	h := linesHost(t, `{"usage_threshold":0}`)
	_, base := h.serve()
	var got struct {
		Settings server.FleetSettings `json:"settings"`
	}
	call(t, http.MethodGet, base+"/api/settings", "owner", "", &got)
	for _, p := range got.Settings.Fleet.UsageGuard.Providers {
		if *p.FiveHourLimitPercent != 100 {
			t.Errorf("%s five-hour line = %v, want 100", p.Name, *p.FiveHourLimitPercent)
		}
	}
}

// A restart with an unreadable source keeps the last good reading, so nothing
// is held.
func TestARestartWithoutAReadingHoldsNothingAtFirst(t *testing.T) {
	h := linesHost(t, linesFleet)
	h.report("claude-50")
	srv, _ := h.serve()
	if holds := srv.UsageHolds(); len(holds) != 0 {
		t.Fatalf("holds = %+v", holds)
	}
	if err := os.WriteFile(h.reading, []byte("{broken"), 0o600); err != nil {
		t.Fatal(err)
	}
	again, base := h.serve()
	if waits := queueFive(t, base)(); waits["pinned"] != "" {
		t.Errorf("held after a restart: %s", waits["pinned"])
	}
	if got := picked(again); got != "claude" {
		t.Errorf("the picking job runs on %s after a restart", got)
	}
}
