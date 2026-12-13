package scheduler

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// vap-dqju.10: a job that ends with a PR notes it with its agent, model and
// the commit the fleet pushed last.
func TestAJobsPullRequestIsNotedForTheTrackRecord(t *testing.T) {
	d := &turnDriver{turns: []map[string]string{{"work.txt": "one\ntwo\n"}}}
	f := newRestartFixture(t, "test -f work.txt", d)
	f.g.Store = f.st
	f.localJob(t)
	f.js.Model = "deep-coder"
	_ = f.js.save(f.dir)
	f.restart(t)
	out, _ := exec.Command("git", "-C", filepath.Join(f.forgeRoot, "org", "r.git"), "rev-parse", "vapula/r-1").Output()
	head := strings.TrimSpace(string(out))
	if got := f.state(t); got.State != store.WorkStateDone {
		t.Fatalf("item = %s/%s, want done", got.State, got.Phase)
	}
	open, err := f.st.OpenFleetPulls(context.Background())
	if err != nil || len(open) != 1 {
		t.Fatalf("open fleet pulls = %+v, %v", open, err)
	}
	p := open[0]
	if p.Repo != "org/r" || p.Number != 7 || p.Source != "fleet-bead" || p.WorkRef != f.item.ID ||
		p.Agent != "local" || p.Model != "deep-coder" || p.Tier != "local" || p.Risk != "unrated" {
		t.Fatalf("noted pull = %+v", p)
	}
	if head == "" || p.FleetSHA != head {
		t.Fatalf("fleet_sha = %q, want the job's last commit %q", p.FleetSHA, head)
	}
	if p.LinesChanged != 2 {
		t.Fatalf("lines_changed = %d, want 2", p.LinesChanged)
	}
	if _, err := os.Stat(filepath.Join(f.dir, "repo")); !os.IsNotExist(err) {
		t.Fatalf("job checkout left behind: %v", err)
	}
}

// Noted PRs settle once they merge or close: merged at the fleet's commit is
// unchanged, merged at another head had owner commits, closed unmerged was
// turned down, and an open one waits.
func TestNotedPullRequestsSettleWithHowTheOwnerTreatedThem(t *testing.T) {
	ctx := context.Background()
	st := openTestStore(t)
	opened := time.Date(2026, 12, 12, 10, 0, 0, 0, time.UTC)
	for n, sha := range map[int]string{1: "aaa", 2: "bbb", 3: "ccc", 4: "ddd"} {
		if err := st.NoteFleetPull(ctx, store.FleetPull{Repo: "Org/R", Number: n, Source: "vapula-direct", WorkRef: "w", Agent: "claude",
			Model: "opus", Tier: "frontier", LinesChanged: 10, FleetSHA: sha}, opened); err != nil {
			t.Fatal(err)
		}
	}
	prs := fakePRs{
		1: {Number: 1, State: "closed", Merged: true, HeadSHA: "aaa"},
		2: {Number: 2, State: "closed", Merged: true, HeadSHA: "owner-pushed"},
		3: {Number: 3, State: "closed"},
		4: {Number: 4, State: "open", HeadSHA: "ddd"},
	}
	s := &Scheduler{Store: st, PRs: prs, Now: func() time.Time { return opened.Add(90 * time.Minute) }}
	if n, err := s.SettleFleetPulls(ctx); err != nil || n != 3 {
		t.Fatalf("settled = %d, %v, want 3", n, err)
	}
	settled, _ := st.SettledFleetPulls(ctx)
	got := map[int]string{}
	for _, p := range settled {
		got[p.Number] = p.Outcome
		if p.Number == 1 && (p.MergeSeconds == nil || *p.MergeSeconds != 5400) {
			t.Fatalf("merge seconds = %v, want 5400", p.MergeSeconds)
		}
	}
	want := map[int]string{1: "merged_unchanged", 2: "merged_owner_commits", 3: "closed_unmerged"}
	for n, o := range want {
		if got[n] != o {
			t.Fatalf("outcomes = %v, want %v", got, want)
		}
	}
	// A settled PR is never changed again, and the open one is still open.
	prs[1] = adapters.PullRequest{Number: 1, State: "closed"}
	if n, _ := s.SettleFleetPulls(ctx); n != 0 {
		t.Fatalf("second pass settled %d, want 0", n)
	}
	if err := st.NoteFleetPull(ctx, store.FleetPull{Repo: "org/r", Number: 1, Agent: "codex", FleetSHA: "zzz", LinesChanged: -1}, opened); err != nil {
		t.Fatal(err)
	}
	settled, _ = st.SettledFleetPulls(ctx)
	for _, p := range settled {
		if p.Number == 1 && (p.Outcome != "merged_unchanged" || p.Agent != "claude" || p.FleetSHA != "aaa") {
			t.Fatalf("a settled pull changed: %+v", p)
		}
	}
	if open, _ := st.OpenFleetPulls(ctx); len(open) != 1 || open[0].Number != 4 {
		t.Fatalf("open = %+v, want PR 4", open)
	}
}
