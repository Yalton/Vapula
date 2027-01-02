package server

import (
	"context"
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

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/scheduler"
	"vapula.dev/vapula/internal/store"
)

// jobAPIFixture: a server whose forge knows branch "main" of every
// repository and pull request 7 (merged) and 8 (open); an orchestrator
// client allowed local and claude in ancilla/*, at most 2 open jobs; and an
// owner token.
func jobAPIFixture(t *testing.T) (*Server, string, *store.Store) {
	t.Helper()
	forge := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case strings.HasSuffix(r.URL.Path, "/branches/main"):
			fmt.Fprint(w, `{"name":"main"}`)
		case strings.Contains(r.URL.Path, "/branches/"):
			http.Error(w, `{"message":"not found"}`, http.StatusNotFound)
		case strings.HasSuffix(r.URL.Path, "/pulls/7"):
			fmt.Fprint(w, `{"number":7,"state":"closed","merged":true}`)
		case strings.HasSuffix(r.URL.Path, "/pulls/8"):
			fmt.Fprint(w, `{"number":8,"state":"open","merged":false}`)
		default:
			http.Error(w, `{"message":"down"}`, http.StatusBadGateway)
		}
	}))
	t.Cleanup(forge.Close)
	yes, no := true, false
	srv, ts, st := newTestServer(t, WithPassword("s3cr3t"), WithForge(adapters.NewForgejoClient(forge.URL, "tok", 5*time.Second)),
		WithAPIClients(
			hostconfig.VapulaAPIClient{Name: "me", TokenSHA256: tokenHash("tok-owner"), Owner: true},
			hostconfig.VapulaAPIClient{Name: "orch", TokenSHA256: tokenHash("tok-orch"), Contacts: []string{"claude", "local"},
				Repos: []string{"ancilla/*"}, MaySubmitJobs: &yes, MaxOpenJobs: 2},
			hostconfig.VapulaAPIClient{Name: "map", TokenSHA256: tokenHash("tok-map"), Contacts: []string{"local"},
				Repos: []string{"yalt/map"}, MaySubmitJobs: &no},
		))
	settings := `{"version":1,"agents":[
		{"id":"local","name":"Local","handle":"local","engine":{"runtime":"opencode","provider":"local","model":"m1"},"modes":["direct"],"max_concurrent":1},
		{"id":"claude","name":"Claude","engine":{"runtime":"claude-code","provider":"claude"},"modes":["direct"],"max_concurrent":2},
		{"id":"old","name":"Old","engine":{"runtime":"opencode","provider":"local"},"modes":["direct"],"archived":true}],"fleet":{}}`
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(settings), 0o600); err != nil {
		t.Fatal(err)
	}
	return srv, ts.URL, st
}

func apiCall(t *testing.T, method, url, token string, body any) (int, map[string]any, http.Header) {
	t.Helper()
	var rd io.Reader
	if s, ok := body.(string); ok {
		rd = strings.NewReader(s)
	} else if body != nil {
		raw, _ := json.Marshal(body)
		rd = strings.NewReader(string(raw))
	}
	req, _ := http.NewRequest(method, url, rd)
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+token)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var out map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&out)
	return resp.StatusCode, out, resp.Header
}

// workOrder is the instruction Ancilla's format_work_order_instruction
// writes for a work order.
func workOrder(workID, approval string) string {
	order := map[string]any{
		"contract_version": "1.0", "work_id": workID, "approval_id": approval,
		"title": "Fix the flaky test", "description": "It fails one run in ten.",
		"repo": "ancilla/hermes-ancilla", "repos": []string{"ancilla/hermes-ancilla"}, "tracker_ref": nil,
		"done_when": map[string]any{"command": "pytest -q"}, "goals": []string{"Goal 1"},
		"budget_class": "frontier", "git_authority_source": ".fleet.json", "created_at": "2026-12-12T15:00:00+00:00",
	}
	raw, _ := json.MarshalIndent(order, "", "  ")
	return "Fix the flaky test\n\nIt fails one run in ten.\n\nVerification command: `pytest -q`\n\n```json opmodel-handoff\n" + string(raw) + "\n```"
}

