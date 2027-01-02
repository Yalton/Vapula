package scheduler

import (
	"context"
	"slices"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// Every answer the forge gives about checks and merging, through the merge
// wait. A check may run for run and wait for a runner for queue.
func TestTheMergeWaitActsOnEachAnswer(t *testing.T) {
	const run, queue = 300 * time.Millisecond, 3 * time.Second
	const passed, failed, notStarted, none, running = adapters.CISuccess, adapters.CIFailure, adapters.CINotStarted, adapters.CINone, adapters.CIPending
	long := func(state adapters.CIState, then ...adapters.CIState) []adapters.CIState { // longer than run
		return append(slices.Repeat([]adapters.CIState{state}, 100), then...)
	}
	for _, c := range []struct {
		name   string
		states []adapters.CIState
		polls  []error
		merges []error
		repair bool
		queue  time.Duration
		phase  string
		detail string
	}{
		{name: "passed", states: []adapters.CIState{running, passed}, phase: "merged"},
		{name: "failed", states: []adapters.CIState{running, failed}, phase: "ci_failed"},
		{name: "not started for longer than a check may run (vap-svg86)", states: long(notStarted, running, passed), phase: "merged"},
		{name: "not started: the runners stay busy (vap-svg86)", states: long(notStarted), queue: run / 3, phase: "ci_wait_failed", detail: "the runners are busy"},
		{name: "still checking for too long (vap-svg86)", states: long(running), phase: "ci_wait_failed", detail: "CI did not finish within"},
		{name: "no checks", states: long(none), phase: store.PhasePROpened, detail: "no CI check reported"},
		{name: "no checks yet on a repair (vap-3eods)", states: long(none, running, passed), repair: true, phase: "merged"},
		{name: "no checks ever on a repair (vap-3eods)", states: long(none), queue: run / 3, repair: true, phase: store.PhasePROpened},
		{name: "away for longer than a check may run", polls: slices.Repeat([]error{forge502()}, 100), phase: "merged"},
		{name: "conflict", merges: []error{&adapters.StatusError{Code: 409}}, phase: "rebase_conflict"},
	} {
		t.Run(c.name, func(t *testing.T) {
			t.Parallel()
			forge := &fakePublishForge{hasCI: true, ciStates: c.states, ciErrors: c.polls, mergeErrors: c.merges}
			g := GitPipelineExecutor{Forge: forge, CIPollInterval: 5 * time.Millisecond, CIWaitTimeout: run, CIQueueTimeout: queue, ForgeRetryWindow: -1}
			if c.queue > 0 {
				g.CIQueueTimeout = c.queue
			}
			auth := adapters.GitAuthority{Merge: "agent", DefaultBranch: "main"}
			if c.repair {
				auth.OnlyIf = func() bool { return true }
			}
			out := g.publishAndMergePR(context.Background(), &store.WorkItem{ExternalID: "b-1", Repo: "o/r"}, t.TempDir(), "",
				"o", "r", "vapula/b-1", "main", auth, adapters.PullRequest{Number: 3, URL: "u", HeadSHA: "abc"}, nil, nil, nil, nil, "")
			if out.Phase != c.phase || !strings.Contains(out.ErrorDetail, c.detail) {
				t.Fatalf("outcome = %s %q; want %s %q", out.Phase, out.ErrorDetail, c.phase, c.detail)
			}
			if merged := len(forge.mergeReqs) > 0; merged != (c.phase == "merged" || c.merges != nil) {
				t.Fatalf("merge calls = %+v", forge.mergeReqs)
			}
		})
	}
}
