package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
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
			"commit": map[string]any{"sha": f.head},
		})
	})
	mux.HandleFunc("/api/v1/repos/agents/Vapula/commits/", func(w http.ResponseWriter, r *http.Request) {
		f.mu.Lock()
		defer f.mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{"state": f.state, "statuses": f.statuses})
	})
	return mux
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
	srv.vapulaCfg.Signals.WatchDefaultBranch = []string{"agents/Vapula"}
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
	srv.vapulaCfg.Signals.WatchDefaultBranch = []string{"agents/Vapula"}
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
