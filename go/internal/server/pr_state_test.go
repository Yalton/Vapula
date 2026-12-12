package server

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
)

// vap-3eu9: job_status says whether a done job's PR merged, so a dispatcher
// can tell "PR delivered" from "work finished".
func TestJobStatusSaysWhetherThePRMerged(t *testing.T) {
	forge := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := r.URL.Path[strings.LastIndex(r.URL.Path, "/")+1:]
		switch n {
		case "1":
			fmt.Fprint(w, `{"number":1,"state":"open","merged":false}`)
		case "2":
			fmt.Fprint(w, `{"number":2,"state":"closed","merged":true}`)
		case "3":
			fmt.Fprint(w, `{"number":3,"state":"closed","merged":false}`)
		default:
			http.Error(w, `{"message":"down"}`, http.StatusBadGateway)
		}
	}))
	t.Cleanup(forge.Close)
	srv, ts, st := newTestServer(t, WithPassword("s3cr3t"), WithForge(adapters.NewForgejoClient(forge.URL, "tok", 5*time.Second)))
	srv.auth.AddBearerToken("tok-1", "waygate")
	writeAgents(t, srv.cfg.StateDir)
	c := &mcpClient{t: t, url: ts.URL + "/mcp", token: "tok-1"}
	ids := map[int]string{}

	for _, tc := range []struct {
		pr   int
		want any
	}{{0, nil}, {1, "open"}, {2, "merged"}, {3, "closed"}, {4, "unknown"}} {
		ids[tc.pr] = ""
		job, text, isErr := c.call("submit_job", map[string]any{"repo": "o/r", "task": fmt.Sprintf("task %d", tc.pr)})
		if isErr {
			t.Fatalf("submit_job: %s", text)
		}
		id := job["job_id"].(string)
		ids[tc.pr] = id
		if tc.pr > 0 {
			if err := st.UpdateThreadResult(t.Context(), id, "pr", "", tc.pr, fmt.Sprintf("https://forge/o/r/pulls/%d", tc.pr)); err != nil {
				t.Fatal(err)
			}
		}
		status, text, isErr := c.call("job_status", map[string]any{"job_id": id})
		if isErr || status["pr_state"] != tc.want {
			t.Fatalf("PR %d: pr_state = %v, want %v (%s)", tc.pr, status["pr_state"], tc.want, text)
		}
		if tc.pr > 0 && (status["state"] != "done" || status["done"] != true) {
			t.Fatalf("PR %d: state = %v done = %v, want done", tc.pr, status["state"], status["done"])
		}
	}

	// vap-dk2e: a message to a job whose PR merged or closed is refused and
	// does not run the job again; an open PR still takes a follow-up.
	for _, pr := range []int{2, 3} {
		out, text, isErr := c.call("send_message", map[string]any{"job_id": ids[pr], "text": "one more thing"})
		if !isErr || !strings.Contains(text, "submit a new job") {
			t.Fatalf("send_message to a job whose PR is %d: isErr=%v %s %v", pr, isErr, text, out)
		}
		if th, _ := st.GetThread(t.Context(), ids[pr]); th == nil || th.State != "pr" {
			t.Fatalf("PR %d: the refused message still changed the job: %+v", pr, th)
		}
	}
	if out, text, isErr := c.call("send_message", map[string]any{"job_id": ids[1], "text": "one more thing"}); isErr || out["ok"] != true {
		t.Fatalf("send_message to a job with an open PR: %s", text)
	}
}
