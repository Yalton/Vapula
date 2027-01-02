package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/scheduler"
)

// vap-5d5n: a red default branch is filed like other failures. A fake forge
// whose heads and combined statuses the test sets drives the watch; a fake
// fault database records what was filed and noted.

// fakeBranchForge serves the few Forgejo API endpoints the watch reads: the
// repository, its default branch's head and one commit's combined status.
type fakeBranchForge struct {
	mu       sync.Mutex
	head     string
	state    string
	statuses []map[string]any
	repoDown bool
	down     string // a path part that answers 500: "branches" or "commits"
	away     bool   // the down part answers 502, as a proxy does
	hits     int
}

func (f *fakeBranchForge) set(head, state string, statuses ...map[string]any) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.head, f.state, f.statuses = head, state, statuses
}

func (f *fakeBranchForge) handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/repos/agents/Vapula", func(w http.ResponseWriter, r *http.Request) {
		f.mu.Lock()
		defer f.mu.Unlock()
		f.hits++
		if f.repoDown {
			http.Error(w, `{"message":"not found"}`, http.StatusNotFound)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"full_name": "agents/Vapula", "default_branch": "master",
		})
	})
	mux.HandleFunc("/api/v1/repos/agents/Vapula/branches/", func(w http.ResponseWriter, r *http.Request) {
		f.mu.Lock()
		defer f.mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"name":   strings.TrimPrefix(r.URL.Path, "/api/v1/repos/agents/Vapula/branches/"),
			"commit": map[string]any{"id": f.head}, // Forgejo's name, not "sha"
		})
	})
	mux.HandleFunc("/api/v1/repos/agents/Vapula/commits/", func(w http.ResponseWriter, r *http.Request) {
		f.mu.Lock()
		defer f.mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{"state": f.state, "statuses": f.statuses})
	})
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		f.mu.Lock()
		down := f.down != "" && strings.Contains(r.URL.Path, "/"+f.down+"/")
		away := f.away
		f.mu.Unlock()
		if down && away {
			http.Error(w, "bad gateway", http.StatusBadGateway)
			return
		}
		if down {
			http.Error(w, `{"message":"broken"}`, http.StatusInternalServerError)
			return
		}
		mux.ServeHTTP(w, r)
	})
}

// watchBeads is a fault database that records what the watch files and notes.
type watchBeads struct {
	mu      sync.Mutex
	beads   []adapters.SourceBead
	created []adapters.NewBead
	notes   map[string][]string
	nextID  int
}

func (w *watchBeads) WithLabel(_ context.Context, _, label string, _ bool) ([]adapters.SourceBead, error) {
	w.mu.Lock()
	defer w.mu.Unlock()
	var out []adapters.SourceBead
	for _, b := range w.beads { // bd lists the not-closed beads without --all
		if b.Status == "closed" || b.Status == "deferred" {
			continue
		}
		for _, l := range b.Labels {
			if l == label {
				out = append(out, b)
				break
			}
		}
	}
	return out, nil
}

func (w *watchBeads) Create(_ context.Context, _ string, b adapters.NewBead) (string, error) {
	w.mu.Lock()
	defer w.mu.Unlock()
	w.nextID++
	id := fmt.Sprintf("vap-w%d", w.nextID)
	labels := append([]string(nil), b.Labels...)
	w.beads = append(w.beads, adapters.SourceBead{ID: id, Title: b.Title, Labels: labels, Status: "open"})
	w.created = append(w.created, b)
	return id, nil
}

func (w *watchBeads) Note(_ context.Context, _, beadID, text string) error {
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.notes == nil {
		w.notes = map[string][]string{}
	}
	w.notes[beadID] = append(w.notes[beadID], text)
	return nil
}

func (w *watchBeads) allNotes() []string {
	w.mu.Lock()
	defer w.mu.Unlock()
	var out []string
	for _, b := range w.beads {
		out = append(out, w.notes[b.ID]...)
	}
	return out
}

