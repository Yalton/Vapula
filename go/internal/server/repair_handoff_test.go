package server

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/jobs"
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
	url     string
	forge   *fakeBranchForge
	beads   *watchBeads
	now     time.Time
	private bool
	prHeads []string // head branches of the open pull requests into master
}

func newRepairRig(t *testing.T) *repairRig {
	srv, web, _ := newTestServer(t)
	r := &repairRig{t: t, srv: srv, url: web.URL, forge: &fakeBranchForge{}, beads: &watchBeads{},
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
	saveFleet(t, srv, func(f *FleetLimits) {
		f.WatchDefaultBranch, f.RepairContact = []string{"agents/Vapula"}, "local"
	})
	return r
}

// finishJobs ends every job, as a scheduler would.
func (r *repairRig) finishJobs() {
	r.t.Helper()
	for _, j := range r.jobs() {
		if err := r.srv.store.UpdateThreadResult(context.Background(), j.ID, "done", "", 0, ""); err != nil {
			r.t.Fatal(err)
		}
	}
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
	for _, want := range []string{"fault: vap-w1\n", "aaa111", "ci/unit", "never disable"} {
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
	r.finishJobs()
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
		"no agent named":                      {set: func(r *repairRig) { saveFleet(r.t, r.srv, func(f *FleetLimits) { f.RepairContact = "" }) }},
		"a wrong agent name":                  {set: func(r *repairRig) { saveFleet(r.t, r.srv, func(f *FleetLimits) { f.RepairContact = "locl" }) }, says: "names no agent"},
		"a public repository":                 {set: func(r *repairRig) { r.private = false }, jobs: 1},
		"an open fix":                         {set: func(r *repairRig) { r.prHeads = []string{"renovate/x", "fix-ci"} }},
		"only bot updates":                    {set: func(r *repairRig) { r.prHeads = []string{"renovate/x", "dependabot/y"} }, jobs: 1},
		"a shorter set wait":                  {set: func(r *repairRig) { r.srv.vapulaCfg.Signals.RepairAfterMinutes = 5 }, jobs: 1},
		"a longer set wait":                   {set: func(r *repairRig) { r.srv.vapulaCfg.Signals.RepairAfterMinutes = 60 }},
		"an unfinished job in the repository": {set: func(r *repairRig) { r.addJob("Agents/vapula", "", "running") }},
		"a repair unfinished elsewhere":       {set: func(r *repairRig) { r.addJob("agents/other", repairClient, "queued") }},
		"the day's repairs used up": {set: func(r *repairRig) {
			for range 4 {
				r.addJob("agents/other", repairClient, "done")
			}
		}},
		"three repairs today": {set: func(r *repairRig) {
			for range 3 {
				r.addJob("agents/other", repairClient, "done")
			}
		}, jobs: 1},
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
			before := len(r.jobs())
			r.pass(21 * time.Minute)
			r.wantJobs(before+c.jobs, name)
			if !strings.Contains(r.srv.defaultBranch.problem, c.says) {
				t.Fatalf("problem = %q, want %q", r.srv.defaultBranch.problem, c.says)
			}
		})
	}
}

// A save refuses a repository or a repair agent the watcher could not use, and
// what it accepts is what the next pass reads.
func TestSavingTheWatchedRepositoriesAndRepairAgent(t *testing.T) {
	r := newRepairRig(t)
	saveFleet(t, r.srv, func(f *FleetLimits) { f.WatchDefaultBranch, f.RepairContact = nil, "" })
	put := func(repos []string, contact string) (int, string) {
		t.Helper()
		set, err := r.srv.settings.Load()
		if err != nil {
			t.Fatal(err)
		}
		set.Agents = []AgentSettings{
			{ID: "local", Name: "Local", Handle: "local", Engine: EngineSettings{Runtime: "opencode", Provider: "local", Model: "m1"}, Modes: []string{"direct"}, MaxConcurrent: 1},
			{ID: "old", Name: "Old", Handle: "old", Engine: EngineSettings{Runtime: "opencode", Provider: "local", Model: "m1"}, Modes: []string{"direct"}, MaxConcurrent: 1, Archived: true},
		}
		if _, _, err := r.srv.settings.Save(set, set.Version); err != nil {
			t.Fatal(err)
		}
		set.Version++
		set.Fleet.WatchDefaultBranch, set.Fleet.RepairContact = repos, contact
		body, err := json.Marshal(map[string]any{"settings": set, "version": set.Version})
		if err != nil {
			t.Fatal(err)
		}
		req, _ := http.NewRequest(http.MethodPut, r.url+"/api/settings", strings.NewReader(string(body)))
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		reply, _ := io.ReadAll(resp.Body)
		return resp.StatusCode, string(reply)
	}
	for name, c := range map[string]struct {
		repos   []string
		contact string
		field   string
	}{
		"not owner/name":     {[]string{"Vapula"}, "", "fleet.watch_default_branch"},
		"no such repository": {[]string{"agents/Vapla"}, "", "fleet.watch_default_branch"},
		"no such agent":      {nil, "locl", "fleet.repair_contact"},
		"an archived agent":  {nil, "old", "fleet.repair_contact"},
	} {
		if code, reply := put(c.repos, c.contact); code != http.StatusBadRequest || !strings.Contains(reply, c.field) {
			t.Fatalf("%s: %d %s", name, code, reply)
		}
	}
	if code, reply := put([]string{" agents/Vapula ", "", "agents/Vapula"}, "local"); code != http.StatusOK {
		t.Fatalf("a good save: %d %s", code, reply)
	}
	set, err := r.srv.settings.Load()
	if err != nil || !slices.Equal(set.Fleet.WatchDefaultBranch, []string{"agents/Vapula"}) || set.Fleet.RepairContact != "local" {
		t.Fatalf("saved %v %q (%v)", set.Fleet.WatchDefaultBranch, set.Fleet.RepairContact, err)
	}
	r.red("aaa111")
	r.pass(0)
	r.pass(21 * time.Minute)
	r.wantJobs(1, "after the save")
	if code, reply := put([]string{""}, ""); code != http.StatusOK {
		t.Fatalf("switching off: %d %s", code, reply)
	}
	if set, _ := r.srv.settings.Load(); set.Fleet.WatchDefaultBranch != nil {
		t.Fatalf("an empty list saved as %q", set.Fleet.WatchDefaultBranch)
	}
}

// addJob puts a job in the store, submitted now by client.
func (r *repairRig) addJob(repo, client, state string) {
	r.t.Helper()
	ctx := context.Background()
	th, err := jobs.DirectService{Store: r.srv.store, Now: r.srv.now}.SubmitDirectJob(ctx, jobs.DirectJob{
		Contact: "local", Repo: repo, Instruction: "work", Client: client,
	})
	if err == nil {
		err = r.srv.store.UpdateThreadResult(ctx, th.ID, state, "", 0, "")
	}
	if err != nil {
		r.t.Fatal(err)
	}
}
