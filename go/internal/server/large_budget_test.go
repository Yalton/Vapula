package server

import (
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/hostconfig"
)

// largeFixture is the job API fixture with Nova (a frontier agent on claude
// and codex) and the providers' seven-day usage set to claude, codex.
func largeFixture(t *testing.T, claude, codex float64, cap int) (*Server, string) {
	t.Helper()
	srv, url, _ := jobAPIFixture(t)
	settings := `{"version":1,"agents":[
		{"id":"local","name":"Local","engine":{"runtime":"opencode","provider":"local","model":"m1"},"modes":["direct"]},
		{"id":"claude","name":"Claude","engine":{"runtime":"claude-code","provider":"claude"},"modes":["direct"]},
		{"id":"frontier","name":"Nova","handle":"nova","engine":{"runtime":"auto","provider":"frontier","models":{"claude":"opus","codex":"gpt-x"},"fallback_model":"deep"},"modes":["direct"]}],"fleet":{}}`
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(settings), 0o600); err != nil {
		t.Fatal(err)
	}
	srv.vapulaCfg.LargeJobs = hostconfig.LargeJobsBudgetCfg{DailyCap: &cap, Timezone: "America/Chicago"}
	srv.now = func() time.Time { return time.Date(2026, 12, 12, 20, 0, 0, 0, time.UTC) }
	srv.usageStatus = func() (map[string]harnesses.BrokerProviderStatus, error) {
		return map[string]harnesses.BrokerProviderStatus{
			"claude": {State: "ok", Window: map[string]any{"seven_day": claude}},
			"codex":  {State: "ok", Window: map[string]any{"seven_day": codex}},
		}, nil
	}
	return srv, url
}

func largeJob(ref, contact string) map[string]any {
	return map[string]any{"kind": "direct", "contact": contact, "repo": "ancilla/hermes-ancilla", "client_ref": ref,
		"instruction": "Do bead x-1", "base_branch": "main", "large": true}
}

// The budget is round(cap * (1 - mean usage)), and large jobs past it are
// refused with 429 until the next day.
func TestLargeJobsAreCappedByUsage(t *testing.T) {
	srv, url := largeFixture(t, 60, 20, 10) // mean 40% used: 6 a day
	code, b, _ := apiCall(t, "GET", url+"/api/v1/large-jobs/budget", "tok-owner", nil)
	if code != http.StatusOK || b["budget"] != 6.0 || b["remaining"] != 6.0 || b["used_pct"] != 40.0 || b["day"] != "2026-12-12" {
		t.Fatalf("budget = %d %v", code, b)
	}
	for i := 0; i < 6; i++ {
		code, job, _ := apiCall(t, "POST", url+"/api/v1/jobs", "tok-owner", largeJob("l-"+string(rune('a'+i)), "frontier"))
		if code != http.StatusCreated {
			t.Fatalf("large job %d = %d %v", i, code, job)
		}
		if lb, _ := job["large_budget"].(map[string]any); lb["remaining"] != float64(5-i) {
			t.Fatalf("large job %d budget = %v", i, job["large_budget"])
		}
	}
	code, refusal, _ := apiCall(t, "POST", url+"/api/v1/jobs", "tok-owner", largeJob("l-z", "frontier"))
	if code != http.StatusTooManyRequests || refusal["code"] != "large_budget_exhausted" || refusal["next_day_at"] != "2026-12-13T00:00:00-06:00" {
		t.Fatalf("over budget = %d %v", code, refusal)
	}
	// Resubmitting an accepted job is not counted again.
	if code, _, _ := apiCall(t, "POST", url+"/api/v1/jobs", "tok-owner", largeJob("l-a", "frontier")); code != http.StatusOK {
		t.Fatalf("resubmit = %d", code)
	}
	// Ordinary jobs are not limited by it.
	plain := largeJob("p-1", "frontier")
	delete(plain, "large")
	if code, job, _ := apiCall(t, "POST", url+"/api/v1/jobs", "tok-owner", plain); code != http.StatusCreated {
		t.Fatalf("plain job = %d %v", code, job)
	}
	// The next day the budget is fresh.
	srv.now = func() time.Time { return time.Date(2026, 12, 13, 7, 0, 0, 0, time.UTC) }
	if code, job, _ := apiCall(t, "POST", url+"/api/v1/jobs", "tok-owner", largeJob("l-next", "frontier")); code != http.StatusCreated {
		t.Fatalf("next day = %d %v", code, job)
	}
}