func (w *watchBeads) bead(i int) adapters.SourceBead {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.beads[i]
}

func status(context, state, url string) map[string]any {
	m := map[string]any{"context": context, "state": state}
	if url != "" {
		m["target_url"] = url
	}
	return m
}

// A red head files one bead with the failing checks, the head SHA and the run
// links; not-required contexts do not make it red. A new red head adds a note
// to the open bead. A green head adds "green again at <sha>" and leaves the
// bead open for whoever fixed it to close. A pending head does nothing.
func TestTheDefaultBranchWatchFilesNotesGreens(t *testing.T) {
	srv, _, _ := newTestServer(t)
	ff := &fakeBranchForge{}
	ts := httptest.NewServer(ff.handler())
	t.Cleanup(ts.Close)
	srv.forge = adapters.NewForgejoClient(ts.URL, "tok", 5*time.Second)
	fb := &watchBeads{}
	srv.faultBeads = fb
	srv.vapulaCfg.Canary.FaultDatabase = t.TempDir()
	saveFleet(t, srv, func(f *FleetLimits) { f.WatchDefaultBranch = []string{"agents/Vapula"} })
	srv.vapulaCfg.Signals.NotRequiredContexts = []string{"deploy/*"}
	ctx := context.Background()

	runLink := "https://repo.example.test/agents/Vapula/actions/runs/12/jobs/3"

	// The first red head files one bead.
	ff.set("aaa111", "failure", status("ci/go-unit", "failure", runLink), status("deploy/production", "failure", ""))
	srv.checkDefaultBranches(ctx)
	if len(fb.created) != 1 {
		t.Fatalf("created %d beads on the first red head, want 1", len(fb.created))
	}
	b := fb.created[0]
	if b.Title != "In Vapula, the checks fail on the default branch" {
		t.Fatalf("title = %q", b.Title)
	}
	if !strings.Contains(strings.Join(b.Labels, ","), "agent-fault:default_branch_red") ||
		!strings.Contains(strings.Join(b.Labels, ","), "agent-fault") {
		t.Fatalf("labels = %v", b.Labels)
	}
	for _, want := range []string{"aaa111", "ci/go-unit", runLink, "default_branch_red"} {
		if !strings.Contains(b.Description, want) {
			t.Fatalf("bead body lacks %q:\n%s", want, b.Description)
		}
	}
	if strings.Contains(b.Description, "deploy/production") {
		t.Fatalf("the not-required deploy context made the bead red:\n%s", b.Description)
	}

	// The same head again files nothing.
	srv.checkDefaultBranches(ctx)
	if len(fb.created) != 1 || len(fb.allNotes()) != 0 {
		t.Fatalf("a repeat pass filed %d beads and %d notes, want 1 and 0", len(fb.created), len(fb.allNotes()))
	}

	// A head where one required check passed and another is still pending is
	// not green: it adds no note and holds onto what was reported, so when this
	// head then fails (below) it still gets its repeat note.
	ff.set("bbb222", "pending", status("ci/lint", "success", ""), status("ci/go-unit", "pending", ""))
	srv.checkDefaultBranches(ctx)
	if len(fb.created) != 1 || len(fb.allNotes()) != 0 {
		t.Fatalf("a head with a required check pending changed things: %d beads, %q", len(fb.created), fb.allNotes())
	}

	// A new red head adds a note to the open bead (both failure and error).
	ff.set("bbb222", "failure", status("ci/go-unit", "failure", ""), status("ci/lint", "error", ""))
	srv.checkDefaultBranches(ctx)
	if len(fb.created) != 1 {
		t.Fatalf("the new red head created %d beads, want the one already filed", len(fb.created))
	}
	notes := fb.allNotes()
	if len(notes) != 1 || !strings.HasPrefix(notes[0], "Again:") || !strings.Contains(notes[0], "bbb222") {
		t.Fatalf("notes = %q, want one repeat note naming the new head", notes)
	}

	// A rerun of the same commit that goes green adds "green again at <sha>"
	// and closes nothing, even with a not-required context failing.
	ff.set("bbb222", "success", status("ci/go-unit", "success", ""), status("deploy/production", "failure", ""))
	srv.checkDefaultBranches(ctx)
	notes = fb.allNotes()
	if len(notes) != 2 || notes[1] != "green again at bbb222" {
		t.Fatalf("notes = %q, want the green note last", notes)
	}
	if got := fb.bead(0); got.Status != "open" {
		t.Fatalf("the bead's status is %q; only the agent who fixed it closes it", got.Status)
	}

	// Red again at a new head while the bead is still open adds another note.
	ff.set("ccc333", "failure", status("ci/go-unit", "failure", ""))
	srv.checkDefaultBranches(ctx)
	notes = fb.allNotes()
	if len(notes) != 3 || !strings.HasPrefix(notes[2], "Again:") || !strings.Contains(notes[2], "ccc333") {
		t.Fatalf("notes = %q, want a repeat note for ccc333", notes)
	}

	// Green again at the new head.
	ff.set("ddd444", "success", status("ci/go-unit", "success", ""))
	srv.checkDefaultBranches(ctx)
	notes = fb.allNotes()
	if len(notes) != 4 || notes[3] != "green again at ddd444" {
		t.Fatalf("notes = %q, want the second green note last", notes)
	}

	// A pending head does nothing.
	ff.set("eee555", "pending", status("ci/go-unit", "pending", ""))
	srv.checkDefaultBranches(ctx)
	if len(fb.created) != 1 || len(fb.allNotes()) != 4 {
		t.Fatalf("a pending head changed things: %d beads, %q", len(fb.created), fb.allNotes())
	}
}

