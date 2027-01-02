package scheduler

import (
	"context"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// redPRs is a forge whose open PRs have the CI states in ci, by head commit.
type redPRs struct {
	fakePRs
	ci map[string]adapters.CIState
}

func (r redPRs) CommitStatuses(_ context.Context, _, _, sha string) ([]adapters.CommitStatus, error) {
	return checksIn(r.ci[sha]), nil
}

func (r redPRs) FailedCILogs(_ context.Context, _, _, sha string) (string, string, error) {
	return "FAIL TestBase: " + sha, "", nil
}

// A PR handed to the owner green that turns red later is reported on its
// bead once per red head commit, and stays followed (vap-ygek.25).
func TestFollowOwnerPRsReportsAPRThatTurnedRed(t *testing.T) {
	ctx := context.Background()
	st := openTestStore(t)
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{
		ID: "bead:org/r:b-1", SourceKind: "bead", ExternalID: "b-1", Repo: "org/r", AgentID: "local",
		State: store.WorkStateDone, Phase: store.PhasePROpened,
	}, time.Now()); err != nil {
		t.Fatal(err)
	}
	_ = st.SetWorkItemPR(ctx, "bead:org/r:b-1", 7, "https://forge/org/r/pulls/7", time.Now())
	prs := redPRs{fakePRs: fakePRs{7: {Number: 7, State: "open", HeadSHA: "aaa"}}, ci: map[string]adapters.CIState{"aaa": adapters.CISuccess}}
	fb := &notingBeads{}
	sched := &Scheduler{Store: st, Beads: fb, PRs: prs}

	follow := func() {
		t.Helper()
		if n, err := sched.FollowOwnerPRs(ctx); err != nil || n != 0 {
			t.Fatalf("settled = %d, %v; an open PR is not settled", n, err)
		}
	}
	follow()
	if len(fb.notes["b-1"]) != 0 {
		t.Fatalf("green PR noted: %v", fb.notes)
	}
	prs.ci["aaa"] = adapters.CIFailure
	follow()
	follow()
	if len(fb.notes["b-1"]) != 1 || !strings.Contains(fb.notes["b-1"][0], "FAIL TestBase: aaa") || !strings.Contains(fb.notes["b-1"][0], "PR #7") {
		t.Fatalf("notes = %q; want one note with the failing lines", fb.notes["b-1"])
	}
	if len(fb.labels["b-1"]) != 1 || fb.labels["b-1"][0] != "needs-owner" {
		t.Fatalf("labels = %v; want needs-owner", fb.labels["b-1"])
	}
	// A new red head is reported again.
	prs.fakePRs[7] = adapters.PullRequest{Number: 7, State: "open", HeadSHA: "bbb"}
	prs.ci["bbb"] = adapters.CIFailure
	follow()
	if len(fb.notes["b-1"]) != 2 || !strings.Contains(fb.notes["b-1"][1], "FAIL TestBase: bbb") {
		t.Fatalf("notes = %q; want a second note for the new red head", fb.notes["b-1"])
	}
	if left, _ := st.ListAwaitingOwnerMerge(ctx); len(left) != 1 {
		t.Fatalf("awaiting = %d; the red PR must stay followed", len(left))
	}
}
