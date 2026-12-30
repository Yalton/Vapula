package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// The repair hand-off, driven by the watch against a made-up repository: a
// fake forge, a real job store and a fake fault database. Nothing runs the
// queued job; no scheduler is started.

// Claim and Close make watchBeads a fault database the hand-off can claim in.
func (w *watchBeads) Claim(_ context.Context, _, beadID, assignee string) error {
	w.mu.Lock()
	defer w.mu.Unlock()
	for i := range w.beads {
		if w.beads[i].ID == beadID {
			w.beads[i].Status, w.beads[i].Assignee = "in_progress", assignee
		}
	}
	return nil
}

func (w *watchBeads) Close(_ context.Context, _, beadID, _ string) error {
	w.mu.Lock()
	defer w.mu.Unlock()
	for i := range w.beads {
		if w.beads[i].ID == beadID {
			w.beads[i].Status = "closed"
		}
	}
	return nil
}

type repairRig struct {
	t       *testing.T
	srv     *Server
	forge   *fakeBranchForge
	beads   *watchBeads
	now     time.Time
	private bool
	prHeads []string // head branches of the open pull requests into master
}

func newRepairRig(t *testing.T) *repairRig {
	srv, _, _ := newTestServer(t)
	r := &repairRig{t: t, srv: srv, forge: &fakeBranchForge{}, beads: &watchBeads{},
		now: time.Date(2027, 1, 2, 12, 0, 0, 0, time.UTC), private: true}
	base := r.forge.handler()
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, q *http.Request) {
		switch q.URL.Path {
		case "/api/v1/repos/agents/Vapula":
			_ = json.NewEncoder(w).Encode(map[string]any{"full_name": "agents/Vapula", "default_branch": "master", "private": r.private})
		case "/api/v1/repos/agents/Vapula/pulls":
			prs := []map[string]any{}
			for i, head := range r.prHeads {
				prs = append(prs, map[string]any{"number": i + 1, "head": map[string]any{"ref": head}, "base": map[string]any{"ref": "master"}})
			}
			_ = json.NewEncoder(w).Encode(prs)
		default:
			base.ServeHTTP(w, q)
		}
	}))
	t.Cleanup(ts.Close)
	srv.forge = adapters.NewForgejoClient(ts.URL, "tok", 5*time.Second)
	if _, _, err := srv.settings.Save(FleetSettings{Version: 1, Agents: []AgentSettings{{ID: "local", Name: "Local", Modes: []string{"direct"}}}}, 1); err != nil {
		t.Fatal(err)
	}
	srv.faultBeads = r.beads
	srv.now = func() time.Time { return r.now }
	srv.vapulaCfg.Canary.FaultDatabase = t.TempDir()
	srv.vapulaCfg.Signals.WatchDefaultBranch = []string{"agents/Vapula"}
	srv.vapulaCfg.Signals.RepairContact = "local"
	return r
}

// pass moves the clock on and makes one pass of the watch.
func (r *repairRig) pass(after time.Duration) {
	r.now = r.now.Add(after)
	r.srv.checkDefaultBranches(context.Background())
}

func (r *repairRig) red(sha string) {
	r.forge.set(sha, "failure", status("ci/unit", "failure", ""))
}

func (r *repairRig) green(sha string) {
	r.forge.set(sha, "success", status("ci/unit", "success", ""))
}

func (r *repairRig) jobs() []store.Thread {
	r.t.Helper()
	jobs, err := r.srv.store.ListThreadsByKind(context.Background(), "direct")
	if err != nil {
		r.t.Fatal(err)
	}
	return jobs
}

func (r *repairRig) wantJobs(n int, when string) {
	r.t.Helper()
	if got := r.jobs(); len(got) != n {
		r.t.Fatalf("%s: %d repair jobs, want %d (watch problem: %q)", when, len(got), n, r.srv.defaultBranch.problem)
	}
}