// A restart wipes what the watch remembers, and vapulad deploys right when
// master's checks go green, so the first pass after a restart must still note
// on the bead filed before it. A red head nothing remembers goes through the
// title dedup for one repeat note, never a second bead.
func TestTheDefaultBranchWatchAfterARestart(t *testing.T) {
	srv, _, _ := newTestServer(t)
	ff := &fakeBranchForge{}
	ts := httptest.NewServer(ff.handler())
	t.Cleanup(ts.Close)
	srv.forge = adapters.NewForgejoClient(ts.URL, "tok", 5*time.Second)
	fb := &watchBeads{}
	srv.faultBeads = fb
	db := t.TempDir()
	srv.vapulaCfg.Canary.FaultDatabase = db
	saveFleet(t, srv, func(f *FleetLimits) { f.WatchDefaultBranch = []string{"agents/Vapula"} })
	ctx := context.Background()

	// The bead was filed before the restart; this fresh watch does not remember it.
	if _, err := fb.Create(ctx, db, adapters.NewBead{
		Title:       defaultBranchRedTitle("Vapula"),
		Description: "filed before the restart",
		Labels:      []string{"bug", "agent-fault", "agent-fault:" + defaultBranchPhase},
	}); err != nil {
		t.Fatalf("seed the open bead: %v", err)
	}

	// A green head adds the "green again" note to that open bead.
	ff.set("fff666", "success", status("ci/go-unit", "success", ""))
	srv.checkDefaultBranches(ctx)
	notes := fb.allNotes()
	if len(notes) != 1 || notes[0] != "green again at fff666" {
		t.Fatalf("notes = %q, want the green note after a restart", notes)
	}
	if len(fb.created) != 1 {
		t.Fatalf("created %d beads; the open one must not be duplicated", len(fb.created))
	}

	// Later passes at the same green head stay quiet.
	srv.checkDefaultBranches(ctx)
	if notes := fb.allNotes(); len(notes) != 1 {
		t.Fatalf("notes = %q after a repeat pass, want the one note", notes)
	}

	// Nothing is remembered for this head now, as after a restart: a red head
	// goes through the title dedup — one repeat note on the open bead, not a
	// second bead.
	ff.set("fff666", "failure", status("ci/go-unit", "failure", ""))
	srv.checkDefaultBranches(ctx)
	notes = fb.allNotes()
	if len(notes) != 2 || !strings.HasPrefix(notes[1], "Again:") || !strings.Contains(notes[1], "fff666") {
		t.Fatalf("notes = %q, want one repeat note for the red head", notes)
	}
	if len(fb.created) != 1 {
		t.Fatalf("created %d beads; the dedup should have noted on the open one", len(fb.created))
	}

	// The same red head again stays quiet.
	srv.checkDefaultBranches(ctx)
	if notes := fb.allNotes(); len(notes) != 2 {
		t.Fatalf("notes = %q after a repeat pass, want the two notes", notes)
	}
}