// Ancilla's dispatch: a handoff job is created once per work_id, carries the
// chosen base branch into its work item, and a resend returns it.
func TestJobAPIHandoffSubmissionIsIdempotent(t *testing.T) {
	_, url, st := jobAPIFixture(t)
	payload := map[string]any{
		"kind": "direct", "contact": "claude", "repo": "ancilla/hermes-ancilla", "client_ref": "wo-1",
		"handoff": true, "instruction": workOrder("wo-1", "ap-1"), "base_branch": "main", "tier": "frontier",
	}
	code, job, _ := apiCall(t, "POST", url+"/api/v1/jobs", "tok-orch", payload)
	if code != http.StatusCreated || job["client_ref"] != "wo-1" || job["state"] != "queued" || job["done"] != false || job["base_branch"] != "main" {
		t.Fatalf("POST = %d %v", code, job)
	}
	id := job["id"].(string)
	it, ok, err := st.ClaimNextWorkItem(context.Background(), "w", map[string]int{"*": 4}, time.Minute, time.Now())
	if err != nil || !ok || it.ExternalID != id || it.AgentID != "claude" || !strings.Contains(it.PayloadJSON, `"base_branch":"main"`) {
		t.Fatalf("work item = %+v %v %v", it, ok, err)
	}
	code, again, _ := apiCall(t, "POST", url+"/api/v1/jobs", "tok-orch", payload)
	if code != http.StatusOK || again["id"] != id {
		t.Fatalf("resend = %d %v, want 200 with %s", code, again, id)
	}
	// Without client_ref the work_id is the ref.
	delete(payload, "client_ref")
	if code, again, _ = apiCall(t, "POST", url+"/api/v1/jobs", "tok-orch", payload); code != http.StatusOK || again["id"] != id {
		t.Fatalf("resend without client_ref = %d %v", code, again)
	}

	code, list, _ := apiCall(t, "GET", url+"/api/v1/jobs", "tok-orch", nil)
	jobs, _ := list["jobs"].([]any)
	if code != http.StatusOK || len(jobs) != 1 || jobs[0].(map[string]any)["client_ref"] != "wo-1" {
		t.Fatalf("GET jobs = %d %v", code, list)
	}

	// A stopped job re-issued under a new approval starts a new job that
	// takes the ref over; under the same approval it is the old job.
	if err := st.UpdateThreadResult(context.Background(), id, "stopped", "stopped by operator", 0, ""); err != nil {
		t.Fatal(err)
	}
	if code, again, _ = apiCall(t, "POST", url+"/api/v1/jobs", "tok-orch", payload); code != http.StatusOK || again["id"] != id {
		t.Fatalf("same approval after stop = %d %v", code, again)
	}
	payload["instruction"] = workOrder("wo-1", "ap-2")
	code, fresh, _ := apiCall(t, "POST", url+"/api/v1/jobs", "tok-orch", payload)
	if code != http.StatusCreated || fresh["id"] == id || fresh["client_ref"] != "wo-1" {
		t.Fatalf("re-issued = %d %v", code, fresh)
	}
}

func TestJobAPIRefusesBadSubmissions(t *testing.T) {
	_, url, _ := jobAPIFixture(t)
	good := func() map[string]any {
		return map[string]any{"contact": "local", "repo": "ancilla/x", "instruction": "do it"}
	}
	for _, tc := range []struct {
		name   string
		token  string
		edit   func(map[string]any)
		status int
		field  string
	}{
		{"handoff without order", "tok-orch", func(p map[string]any) { p["handoff"] = true }, 400, "handoff"},
		{"ref differs from work_id", "tok-orch", func(p map[string]any) {
			p["handoff"], p["client_ref"], p["instruction"] = true, "other", workOrder("wo-9", "a")
		}, 400, "client_ref"},
		{"bad order", "tok-orch", func(p map[string]any) {
			p["handoff"], p["instruction"] = true, strings.Replace(workOrder("wo-9", "a"), `"frontier"`, `"huge"`, 1)
		}, 400, "budget_class"},
		{"unknown base branch", "tok-orch", func(p map[string]any) { p["base_branch"] = "nope" }, 400, "base_branch"},
		{"bad base branch", "tok-orch", func(p map[string]any) { p["base_branch"] = "a..b" }, 400, "base_branch"},
		{"unsupported field", "tok-orch", func(p map[string]any) { p["callback_url"] = "http://x" }, 400, "callback_url"},
		{"team job", "tok-orch", func(p map[string]any) { p["kind"] = "team" }, 400, "kind"},
		{"archived agent", "tok-owner", func(p map[string]any) { p["contact"] = "old" }, 400, "contact"},
		{"agent outside contacts", "tok-map", func(p map[string]any) { p["contact"] = "claude" }, 403, ""},
		{"repo outside scope", "tok-orch", func(p map[string]any) { p["repo"] = "yalt/x" }, 403, ""},
		{"may not submit", "tok-map", func(p map[string]any) { p["repo"] = "yalt/map" }, 403, ""},
	} {
		p := good()
		tc.edit(p)
		code, out, _ := apiCall(t, "POST", url+"/api/v1/jobs", tc.token, p)
		if code != tc.status || (tc.field != "" && out["field"] != tc.field) {
			t.Errorf("%s: %d %v, want %d field %q", tc.name, code, out, tc.status, tc.field)
		}
	}
}