// Red gives one job after the wait, still red gives no second one (the same
// head, a new head, and after a restart), and green gives nothing and closes
// the bead the job held.
func TestARedBranchGetsOneRepairJob(t *testing.T) {
	r := newRepairRig(t)
	r.red("aaa111")
	r.pass(0)
	r.pass(10 * time.Minute)
	r.wantJobs(0, "inside the wait")

	r.pass(11 * time.Minute)
	r.wantJobs(1, "red past the wait")
	job := r.jobs()[0]
	if job.Repo != "agents/Vapula" || job.Contact != "local" || job.State != "queued" {
		t.Fatalf("job = %+v", job)
	}
	for _, want := range []string{"fault: vap-w1\n", "aaa111", "ci/unit", "against master"} {
		if !strings.Contains(job.Instruction, want) {
			t.Fatalf("instruction lacks %q:\n%s", want, job.Instruction)
		}
	}
	if b := r.beads.bead(0); b.Assignee != repairClient {
		t.Fatalf("the fault is not claimed for the job: %+v", b)
	}
	if _, found, err := r.srv.store.WorkItemByID(context.Background(), "direct:"+job.ID); err != nil || !found {
		t.Fatalf("no work item for the job: %v", err)
	}

	r.pass(10 * time.Minute)
	r.wantJobs(1, "still red")
	r.red("bbb222")
	r.pass(10 * time.Minute)
	r.pass(time.Hour)
	r.wantJobs(1, "red at a new head")
	r.srv.defaultBranch = defaultBranchWatch{} // a restart forgets the watch's memory
	r.pass(time.Minute)
	r.pass(time.Hour)
	r.wantJobs(1, "after a restart")

	r.green("ccc333")
	r.pass(10 * time.Minute)
	r.wantJobs(1, "green again")
	if b := r.beads.bead(0); b.Status != "closed" {
		t.Fatalf("the repaired fault stays open: %+v", b)
	}

	// A later red spell is a new one and may have its own repair.
	r.red("ddd444")
	r.pass(time.Hour)
	r.pass(21 * time.Minute)
	r.wantJobs(2, "a second red spell")
}

// The client_ref alone holds one commit to one job, also when the store's mark
// of the spell was lost between the two writes.
func TestOneCommitIsHandedOffOnce(t *testing.T) {
	r := newRepairRig(t)
	ctx := context.Background()
	r.red("aaa111")
	r.pass(0)
	r.pass(21 * time.Minute)
	r.wantJobs(1, "first hand-off")
	if err := r.srv.store.SetMeta(ctx, repairKey("agents/Vapula"), 0); err != nil {
		t.Fatal(err)
	}
	r.pass(10 * time.Minute)
	r.wantJobs(1, "same commit, mark lost")
}

func TestWhenNoRepairStarts(t *testing.T) {
	for name, c := range map[string]struct {
		set  func(*repairRig)
		jobs int
		says string
	}{
		"no agent named":      {set: func(r *repairRig) { r.srv.vapulaCfg.Signals.RepairContact = "" }},
		"a wrong agent name":  {set: func(r *repairRig) { r.srv.vapulaCfg.Signals.RepairContact = "locl" }, says: "names no agent"},
		"a public repository": {set: func(r *repairRig) { r.private = false }},
		"a listed public one": {set: func(r *repairRig) { r.private, r.srv.vapulaCfg.Signals.RepairPublic = false, []string{"agents/Vapula"} }, jobs: 1},
		"an open fix":         {set: func(r *repairRig) { r.prHeads = []string{"renovate/x", "fix-ci"} }},
		"only bot updates":    {set: func(r *repairRig) { r.prHeads = []string{"renovate/x", "dependabot/y"} }, jobs: 1},
		"a shorter set wait":  {set: func(r *repairRig) { r.srv.vapulaCfg.Signals.RepairAfterMinutes = 5 }, jobs: 1},
		"a longer set wait":   {set: func(r *repairRig) { r.srv.vapulaCfg.Signals.RepairAfterMinutes = 60 }},
		"someone has claimed it": {set: func(r *repairRig) {
			r.pass(0)
			_ = r.beads.Claim(context.Background(), "", "vap-w1", "someone")
		}},
	} {
		t.Run(name, func(t *testing.T) {
			r := newRepairRig(t)
			r.red("aaa111")
			c.set(r)
			r.pass(0)
			r.pass(21 * time.Minute)
			r.wantJobs(c.jobs, name)
			if !strings.Contains(r.srv.defaultBranch.problem, c.says) {
				t.Fatalf("problem = %q, want %q", r.srv.defaultBranch.problem, c.says)
			}
		})
	}
}