// Nothing is watched unless the config names it, and a forge that cannot be
// read files nothing rather than guessing.
func TestTheDefaultBranchWatchWaitsForConfigAndAWorkingForge(t *testing.T) {
	srv, _, _ := newTestServer(t)
	ff := &fakeBranchForge{}
	ts := httptest.NewServer(ff.handler())
	t.Cleanup(ts.Close)
	srv.forge = adapters.NewForgejoClient(ts.URL, "tok", 5*time.Second)
	fb := &watchBeads{}
	srv.faultBeads = fb
	srv.vapulaCfg.Canary.FaultDatabase = t.TempDir()
	ctx := context.Background()

	// No watch list: a red head is nobody's business.
	ff.set("aaa111", "failure", status("ci/go-unit", "failure", ""))
	srv.checkDefaultBranches(ctx)
	if len(fb.created) != 0 {
		t.Fatalf("created %d beads with no repository watched", len(fb.created))
	}

	// Watched, but the repository cannot be read: nothing is filed.
	saveFleet(t, srv, func(f *FleetLimits) { f.WatchDefaultBranch = []string{"agents/Vapula"} })
	ff.repoDown = true
	srv.checkDefaultBranches(ctx)
	if len(fb.created) != 0 {
		t.Fatalf("created %d beads for an unreadable repository", len(fb.created))
	}

	// A head whose only failure is a not-required context is not red.
	srv.vapulaCfg.Signals.NotRequiredContexts = []string{"deploy/*"}
	ff.repoDown = false
	ff.set("eee555", "failure", status("deploy/production", "error", ""), status("ci/go-unit", "pending", ""))
	srv.checkDefaultBranches(ctx)
	if len(fb.created) != 0 {
		t.Fatalf("created %d beads for a not-required failure alone", len(fb.created))
	}
}

