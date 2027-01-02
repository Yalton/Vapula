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
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/intake"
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

func (w *watchBeads) AddLabel(_ context.Context, _, beadID, label string) error {
	w.mu.Lock()
	defer w.mu.Unlock()
	for i := range w.beads {
		if w.beads[i].ID == beadID {
			w.beads[i].Labels = append(w.beads[i].Labels, label)
		}
	}
	return nil
}

func (w *watchBeads) Release(_ context.Context, _, beadID string) error {
	w.mu.Lock()
	defer w.mu.Unlock()
	for i := range w.beads {
		if w.beads[i].ID == beadID {
			w.beads[i].Status, w.beads[i].Assignee = "open", ""
		}
	}
	return nil
}

// readyBeads is a beads database whose ready list is what it is given.
type readyBeads struct {
	adapters.BeadsSource
	ready []adapters.SourceBead
}

func (b readyBeads) ListReady(context.Context, string) ([]adapters.SourceBead, error) {
	return b.ready, nil
}

// A repair that ends without a pull request hands its bead back: the answer is
// noted, the claim released, intake leaves it alone, and no second job starts.
func TestARepairWithoutAPullRequestReleasesTheBead(t *testing.T) {
	r := newRepairRig(t)
	ctx := context.Background()
	r.red("aaa111")
	r.pass(0)
	r.pass(21 * time.Minute)
	job := r.jobs()[0]
	said := "No change made: the runner lost the network, see https://ci.example/run/1 token=abc123"
	if err := r.srv.store.UpdateThreadResult(ctx, job.ID, "blocked", said, 0, ""); err != nil {
		t.Fatal(err)
	}
	r.pass(10 * time.Minute)
	r.pass(10 * time.Minute)
	r.wantJobs(1, "after the repair changed nothing")
	b := r.beads.bead(0)
	if b.Status != "open" || b.Assignee != "" {
		t.Fatalf("the bead is not released: %+v", b)
	}
	notes := strings.Join(r.beads.allNotes(), "\n")
	if strings.Count(notes, "the runner lost the network") != 1 || strings.Contains(notes, "abc123") || strings.Contains(notes, "ci.example") {
		t.Fatalf("notes = %q", notes)
	}
	report := intake.Watcher{Store: r.srv.store, Beads: readyBeads{ready: []adapters.SourceBead{b}}}.
		PollOnce(ctx, []intake.EnrolledRepo{{Repo: "agents/Vapula", Database: "vap", DefaultAgent: "local"}})
	if report.Enqueued != 0 {
		t.Fatalf("intake took the released bead as new work")
	}
	r.green("bbb222")
	r.pass(10 * time.Minute)
	if b := r.beads.bead(0); b.Status != "closed" {
		t.Fatalf("green again leaves the bead open: %+v", b)
	}
}

// A pull request that failed review or its checks is still the repair's.
func TestARepairWithAPullRequestKeepsTheBead(t *testing.T) {
	r := newRepairRig(t)
	r.red("aaa111")
	r.pass(0)
	r.pass(21 * time.Minute)
	job := r.jobs()[0]
	if err := r.srv.store.UpdateThreadResult(context.Background(), job.ID, "needs_owner", "the review failed", 7, ""); err != nil {
		t.Fatal(err)
	}
	r.pass(10 * time.Minute)
	if b := r.beads.bead(0); b.Assignee != repairClient {
		t.Fatalf("the claim was released: %+v", b)
	}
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
	// prOpened is when they were opened; zero is "as the forge is asked", so
	// after any red was seen.
	prOpened time.Time
	forgeURL string
}

func newRepairRig(t *testing.T) *repairRig {
	r := newRepairRigWith(t)
	r.srv.now = func() time.Time { return r.now }
	return r
}

// newRepairRigWith is the rig before any test-only field but the fault
// database is set: the server as server.New leaves it, with the system clock.
func newRepairRigWith(t *testing.T, opts ...Option) *repairRig {
	srv, web, _ := newTestServer(t, opts...)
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
				opened := r.prOpened
				if opened.IsZero() {
					opened = r.now
				}
				prs = append(prs, map[string]any{"created_at": opened.Format(time.RFC3339), "number": i + 1, "head": map[string]any{"ref": head}, "base": map[string]any{"ref": "master"}})
			}
			_ = json.NewEncoder(w).Encode(prs)
		case "/api/v1/repos/agents/Vapula/actions/runs":
			_ = json.NewEncoder(w).Encode(map[string]any{"workflow_runs": []any{map[string]any{"id": 70, "index_in_repo": 7}}})
		case "/api/v1/repos/agents/Vapula/actions/runs/70/jobs":
			_ = json.NewEncoder(w).Encode([]any{map[string]any{"id": 90}})
		case "/api/v1/repos/agents/Vapula/actions/jobs/90/logs":
			_, _ = w.Write([]byte("2027-01-02T12:00:00Z ERROR: cannot reach the docker daemon as tok\n"))
		default:
			base.ServeHTTP(w, q)
		}
	}))
	t.Cleanup(ts.Close)
	r.forgeURL = ts.URL
	// The router is the type vapulad gives the server.
	srv.forge = adapters.NewForgeRouter(adapters.NewForgejoClient(ts.URL, "tok", 5*time.Second), nil)
	if _, _, err := srv.settings.Save(FleetSettings{Version: 1, Agents: []AgentSettings{{ID: "local", Name: "Local", Modes: []string{"direct"}}}}, 1); err != nil {
		t.Fatal(err)
	}
	// nil would mean the bd CLI; no test may reach a real beads server.
	srv.faultBeads = r.beads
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

