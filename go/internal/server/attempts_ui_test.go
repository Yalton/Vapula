package server

import (
	"context"
	"net/http"
	"testing"
	"time"

	"vapula.dev/vapula/internal/store"
)

// vap-dqju.11: the job page shows the latest run's model, and while its work
// is checked the thread reads "publishing" with the stage and verify command.
func TestTheJobPageShowsTheRunsModelAndWhatIsBeingChecked(t *testing.T) {
	_, url, st := scopeFixture(t)
	ctx := context.Background()
	get := func() map[string]any {
		t.Helper()
		code, out := call(t, "GET", url+"/api/threads/d-own", "tok-owner", "")
		if code != http.StatusOK {
			t.Fatalf("GET thread = %d %v", code, out)
		}
		return out
	}
	if out := get(); out["model"] != "" || out["stage"] != "" {
		t.Fatalf("before a run: model %v stage %v, want empty", out["model"], out["stage"])
	}
	if err := st.UpdateThreadResult(ctx, "d-own", "running", "", 0, ""); err != nil {
		t.Fatal(err)
	}
	id, err := st.StartAttempt(ctx, store.Attempt{ThreadID: "d-own", WorkItemID: "direct:d-own", Agent: "local",
		Runtime: "opencode", Provider: "local", Model: "deep-coder"}, time.Now())
	if err != nil {
		t.Fatal(err)
	}
	if out := get(); out["state"] != "running" || out["model"] != "deep-coder" {
		t.Fatalf("while the agent works: state %v model %v", out["state"], out["model"])
	}
	if err := st.SetAttemptStage(ctx, id, "launched", "go test ./..."); err != nil {
		t.Fatal(err)
	}
	if out := get(); out["state"] != "publishing" || out["stage"] != "launched" || out["verify_command"] != "go test ./..." {
		t.Fatalf("while checking: %v %v %v", out["state"], out["stage"], out["verify_command"])
	}
	if err := st.FinishAttempt(ctx, id, store.AttemptEnd{Status: store.WorkStateDone}, time.Now()); err != nil {
		t.Fatal(err)
	}
	if err := st.UpdateThreadResult(ctx, "d-own", "pr", "", 7, "https://forge/pulls/7"); err != nil {
		t.Fatal(err)
	}
	if out := get(); out["state"] != "done" || out["stage"] != "" || out["model"] != "deep-coder" {
		t.Fatalf("after the run: %v %v %v", out["state"], out["stage"], out["model"])
	}
}