// vap-fwuri: a repository that cannot be read three passes in a row gets one
// fault of its own, and a good read starts the count again.
func TestTheDefaultBranchWatchReportsAnUnreadableRepository(t *testing.T) {
	srv, _, _ := newTestServer(t)
	ff := &fakeBranchForge{}
	ts := httptest.NewServer(ff.handler())
	t.Cleanup(ts.Close)
	srv.forge = adapters.NewForgejoClient(ts.URL, "tok", 5*time.Second)
	fb := &watchBeads{}
	srv.faultBeads = fb
	srv.vapulaCfg.Canary.FaultDatabase = t.TempDir()
	saveFleet(t, srv, func(f *FleetLimits) { f.WatchDefaultBranch = []string{"agents/Vapula"} })
	ff.set("aaa111", "success", status("ci/go-unit", "success", ""))
	pass := func(down string, times, beads int) {
		t.Helper()
		ff.mu.Lock()
		ff.down = down
		ff.mu.Unlock()
		for range times {
			srv.checkDefaultBranches(context.Background())
		}
		if len(fb.created) != beads {
			t.Fatalf("after %d passes with %q down: %d beads, want %d", times, down, len(fb.created), beads)
		}
	}

	pass("branches", 2, 0)
	pass("", 1, 0) // a good read resets the count
	pass("commits", 2, 0)
	pass("branches", 1, 1)
	pass("commits", 3, 1) // filed once, with no repeat notes
	if notes := fb.allNotes(); len(notes) != 0 {
		t.Fatalf("notes = %q, want none", notes)
	}
	b := fb.created[0]
	if b.Title != "In agents/Vapula, Vapula cannot read the default branch" {
		t.Fatalf("title = %q", b.Title)
	}
	if got := faultBeadRepo(b.Description); got != "agents/Vapula" {
		t.Fatalf("faultBeadRepo = %q from:\n%s", got, b.Description)
	}
	line := faultBeadLine(adapters.SourceBead{Labels: b.Labels, Description: b.Description})
	if line != "In Vapula, Vapula cannot read the default branch, so failing checks go unseen." {
		t.Fatalf("phone line = %q", line)
	}

	// A second repository, here one the forge does not have, gets its own.
	saveFleet(t, srv, func(f *FleetLimits) { f.WatchDefaultBranch = []string{"agents/Vapula", "agents/gone"} })
	pass("", 3, 2)
	if got := fb.created[1].Title; got != "In agents/gone, Vapula cannot read the default branch" {
		t.Fatalf("title = %q", got)
	}
}

// A forge that is away for hours is one cause: one fault, not one for each
// watched repository, and a repository that stays broken afterwards still gets
// its own.
func TestAForgeThatIsAwayFilesOneFault(t *testing.T) {
	srv, _, _ := newTestServer(t)
	ff := &fakeBranchForge{}
	away := false
	base := ff.handler()
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if away {
			http.Error(w, "bad gateway", http.StatusBadGateway)
			return
		}
		// Every watched name answers as the one fake repository does.
		rest := strings.TrimPrefix(r.URL.Path, "/api/v1/repos/agents/")
		if name, tail, _ := strings.Cut(rest, "/"); name != "gone" {
			r.URL.Path = strings.TrimSuffix("/api/v1/repos/agents/Vapula/"+tail, "/")
		}
		base.ServeHTTP(w, r)
	}))
	t.Cleanup(ts.Close)
	srv.forge = adapters.NewForgejoClient(ts.URL, "tok", 5*time.Second)
	fb := &watchBeads{}
	srv.faultBeads = fb
	srv.vapulaCfg.Canary.FaultDatabase = t.TempDir()
	var repos []string
	for i := range 87 {
		repos = append(repos, fmt.Sprintf("agents/repo%d", i))
	}
	saveFleet(t, srv, func(f *FleetLimits) { f.WatchDefaultBranch = repos })
	ff.set("aaa111", "success", status("ci/go-unit", "success", ""))
	passes := func(n int) {
		for range n {
			srv.checkDefaultBranches(context.Background())
		}
	}
	passes(1)
	away = true
	passes(36) // six hours
	if len(fb.created) != 1 || len(fb.allNotes()) != 0 {
		t.Fatalf("%d beads and %d notes for one forge outage, want 1 and 0", len(fb.created), len(fb.allNotes()))
	}
	if got := fb.created[0].Title; got != "Vapula cannot read any watched repository on the forge" {
		t.Fatalf("title = %q", got)
	}
	away = false
	passes(1)
	saveFleet(t, srv, func(f *FleetLimits) { f.WatchDefaultBranch = append(repos, "agents/gone") })
	passes(3)
	if len(fb.created) != 2 || fb.created[1].Title != "In agents/gone, Vapula cannot read the default branch" {
		t.Fatalf("beads = %d, want the broken repository's own as the second", len(fb.created))
	}
}

