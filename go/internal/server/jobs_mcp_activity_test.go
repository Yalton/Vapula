package server

import (
	"context"
	"testing"

	"vapula.dev/vapula/internal/scheduler"
	"vapula.dev/vapula/internal/store"
)

// job_status and list_jobs give a running job its last activity and latest
// check-in, as GET /api/v1/jobs does, and a finished job neither
// (vap-yrcc).
func TestJobsMCPShowsARunningJobsActivity(t *testing.T) {
	srv, ts, st := newTestServer(t, WithPassword("s3cr3t"))
	srv.auth.AddBearerToken("tok-1", "waygate")
	writeAgents(t, srv.cfg.StateDir)
	ctx := context.Background()
	for _, th := range []store.Thread{
		{ID: "d-run", Kind: "direct", Contact: "local", Repo: "o/r", Client: "waygate", State: "running", CreatedAt: "2026-12-12T04:00:00Z"},
		{ID: "d-done", Kind: "direct", Contact: "local", Repo: "o/r", Client: "waygate", State: "done", CreatedAt: "2026-12-12T03:00:00Z"},
	} {
		if err := st.CreateThread(ctx, th); err != nil {
			t.Fatal(err)
		}
	}
	for _, id := range []string{"d-run", "d-done"} {
		if _, err := st.AddEvent(ctx, store.ThreadEvent{ThreadID: id, EventID: "e1-" + id,
			BodyJSON: `{"type":"tool_call","kind":"execute","tool":"shell","title":"make test"}`}); err != nil {
			t.Fatal(err)
		}
		if _, err := st.AddEvent(ctx, store.ThreadEvent{ThreadID: id, EventID: scheduler.CheckinEventPrefix + "t1-" + id,
			BodyJSON: `{"type":"fleet.checkin","text":"Check-in: in the last 30 min the agent ran 3 commands; last action just now."}`}); err != nil {
			t.Fatal(err)
		}
	}
	c := &mcpClient{t: t, url: ts.URL + "/mcp", token: "tok-1"}
	status, text, isErr := c.call("job_status", map[string]any{"job_id": "d-run"})
	if isErr {
		t.Fatalf("job_status: %s", text)
	}
	ci, _ := status["checkin"].(map[string]any)
	if status["last_activity"] != "ran a command" || status["last_activity_at"] == nil || ci == nil || ci["at"] == "" ||
		ci["text"] != "Check-in: in the last 30 min the agent ran 3 commands; last action just now." {
		t.Fatalf("job_status of a running job = %s", text)
	}
	done, text, _ := c.call("job_status", map[string]any{"job_id": "d-done"})
	if _, ok := done["last_activity"]; ok {
		t.Fatalf("job_status of a finished job = %s", text)
	}
	if _, ok := done["checkin"]; ok {
		t.Fatalf("job_status of a finished job = %s", text)
	}
	out, text, isErr := c.call("list_jobs", map[string]any{"repo": "o/r"})
	if isErr {
		t.Fatalf("list_jobs: %s", text)
	}
	for _, j := range out["jobs"].([]any) {
		job := j.(map[string]any)
		_, has := job["checkin"]
		if has != (job["job_id"] == "d-run") {
			t.Fatalf("list_jobs: %s", text)
		}
	}
}