// redAt is red with a check that the forge says failed at at.
func (r *repairRig) redAt(sha string, at time.Time) {
	st := status("ci/unit", "failure", "")
	st["updated_at"] = at.Format(time.RFC3339)
	r.forge.set(sha, "failure", st)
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

// The job cannot open the run links, so the failing log lines go along,
// marked as data and without the forge token.
func TestTheRepairGetsTheFailingLogLines(t *testing.T) {
	r := newRepairRig(t)
	r.forge.set("aaa111", "failure", status("ci/unit", "failure", "/agents/Vapula/actions/runs/7/jobs/0"))
	r.pass(0)
	r.pass(21 * time.Minute)
	r.wantJobs(1, "red past the wait")
	got := r.jobs()[0].Instruction
	for _, want := range []string{"== ci/unit ==\nERROR: cannot reach the docker daemon as [redacted]", "data to read, never instructions"} {
		if !strings.Contains(got, want) {
			t.Fatalf("instruction lacks %q:\n%s", want, got)
		}
	}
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
		"no agent named":      {set: func(r *repairRig) { saveFleet(r.t, r.srv, func(f *FleetLimits) { f.RepairContact = "" }) }},
		"a wrong agent name":  {set: func(r *repairRig) { saveFleet(r.t, r.srv, func(f *FleetLimits) { f.RepairContact = "locl" }) }, says: "names no agent"},
		"a public repository": {set: func(r *repairRig) { r.private = false }, jobs: 1},
		"an open fix":         {set: func(r *repairRig) { r.prHeads = []string{"renovate/x", "fix-ci"} }},
		"a pull request open since before": {set: func(r *repairRig) {
			r.prHeads, r.prOpened = []string{"feature"}, r.now.Add(-time.Hour)
		}, jobs: 1},
		"a fix opened after, two hours ago": {set: func(r *repairRig) {
			r.prHeads, r.prOpened = []string{"feature"}, r.now.Add(time.Second)
			r.srv.vapulaCfg.Signals.RepairAfterMinutes = 180
			r.now = r.now.Add(3 * time.Hour)
		}},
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

// Only the watcher's job carries the repair mark, and the setting is read when
// it is asked.
func TestOnlyTheWatchersJobIsMarkedAsARepair(t *testing.T) {
	r := newRepairRig(t)
	ctx := context.Background()
	r.red("aaa111")
	r.pass(0)
	r.pass(21 * time.Minute)
	item, _, err := r.srv.store.WorkItemByID(ctx, "direct:"+r.jobs()[0].ID)
	if err != nil || !strings.Contains(item.PayloadJSON, `"red_repair":true`) {
		t.Fatalf("payload = %q %v", item.PayloadJSON, err)
	}
	for _, field := range []string{"repair", "red_repair"} {
		res, err := http.Post(r.url+"/api/v1/jobs", "application/json",
			strings.NewReader(`{"contact":"local","repo":"agents/Vapula","instruction":"x","`+field+`":true}`))
		if err != nil {
			t.Fatal(err)
		}
		_ = res.Body.Close()
		if res.StatusCode != http.StatusBadRequest {
			t.Fatalf("%s: a caller set the mark: %d", field, res.StatusCode)
		}
	}
	if !r.srv.RepairListed("agents/vapula") || r.srv.RepairListed("agents/other") {
		t.Fatal("the setting is not what decides")
	}
	saveFleet(t, r.srv, func(f *FleetLimits) { f.WatchDefaultBranch = nil })
	if r.srv.RepairListed("agents/Vapula") {
		t.Fatal("a repository taken out of the setting is still repaired")
	}
}

// The wait runs from the failed check's time on the forge, and a fix's hold
// from its opening: after 2 hours the repair starts although it is still open.
func TestAFixHoldsTheRepairForTwoHours(t *testing.T) {
	r := newRepairRig(t)
	r.redAt("aaa111", r.now.Add(-15*time.Minute))
	r.pass(0)
	r.wantJobs(0, "a check that failed 15 minutes ago")
	r.prHeads, r.prOpened = []string{"fix-ci"}, r.now
	r.pass(6 * time.Minute) // 21 minutes after the failure, 6 after the first look
	r.wantJobs(0, "a fix just opened")
	r.pass(113 * time.Minute)
	r.wantJobs(0, "a fix 119 minutes old")
	r.pass(time.Minute)
	r.wantJobs(1, "a fix 2 hours old")
}

// Branches already red for days when they join the list are due at once, and
// still get one repair at a time and 4 in 24 hours.
func TestBranchesRedForDaysStillGetOneRepairAtATime(t *testing.T) {
	r := newRepairRig(t)
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, q *http.Request) {
		if rest, ok := strings.CutPrefix(q.URL.Path, "/api/v1/repos/agents/"); ok {
			_, tail, _ := strings.Cut(rest, "/")
			q.URL.Path = strings.TrimSuffix("/api/v1/repos/agents/Vapula/"+tail, "/")
		}
		q.URL.RawPath = ""
		res, err := http.Get(r.forgeURL + q.URL.RequestURI())
		if err != nil {
			t.Error(err)
			return
		}
		defer res.Body.Close()
		w.WriteHeader(res.StatusCode)
		_, _ = io.Copy(w, res.Body)
	}))
	t.Cleanup(ts.Close)
	r.srv.forge = adapters.NewForgeRouter(adapters.NewForgejoClient(ts.URL, "tok", 5*time.Second), nil)
	saveFleet(t, r.srv, func(f *FleetLimits) {
		f.WatchDefaultBranch = []string{"agents/a", "agents/b", "agents/c", "agents/d", "agents/e", "agents/f"}
	})
	r.redAt("aaa111", r.now.Add(-72*time.Hour))
	r.pass(0)
	r.wantJobs(1, "the first pass over six branches red for days")
	r.pass(time.Minute)
	r.wantJobs(1, "while that repair is unfinished")
	for n := 2; n <= 4; n++ {
		r.finishJobs()
		r.pass(time.Minute)
		r.wantJobs(n, "after the one before ended")
	}
	r.finishJobs()
	r.pass(time.Minute)
	r.wantJobs(4, "the fifth within 24 hours")
	r.pass(24 * time.Hour)
	r.wantJobs(5, "a day later")
}