// The repository reference, the not-required contexts and the bead's lines.
func TestTheDefaultBranchWatchParsesItsConfig(t *testing.T) {
	for _, tc := range []struct {
		ref, owner, repo string
		ok               bool
	}{
		{"agents/Vapula", "agents", "Vapula", true},
		{" agents/Vapula ", "agents", "Vapula", true},
		{"github.com/yalton/pageslop", "github.com/yalton", "pageslop", true},
		{"Vapula", "", "", false},
		{"a/b/c", "", "", false},
	} {
		owner, repo, ok := splitWatchedRepo(tc.ref)
		if ok != tc.ok || owner != tc.owner || repo != tc.repo {
			t.Fatalf("splitWatchedRepo(%q) = %q, %q, %v", tc.ref, owner, repo, ok)
		}
	}
	notRequired := []string{"deploy/*", "nightly"}
	for _, tc := range []struct {
		context string
		want    bool
	}{
		{"deploy/production", true},
		{"Deploy/Production", true},
		{"nightly", true},
		{"ci/go-unit", false},
		{"deployment", false},
		{"", false},
	} {
		if got := contextNotRequired(notRequired, tc.context); got != tc.want {
			t.Fatalf("contextNotRequired(%q) = %v, want %v", tc.context, got, tc.want)
		}
	}
	failures := []adapters.CommitStatus{
		{Context: "ci/go-unit", State: "failure", TargetURL: "https://repo.example.test/run/1"},
		{State: "error"},
	}
	lines := defaultBranchFailureLines(failures)
	if lines[0] != "ci/go-unit (failure): https://repo.example.test/run/1" || lines[1] != "check (error)" {
		t.Fatalf("lines = %q", lines)
	}
	detail := defaultBranchDetail("abc123", failures)
	if !strings.Contains(detail, "abc123") || !strings.Contains(detail, "ci/go-unit") {
		t.Fatalf("detail = %q", detail)
	}
	title := defaultBranchRedTitle("Vapula")
	if title != "In Vapula, the checks fail on the default branch" {
		t.Fatalf("title = %q", title)
	}
}

// The waiting page reads a red branch's project off its bead like a job's,
// so its line names the project.
func TestARedBranchBeadNamesItsProject(t *testing.T) {
	body := agentFaultBody(scheduler.AgentFault{Title: "x", Repo: "org/app", Phase: defaultBranchPhase, Detail: "ci / unit failed"})
	if got := faultBeadRepo(body); got != "org/app" {
		t.Fatalf("faultBeadRepo = %q from:\n%s", got, body)
	}
}

// saveFleet changes the stored Fleet limits, as a save on the Fleet page does.
func saveFleet(t *testing.T, srv *Server, change func(*FleetLimits)) {
	t.Helper()
	set, err := srv.settings.Load()
	if err != nil {
		t.Fatal(err)
	}
	change(&set.Fleet)
	if _, _, err := srv.settings.Save(set, set.Version); err != nil {
		t.Fatal(err)
	}
}