// max_open_jobs refuses a new job with 429 but never a resend.
func TestJobAPIOpenJobCap(t *testing.T) {
	_, url, _ := jobAPIFixture(t)
	for i := 0; i < 2; i++ {
		if code, out, _ := apiCall(t, "POST", url+"/api/v1/jobs", "tok-orch", map[string]any{
			"tier": "local", "repo": "ancilla/x", "instruction": "job", "client_ref": fmt.Sprintf("r%d", i)}); code != http.StatusCreated || out["contact"] != "local" {
			t.Fatalf("job %d = %d %v", i, code, out)
		}
	}
	code, _, hdr := apiCall(t, "POST", url+"/api/v1/jobs", "tok-orch", map[string]any{"contact": "local", "repo": "ancilla/x", "instruction": "job", "client_ref": "r2"})
	if code != http.StatusTooManyRequests || hdr.Get("Retry-After") == "" {
		t.Fatalf("third = %d", code)
	}
	if code, _, _ := apiCall(t, "POST", url+"/api/v1/jobs", "tok-orch", map[string]any{"contact": "local", "repo": "ancilla/x", "instruction": "job", "client_ref": "r0"}); code != http.StatusOK {
		t.Fatalf("resend at the cap = %d, want 200", code)
	}
}

// GET /api/v1/jobs: a client's own jobs only, in the states the operation
// map reads, with done and the pull request's state.
func TestJobAPIListsJobs(t *testing.T) {
	_, url, st := jobAPIFixture(t)
	ctx := context.Background()
	for _, th := range []store.Thread{
		{ID: "d-merged", Kind: "direct", Contact: "local", Repo: "ancilla/x", Client: "orch", ClientRef: "w-merged", State: "pr", PRNumber: 7, PRURL: "u7", CreatedAt: "2026-12-12T01:00:00Z"},
		{ID: "d-open", Kind: "direct", Contact: "local", Repo: "ancilla/x", Client: "orch", ClientRef: "w-open", State: "pr", PRNumber: 8, PRURL: "u8", CreatedAt: "2026-12-12T02:00:00Z"},
		{ID: "d-stuck", Kind: "direct", Contact: "local", Repo: "ancilla/x", Client: "orch", State: "needs_owner", CreatedAt: "2026-12-12T03:00:00Z"},
		{ID: "d-run", Kind: "direct", Contact: "local", Repo: "ancilla/x", Client: "orch", State: "running", CreatedAt: "2026-12-12T04:00:00Z"},
		{ID: "d-mine", Kind: "direct", Contact: "local", Repo: "yalt/map", Client: "map", CreatedAt: "2026-12-12T05:00:00Z"},
		{ID: "bead-1", Kind: "bead", Contact: "local", Repo: "ancilla/x", CreatedAt: "2026-12-12T06:00:00Z"},
	} {
		if err := st.CreateThread(ctx, th); err != nil {
			t.Fatal(err)
		}
	}
	// What was kept of a job's unpublished work is a field of its own.
	if _, err := st.StartAttempt(ctx, store.Attempt{ThreadID: "d-stuck", WorkItemID: "w-stuck"}, time.Now()); err != nil {
		t.Fatal(err)
	}
	if err := st.SetKept(ctx, "w-stuck", "kept in x.", time.Now()); err != nil {
		t.Fatal(err)
	}
	if _, err := st.StartAttempt(ctx, store.Attempt{ThreadID: "d-stuck", WorkItemID: "w-stuck"}, time.Now()); err != nil {
		t.Fatal(err)
	}
	code, out, _ := apiCall(t, "GET", url+"/api/v1/jobs", "tok-orch", nil)
	if code != http.StatusOK {
		t.Fatalf("GET = %d", code)
	}
	got := map[string]map[string]any{}
	var order []string
	for _, j := range out["jobs"].([]any) {
		m := j.(map[string]any)
		got[m["id"].(string)] = m
		order = append(order, m["id"].(string))
	}
	if strings.Join(order, ",") != "d-run,d-stuck,d-open,d-merged" {
		t.Fatalf("jobs = %v", order)
	}
	for id, want := range map[string][2]any{
		"d-merged": {"merged", true}, "d-open": {"pr-open", true}, "d-stuck": {"needs-you", true}, "d-run": {"running", false},
	} {
		if got[id]["state"] != want[0] || got[id]["done"] != want[1] {
			t.Errorf("%s = %v, want state %v done %v", id, got[id], want[0], want[1])
		}
	}
	if got["d-stuck"]["kept"] != "kept in x." || got["d-stuck"]["reason"] != "" || got["d-run"]["kept"] != "" {
		t.Errorf("kept: %v / %v", got["d-stuck"], got["d-run"])
	}
	if got["d-merged"]["pr_state"] != "merged" || got["d-open"]["pr_state"] != "open" || got["d-merged"]["client_ref"] != "w-merged" {
		t.Errorf("pr fields: %v / %v", got["d-merged"], got["d-open"])
	}
	if _, out, _ = apiCall(t, "GET", url+"/api/v1/jobs?done=false", "tok-orch", nil); len(out["jobs"].([]any)) != 1 {
		t.Errorf("done=false = %v", out)
	}
	// A client that may not submit still reads its own jobs.
	if code, out, _ = apiCall(t, "GET", url+"/api/v1/jobs", "tok-map", nil); code != http.StatusOK || len(out["jobs"].([]any)) != 1 {
		t.Errorf("map GET = %d %v", code, out)
	}
	if code, out, _ = apiCall(t, "GET", url+"/api/v1/jobs?limit=100", "tok-owner", nil); code != http.StatusOK || len(out["jobs"].([]any)) != 5 {
		t.Errorf("owner GET = %d %v", code, out)
	}
	if code, _, _ = apiCall(t, "GET", url+"/api/v1/jobs?limit=0", "tok-owner", nil); code != http.StatusBadRequest {
		t.Errorf("limit=0 = %d", code)
	}
}