func TestLargeBudgetScaling(t *testing.T) {
	for _, tc := range []struct {
		claude, codex float64
		want          float64
	}{{0, 0, 10}, {20, 20, 8}, {40, 40, 6}, {56, 0, 7}, {100, 100, 0}} {
		_, url := largeFixture(t, tc.claude, tc.codex, 10)
		if _, b, _ := apiCall(t, "GET", url+"/api/v1/large-jobs/budget", "tok-owner", nil); b["budget"] != tc.want {
			t.Errorf("usage %v/%v: budget %v, want %v", tc.claude, tc.codex, b["budget"], tc.want)
		}
	}
}

// A provider that needs login counts as fully used; large jobs must name a
// frontier agent.
func TestLargeJobRefusals(t *testing.T) {
	srv, url := largeFixture(t, 0, 0, 10)
	srv.usageStatus = func() (map[string]harnesses.BrokerProviderStatus, error) {
		return map[string]harnesses.BrokerProviderStatus{"claude": {State: "needs-login"}, "codex": {State: "ok", Window: map[string]any{"seven_day": 0.0}}}, nil
	}
	if _, b, _ := apiCall(t, "GET", url+"/api/v1/large-jobs/budget", "tok-owner", nil); b["budget"] != 5.0 {
		t.Fatalf("budget with claude logged out = %v", b)
	}
	if code, out, _ := apiCall(t, "POST", url+"/api/v1/jobs", "tok-owner", largeJob("l-1", "claude")); code != http.StatusBadRequest || out["field"] != "large" {
		t.Fatalf("large on claude = %d %v", code, out)
	}
}

// The jobs MCP counts large jobs against the same budget as the REST API.
func TestLargeJobsOverMCP(t *testing.T) {
	_, url := largeFixture(t, 90, 90, 10) // 10% headroom: 1 a day
	c := &mcpClient{t: t, url: url + "/mcp", token: "tok-owner"}
	b, _, isErr := c.call("large_job_budget", map[string]any{})
	if isErr || b["budget"] != 1.0 || b["remaining"] != 1.0 {
		t.Fatalf("large_job_budget = %v %v", isErr, b)
	}
	job, text, isErr := c.call("submit_job", map[string]any{"repo": "ancilla/hermes-ancilla", "task": "Do bead x-1", "contact": "frontier", "large": true})
	if isErr {
		t.Fatalf("large submit refused: %s", text)
	}
	if lb, _ := job["large_budget"].(map[string]any); lb["remaining"] != 0.0 {
		t.Fatalf("large submit budget = %v", job)
	}
	_, text, isErr = c.call("submit_job", map[string]any{"repo": "ancilla/hermes-ancilla", "task": "Do bead x-2", "contact": "frontier", "large": true})
	if !isErr || !strings.Contains(text, "large_budget_exhausted") || !strings.Contains(text, "next_day_at 2026-12-13T00:00:00-06:00") {
		t.Fatalf("over budget = %v %s", isErr, text)
	}
	// REST sees the MCP submit.
	if code, refusal, _ := apiCall(t, "POST", url+"/api/v1/jobs", "tok-owner", largeJob("l-r", "frontier")); code != http.StatusTooManyRequests {
		t.Fatalf("REST after MCP = %d %v", code, refusal)
	}
}

// A scoped token that may not submit can still read the budget, so a
// dispatcher can ask before it sends.
func TestAScopedTokenReadsTheLargeBudget(t *testing.T) {
	_, url := largeFixture(t, 20, 20, 10)
	code, b, _ := apiCall(t, "GET", url+"/api/v1/large-jobs/budget", "tok-map", nil)
	if code != http.StatusOK || b["remaining"] != 8.0 {
		t.Fatalf("scoped budget = %d %v", code, b)
	}
}