// vap-3to2k: a pass logs one line with what it looked at, and again only when
// a count or a named repository changes.
func TestTheDefaultBranchWatchSaysWhatItLookedAt(t *testing.T) {
	srv, _, _ := newTestServer(t)
	var red atomic.Value
	red.Store("failure")
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// /api/v1/repos/a/<name>[/branches/master | /commits/<name>/status]
		parts := strings.Split(strings.TrimPrefix(r.URL.Path, "/api/v1/repos/a/"), "/")
		name := parts[0]
		w.Header().Set("Content-Type", "application/json")
		switch {
		case name == "gone":
			http.Error(w, `{"message":"not found"}`, http.StatusNotFound)
		case len(parts) == 1:
			_ = json.NewEncoder(w).Encode(map[string]any{"full_name": "a/" + name, "default_branch": "master"})
		case parts[1] == "branches":
			_ = json.NewEncoder(w).Encode(map[string]any{"name": "master", "commit": map[string]any{"id": name}})
		default:
			states := map[string]string{"green": "success", "red": red.Load().(string), "pending": "pending"}
			var out []map[string]any
			if state := states[name]; state != "" {
				out = []map[string]any{status("ci", state, "")}
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"statuses": out})
		}
	}))
	t.Cleanup(ts.Close)
	srv.forge = adapters.NewForgejoClient(ts.URL, "tok", 5*time.Second)
	srv.faultBeads = &watchBeads{}
	srv.vapulaCfg.Canary.FaultDatabase = t.TempDir()
	saveFleet(t, srv, func(f *FleetLimits) {
		f.WatchDefaultBranch = []string{"a/green", "a/red", "a/pending", "a/bare", "a/gone"}
	})
	read, write, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	stderr := os.Stderr
	os.Stderr = write
	t.Cleanup(func() { os.Stderr = stderr })

	ctx := context.Background()
	srv.checkDefaultBranches(ctx)
	srv.checkDefaultBranches(ctx) // unchanged: says nothing
	red.Store("success")
	srv.checkDefaultBranches(ctx)
	os.Stderr = stderr
	_ = write.Close()
	logged, err := io.ReadAll(read)
	if err != nil {
		t.Fatal(err)
	}
	var lines []string
	for _, l := range strings.Split(string(logged), "\n") {
		if strings.Contains(l, " listed: ") {
			lines = append(lines, l)
		}
	}
	want := []string{
		"default branch watch: 5 listed: 1 green, 1 red (a/red), 1 pending, 1 without checks, 1 unread (a/gone)",
		"default branch watch: 5 listed: 2 green, 0 red, 1 pending, 1 without checks, 1 unread (a/gone)",
	}
	if !slices.Equal(lines, want) {
		t.Errorf("pass lines:\n%s\nwant:\n%s", strings.Join(lines, "\n"), strings.Join(want, "\n"))
	}
}

// Every answer the forge gives about a head's checks, through the watch: only
// a failed required check files a bead, and only a head where all of them
// passed is green again.
func TestTheDefaultBranchWatchActsOnEachAnswer(t *testing.T) {
	waiting := status("ci/b", "pending", "")
	waiting["description"] = "Waiting to run"
	running := status("ci/b", "pending", "")
	running["description"] = "Has started running"
	pass := status("ci/a", "success", "")
	for _, c := range []struct {
		name   string
		checks []map[string]any
		down   string
		beads  int
		green  bool
	}{
		{name: "passed", checks: []map[string]any{pass}, green: true},
		{name: "failed", checks: []map[string]any{pass, status("ci/b", "failure", ""), waiting}, beads: 1},
		{name: "not started", checks: []map[string]any{pass, waiting}},
		{name: "no checks"},
		{name: "still checking", checks: []map[string]any{pass, running}},
		{name: "away", checks: []map[string]any{pass}, down: "commits"},
	} {
		t.Run(c.name, func(t *testing.T) {
			srv, _, _ := newTestServer(t)
			ff := &fakeBranchForge{}
			ts := httptest.NewServer(ff.handler())
			t.Cleanup(ts.Close)
			srv.forge = adapters.NewForgejoClient(ts.URL, "tok", 5*time.Second)
			fb := &watchBeads{}
			srv.faultBeads = fb
			srv.vapulaCfg.Canary.FaultDatabase = t.TempDir()
			saveFleet(t, srv, func(f *FleetLimits) { f.WatchDefaultBranch = []string{"agents/Vapula"} })
			ff.set("aaa111", "", c.checks...)
			ff.mu.Lock()
			ff.down, ff.away = c.down, true
			ff.mu.Unlock()
			srv.checkDefaultBranches(context.Background())
			if green := srv.defaultBranch.green["agents/Vapula"] == "aaa111"; len(fb.created) != c.beads || green != c.green {
				t.Fatalf("beads = %d, green = %v; want %d, %v", len(fb.created), green, c.beads, c.green)
			}
		})
	}
}