// GET /api/v1/agents: the client's agents in its contacts order, with
// tier, running, available and waiting, as Ancilla's local idle check and
// bin/vapula agents read them.
func TestJobAPIListsAgents(t *testing.T) {
	_, url, st := jobAPIFixture(t)
	ctx := context.Background()
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "direct:d-1", SourceKind: "direct", Repo: "ancilla/x", ExternalID: "d-1", AgentID: "local", Priority: 1, PayloadJSON: "{}"}, time.Now()); err != nil {
		t.Fatal(err)
	}
	if _, _, err := st.ClaimNextWorkItem(ctx, "w", map[string]int{"local": 1}, time.Minute, time.Now()); err != nil {
		t.Fatal(err)
	}
	code, out, _ := apiCall(t, "GET", url+"/api/v1/agents", "tok-orch", nil)
	if code != http.StatusOK {
		t.Fatalf("GET = %d", code)
	}
	agents := out["agents"].([]any)
	if len(agents) != 2 {
		t.Fatalf("agents = %v", agents)
	}
	claude, local := agents[0].(map[string]any), agents[1].(map[string]any)
	if claude["id"] != "claude" || claude["tier"] != "frontier" || claude["provider"] != "claude" || claude["available"] != true || claude["running"] != float64(0) {
		t.Errorf("claude = %v", claude)
	}
	if local["tier"] != "local" || local["available"] != false || local["running"] != float64(1) || !strings.Contains(local["waiting"].(string), "slots") {
		t.Errorf("local = %v", local)
	}
	if out["free_workers"] != float64(2) {
		t.Errorf("free_workers = %v", out["free_workers"])
	}
	_, out, _ = apiCall(t, "GET", url+"/api/v1/agents?archived=true", "tok-owner", nil)
	if n := len(out["agents"].([]any)); n != 3 {
		t.Errorf("owner with archived = %d agents", n)
	}
}