// largeBeads enrolls ancilla/hermes-ancilla with a bd on PATH that shows
// x-1 as size:l and x-2 as an ordinary bead; any other bead is unknown.
func largeBeads(t *testing.T) {
	t.Helper()
	home := t.TempDir()
	t.Setenv("HOME", home)
	if err := os.MkdirAll(filepath.Join(home, "agent-fleet", "beads", "server-hermes-ancilla", ".beads"), 0o755); err != nil {
		t.Fatal(err)
	}
	bin := t.TempDir()
	script := `#!/bin/sh
case "$*" in
  "show x-1 --json") echo '[{"id":"x-1","title":"Big","status":"open","labels":["size:l","fleet"]}]' ;;
  "show x-2 --json") echo '[{"id":"x-2","title":"Small","status":"open","labels":["fleet"]}]' ;;
  *) echo "no such bead" >&2; exit 1 ;;
esac
`
	if err := os.WriteFile(filepath.Join(bin, "bd"), []byte(script), 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", bin+":"+os.Getenv("PATH"))
}

func beadJob(ref, contact, bead string) map[string]any {
	return map[string]any{"kind": "direct", "contact": contact, "repo": "ancilla/hermes-ancilla", "client_ref": ref,
		"instruction": "Do the work.\nbead: " + bead, "base_branch": "main"}
}

// A job that names a size:l bead for a frontier agent is a large job whether
// or not the client set large: true (vap-493h); Vapula reads the label.
func TestLargeBeadsCountWithoutTheFlag(t *testing.T) {
	largeBeads(t)
	_, url := largeFixture(t, 80, 80, 10) // 20% headroom: 2 a day
	budgetOf := func(job map[string]any) any {
		lb, _ := job["large_budget"].(map[string]any)
		return lb["remaining"]
	}
	code, job, _ := apiCall(t, "POST", url+"/api/v1/jobs", "tok-owner", beadJob("b-1", "frontier", "x-1"))
	if code != http.StatusCreated || budgetOf(job) != 1.0 {
		t.Fatalf("unflagged size:l = %d %v", code, job)
	}
	// Flag and label together count once.
	flagged := beadJob("b-2", "frontier", "x-1")
	flagged["large"] = true
	if code, job, _ = apiCall(t, "POST", url+"/api/v1/jobs", "tok-owner", flagged); code != http.StatusCreated || budgetOf(job) != 0.0 {
		t.Fatalf("flagged size:l = %d %v", code, job)
	}
	code, refusal, _ := apiCall(t, "POST", url+"/api/v1/jobs", "tok-owner", beadJob("b-3", "frontier", "x-1"))
	if code != http.StatusTooManyRequests || refusal["code"] != "large_budget_exhausted" {
		t.Fatalf("unflagged size:l over budget = %d %v", code, refusal)
	}
	// Not counted: an ordinary bead, an unknown bead, and a size:l bead sent
	// to an agent that is not frontier.
	for _, c := range []map[string]any{beadJob("b-4", "frontier", "x-2"), beadJob("b-5", "frontier", "x-9"), beadJob("b-6", "local", "x-1")} {
		if code, job, _ := apiCall(t, "POST", url+"/api/v1/jobs", "tok-owner", c); code != http.StatusCreated || job["large_budget"] != nil {
			t.Fatalf("%v = %d %v", c["client_ref"], code, job)
		}
	}
}

// The jobs MCP and the web app's submit route read the label too, so no way
// in skips the budget.
func TestLargeBeadsCountOverMCPAndTheWebRoute(t *testing.T) {
	largeBeads(t)
	_, url := largeFixture(t, 80, 80, 10) // 2 a day
	c := &mcpClient{t: t, url: url + "/mcp", token: "tok-owner"}
	job, text, isErr := c.call("submit_job", map[string]any{"repo": "ancilla/hermes-ancilla", "task": "Go.\nbead: x-1", "contact": "frontier"})
	if lb, _ := job["large_budget"].(map[string]any); isErr || lb["remaining"] != 1.0 {
		t.Fatalf("MCP unflagged size:l = %v %s %v", isErr, text, job)
	}
	code, view, _ := apiCall(t, "POST", url+"/api/contacts/frontier/threads", "tok-owner",
		map[string]any{"repo": "ancilla/hermes-ancilla", "instruction": "Go.\nbead: x-1"})
	if lb, _ := view["large_budget"].(map[string]any); code != http.StatusOK || lb["remaining"] != 0.0 {
		t.Fatalf("web route unflagged size:l = %d %v", code, view)
	}
	_, text, isErr = c.call("submit_job", map[string]any{"repo": "ancilla/hermes-ancilla", "task": "Go.\nbead: x-1", "contact": "frontier"})
	if !isErr || !strings.Contains(text, "large_budget_exhausted") || !strings.Contains(text, "next_day_at 2026-12-13T00:00:00-06:00") {
		t.Fatalf("MCP over budget = %v %s", isErr, text)
	}
	// An ordinary job still goes through.
	if _, text, isErr = c.call("submit_job", map[string]any{"repo": "ancilla/hermes-ancilla", "task": "Go.\nbead: x-2", "contact": "frontier"}); isErr {
		t.Fatalf("ordinary bead refused: %s", text)
	}
}
