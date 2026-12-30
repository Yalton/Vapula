package store

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
	"time"
)

// An owner's message to a job parked for the owner queues it again, carrying the
// message into the next attempt's prompt; one to a finished job is not kept
// (vap-ygek.36).
func TestAFollowUpRequeuesAParkedJobWithTheMessage(t *testing.T) {
	ctx := context.Background()
	st := openTestStore(t)
	t0 := time.Unix(1700000000, 0)
	if err := st.EnqueueWorkItem(ctx, WorkItem{ID: "direct:d-1", SourceKind: "direct", Repo: "o/r", ExternalID: "d-1",
		AgentID: "claude", PayloadJSON: `{"thread_id":"d-1","instruction":"Fix the build"}`}, t0); err != nil {
		t.Fatal(err)
	}
	if _, err := st.TransitionWorkItem(ctx, "direct:d-1", WorkStateNeedsOwner, "verify_failed_pr_open", "code_fail", "docker: not found", t0); err != nil {
		t.Fatal(err)
	}
	prior, taken, err := st.AddFollowUpForThread(ctx, "d-1", "o/r", "d-1", "Docker is installed now; try again", t0.Add(time.Second))
	if err != nil || !taken || prior != WorkStateNeedsOwner {
		t.Fatalf("AddFollowUpForThread = %q %v %v", prior, taken, err)
	}
	got, ok, err := st.ClaimNextWorkItem(ctx, "vapulad", map[string]int{"claude": 1}, time.Minute, t0.Add(2*time.Second))
	if err != nil || !ok || got.ID != "direct:d-1" {
		t.Fatalf("claim after follow-up = %+v %v %v", got, ok, err)
	}
	var m map[string]any
	_ = json.Unmarshal([]byte(got.PayloadJSON), &m)
	if m["instruction"] != "Fix the build" || !strings.HasSuffix(FollowUpPrompt("Fix the build", m), "act on it:\nDocker is installed now; try again") {
		t.Fatalf("payload = %v", m)
	}
	// A message while the attempt is in flight, between agent turns, is kept: when
	// the attempt ends the job runs again with it.
	if prior, taken, err := st.AddFollowUpForThread(ctx, "d-1", "o/r", "d-1", "and the docs", t0.Add(3*time.Second)); err != nil || !taken || prior != WorkStateClaimed {
		t.Fatalf("in-flight follow-up = %q %v %v", prior, taken, err)
	}
	if _, err := st.TransitionWorkItem(ctx, "direct:d-1", WorkStateDone, "pr_opened", "", "", t0.Add(4*time.Second)); err != nil {
		t.Fatal(err)
	}
	again, ok, err := st.ClaimNextWorkItem(ctx, "vapulad", map[string]int{"claude": 1}, time.Minute, t0.Add(5*time.Second))
	if err != nil || !ok || again.ID != "direct:d-1" || !strings.Contains(again.PayloadJSON, `"and the docs"`) || strings.Contains(again.PayloadJSON, followUpPending) {
		t.Fatalf("after the attempt ended, claim = %+v %v %v", again, ok, err)
	}
	// The mark is spent: the next end is final.
	if _, err := st.TransitionWorkItem(ctx, "direct:d-1", WorkStateDone, "pr_opened", "", "", t0.Add(6*time.Second)); err != nil {
		t.Fatal(err)
	}
	if _, ok, _ := st.ClaimNextWorkItem(ctx, "vapulad", map[string]int{"claude": 1}, time.Minute, t0.Add(7*time.Second)); ok {
		t.Fatal("the job ran a third time")
	}
	// A stop by the owner is final even with a message pending.
	if _, _, err := st.AddFollowUpForThread(ctx, "d-1", "o/r", "d-1", "x", t0.Add(8*time.Second)); err != nil {
		t.Fatal(err)
	}
	if _, ok, _ := st.ClaimNextWorkItem(ctx, "vapulad", map[string]int{"claude": 1}, time.Minute, t0.Add(9*time.Second)); !ok {
		t.Fatal("a done job with a new message was not queued again")
	}
	if _, _, err := st.AddFollowUpForThread(ctx, "d-1", "o/r", "d-1", "y", t0.Add(10*time.Second)); err != nil {
		t.Fatal(err)
	}
	if _, err := st.TransitionWorkItem(ctx, "direct:d-1", WorkStateNeedsOwner, "stopped", "stopped", "stopped by operator", t0.Add(11*time.Second)); err != nil {
		t.Fatal(err)
	}
	if _, ok, _ := st.ClaimNextWorkItem(ctx, "vapulad", map[string]int{"claude": 1}, time.Minute, t0.Add(12*time.Second)); ok {
		t.Fatal("a stopped job ran again")
	}
	// A merged job's branch is spent: a message to it is not taken, and one that came
	// in while its attempt ran does not run it again.
	if _, err := st.TransitionWorkItem(ctx, "direct:d-1", WorkStateDone, "merged", "", "", t0.Add(13*time.Second)); err != nil {
		t.Fatal(err)
	}
	if prior, taken, _ := st.AddFollowUpForThread(ctx, "d-1", "o/r", "d-1", "z", t0.Add(14*time.Second)); taken || prior != WorkStateDone {
		t.Fatalf("a merged job took a follow-up: %q %v", prior, taken)
	}
}

// A follow-up that came in while an attempt ran is in the prompt of the next attempt
// however that attempt ended, so it never runs the job one time too many.
func TestAFollowUpRunsTheJobOnlyOnceMore(t *testing.T) {
	ctx := context.Background()
	st := openTestStore(t)
	t0 := time.Unix(1700000000, 0)
	if err := st.EnqueueWorkItem(ctx, WorkItem{ID: "direct:d-2", SourceKind: "direct", Repo: "o/r", ExternalID: "d-2",
		AgentID: "claude", PayloadJSON: `{"thread_id":"d-2","instruction":"Go"}`}, t0); err != nil {
		t.Fatal(err)
	}
	claim := func(at int) bool {
		_, ok, err := st.ClaimNextWorkItem(ctx, "vapulad", map[string]int{"claude": 1}, time.Minute, t0.Add(time.Duration(at)*time.Second))
		if err != nil {
			t.Fatal(err)
		}
		return ok
	}
	claim(1)
	if _, _, err := st.AddFollowUpForThread(ctx, "d-2", "o/r", "d-2", "msg", t0.Add(2*time.Second)); err != nil {
		t.Fatal(err)
	}
	// The attempt is put back (forge down), and the next one carries the message.
	if _, err := st.TransitionWorkItem(ctx, "direct:d-2", WorkStateQueued, "forge_unavailable", "forge_unavailable", "", t0.Add(3*time.Second)); err != nil {
		t.Fatal(err)
	}
	if !claim(4) {
		t.Fatal("the requeued job was not claimed")
	}
	if _, err := st.TransitionWorkItem(ctx, "direct:d-2", WorkStateDone, "pr_opened", "", "", t0.Add(5*time.Second)); err != nil {
		t.Fatal(err)
	}
	if claim(6) {
		t.Fatal("the job ran once more after an attempt that already had the message")
	}
}