// The owner's thread list names the API client that submitted a job, so the
// web UI can mark it "via <client>"; the owner's own jobs carry null.
func TestThreadListNamesTheSubmittingClient(t *testing.T) {
	_, url, st := jobAPIFixture(t)
	ctx := context.Background()
	for _, th := range []store.Thread{
		{ID: "d-api", Kind: "direct", Contact: "local", Repo: "ancilla/x", Client: "orch", State: "stalled", Instruction: "api"},
		{ID: "d-own", Kind: "direct", Contact: "local", Repo: "ancilla/x", State: "stalled", Instruction: "own"},
	} {
		if err := st.CreateThread(ctx, th); err != nil {
			t.Fatal(err)
		}
	}
	req, _ := http.NewRequest("GET", url+"/api/contacts/local/threads", nil)
	req.Header.Set("Authorization", "Bearer tok-owner")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var threads []map[string]any
	if err := json.NewDecoder(resp.Body).Decode(&threads); err != nil {
		t.Fatal(err)
	}
	got := map[string]any{}
	for _, th := range threads {
		got[th["id"].(string)] = th["api_client"]
	}
	if got["d-api"] != "orch" || got["d-own"] != nil {
		t.Fatalf("api_client = %v", got)
	}
}

// A running job says when its agent last did something and what kind of
// thing, never the command itself (vap-2pfy).
func TestJobAPIShowsARunningJobsLastActivity(t *testing.T) {
	_, url, st := jobAPIFixture(t)
	ctx := context.Background()
	for _, th := range []store.Thread{
		{ID: "d-run", Kind: "direct", Contact: "local", Repo: "ancilla/x", Client: "orch", State: "running", CreatedAt: "2026-12-12T04:00:00Z"},
		{ID: "d-new", Kind: "direct", Contact: "local", Repo: "ancilla/x", Client: "orch", State: "running", CreatedAt: "2026-12-12T05:00:00Z"},
	} {
		if err := st.CreateThread(ctx, th); err != nil {
			t.Fatal(err)
		}
	}
	body := `{"type":"tool_call","kind":"execute","tool":"shell","title":"curl -H 'Authorization: token SECRET' x","args":{"command":"curl SECRET"}}`
	if _, err := st.AddEvent(ctx, store.ThreadEvent{ThreadID: "d-run", EventID: "e1", BodyJSON: body}); err != nil {
		t.Fatal(err)
	}
	code, list, _ := apiCall(t, "GET", url+"/api/v1/jobs", "tok-orch", nil)
	if code != http.StatusOK {
		t.Fatalf("GET = %d %v", code, list)
	}
	jobs := map[string]map[string]any{}
	for _, j := range list["jobs"].([]any) {
		jobs[j.(map[string]any)["id"].(string)] = j.(map[string]any)
	}
	out := jobs["d-run"]
	if out["last_activity"] != "ran a command" || out["last_activity_at"] == nil || out["last_activity_at"] == "" {
		t.Fatalf("last activity = %v at %v", out["last_activity"], out["last_activity_at"])
	}
	raw, _ := json.Marshal(list)
	if strings.Contains(string(raw), "SECRET") {
		t.Fatal("the job API showed the command")
	}
	if _, err := st.AddEvent(ctx, store.ThreadEvent{ThreadID: "d-run", EventID: scheduler.CheckinEventPrefix + "t1-1",
		BodyJSON: `{"type":"fleet.checkin","text":"Check-in: in the last 30 min the agent ran 3 commands; last action just now."}`}); err != nil {
		t.Fatal(err)
	}
	_, list, _ = apiCall(t, "GET", url+"/api/v1/jobs", "tok-orch", nil)
	for _, j := range list["jobs"].([]any) {
		jobs[j.(map[string]any)["id"].(string)] = j.(map[string]any)
	}
	ci, _ := jobs["d-run"]["checkin"].(map[string]any)
	if ci["text"] != "Check-in: in the last 30 min the agent ran 3 commands; last action just now." || ci["at"] == "" {
		t.Fatalf("checkin = %v", jobs["d-run"]["checkin"])
	}
	if jobs["d-new"]["last_activity"] != nil || jobs["d-new"]["checkin"] != nil {
		t.Fatalf("a job with no events yet: %v", jobs["d-new"]["last_activity"])
	}
}