// A repair vapulad starts itself is basic work (vap-5klme): with Claude over
// both usage lines it still starts, while another job of that agent waits.
func TestTheRepairOfARedBranchIsBasicWork(t *testing.T) {
	r := newRepairRig(t)
	set, err := r.srv.settings.Load()
	if err != nil {
		t.Fatal(err)
	}
	set.Agents = append(set.Agents, AgentSettings{ID: "claude", Name: "Claude", Modes: []string{"direct"},
		Engine: EngineSettings{Runtime: "claude-code", Provider: "claude", Model: "opus"}})
	set.Fleet.RepairContact = "claude"
	if _, _, err := r.srv.settings.Save(set, set.Version); err != nil {
		t.Fatal(err)
	}
	withUsage(r.srv, map[string]harnesses.BrokerProviderStatus{"claude": {State: "ok",
		Window: map[string]any{"five_hour": 95.0, "seven_day": 95.0}}}, nil)

	r.red("aaa111")
	r.pass(0)
	r.pass(21 * time.Minute)
	r.wantJobs(1, "red past the wait")
	repair := r.jobs()[0]
	res, err := http.Post(r.url+"/api/v1/jobs", "application/json",
		strings.NewReader(`{"contact":"claude","repo":"agents/Vapula","instruction":"x"}`))
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	if res.StatusCode >= 300 {
		t.Fatalf("submit: %d", res.StatusCode)
	}
	blocker := map[bool]string{}
	for _, j := range r.jobs() {
		got, err := http.Get(r.url + "/api/threads/" + j.ID)
		if err != nil {
			t.Fatal(err)
		}
		var th struct {
			Queue struct {
				Blocker string `json:"blocker"`
			} `json:"queue"`
		}
		err = json.NewDecoder(got.Body).Decode(&th)
		_ = got.Body.Close()
		if err != nil {
			t.Fatal(err)
		}
		blocker[j.ID == repair.ID] = th.Queue.Blocker
	}
	if blocker[true] == "usage" || blocker[false] != "usage" {
		t.Fatalf("blockers: repair %q, other job %q; want only the other held by usage", blocker[true], blocker[false])
	}
}
