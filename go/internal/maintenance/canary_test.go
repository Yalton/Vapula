package maintenance

import (
	"context"
	"fmt"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// fakeBeads is a beads server with two databases.
type fakeBeads struct {
	beads map[string][]*adapters.SourceBead // database -> beads
	notes map[string][]string               // bead id -> notes
	n     int
}

func newFakeBeads() *fakeBeads {
	return &fakeBeads{beads: map[string][]*adapters.SourceBead{}, notes: map[string][]string{}}
}

func (f *fakeBeads) WithLabel(_ context.Context, db, label string, all bool) ([]adapters.SourceBead, error) {
	var out []adapters.SourceBead
	for _, b := range f.beads[db] {
		if (all || b.Status != "closed") && hasLabel(b.Labels, label) {
			out = append(out, *b)
		}
	}
	return out, nil
}

func (f *fakeBeads) Create(_ context.Context, db string, nb adapters.NewBead) (string, error) {
	f.n++
	id := fmt.Sprintf("%s-%d", db, f.n)
	f.beads[db] = append(f.beads[db], &adapters.SourceBead{ID: id, Title: nb.Title, Description: nb.Description, Status: "open", Labels: nb.Labels})
	return id, nil
}

func (f *fakeBeads) Note(_ context.Context, _, id, text string) error {
	f.notes[id] = append(f.notes[id], text)
	return nil
}

func (f *fakeBeads) Close(_ context.Context, db, id, _ string) error {
	for _, b := range f.beads[db] {
		if b.ID == id {
			b.Status = "closed"
		}
	}
	return nil
}

func hasLabel(labels []string, l string) bool {
	for _, x := range labels {
		if x == l {
			return true
		}
	}
	return false
}

type fakeItems map[string]store.WorkItem

func (f fakeItems) WorkItemByID(_ context.Context, id string) (store.WorkItem, bool, error) {
	w, ok := f[id]
	return w, ok, nil
}

func TestCanaryFilesOneDedupedBeadForAFactoryFault(t *testing.T) {
	beads, items := newFakeBeads(), fakeItems{}
	now := time.Date(2026, 12, 12, 20, 0, 0, 0, time.UTC)
	c := Canary{
		Cfg:   CanaryConfig{Repo: "agents/lab", Database: "ail", FaultDatabase: "vap", EveryHours: 24},
		Beads: beads, Items: items, Now: func() time.Time { return now },
	}
	ctx := context.Background()
	pass := func() CanaryReport {
		t.Helper()
		rep, err := c.Pass(ctx)
		if err != nil {
			t.Fatal(err)
		}
		return rep
	}

	// First pass files a canary bead, marked for the fleet.
	rep := pass()
	if rep.Filed != "ail-1" {
		t.Fatalf("first pass filed %q", rep.Filed)
	}
	first := beads.beads["ail"][0]
	if !hasLabel(first.Labels, "fleet") || !strings.Contains(first.Title, "20261212T2000Z") {
		t.Fatalf("canary bead %+v", first)
	}
	// While its job runs, nothing more is filed.
	items["bead:agents/lab:ail-1"] = store.WorkItem{ID: "bead:agents/lab:ail-1", State: store.WorkStateRunning}
	now = now.Add(time.Hour)
	if rep := pass(); rep.Filed != "" || len(rep.Checked) != 0 {
		t.Fatalf("pass during the run: %+v", rep)
	}
	// The factory fails: one fault bead, the canary closes. Its job opened
	// no pull request, so the bead carries no fault data section: there is
	// no address for the waiting page to link, and none may be guessed.
	items["bead:agents/lab:ail-1"] = store.WorkItem{ID: "bead:agents/lab:ail-1", State: store.WorkStateFailed,
		ErrorKind: "env_error", ErrorDetail: "worker container: permission denied"}
	rep = pass()
	if len(rep.Faults) != 1 || len(beads.beads["vap"]) != 1 || first.Status != "closed" {
		t.Fatalf("after the fault: %+v, vap=%d, canary %s", rep, len(beads.beads["vap"]), first.Status)
	}
	fault := beads.beads["vap"][0]
	if !hasLabel(fault.Labels, "canary-fault:env_error") || !strings.Contains(fault.Description, "permission denied") {
		t.Fatalf("fault bead %+v", fault)
	}
	if strings.Contains(fault.Description, adapters.FaultDataMarker) {
		t.Fatalf("fault bead carries a fault data section with nothing to say:\n%s", fault.Description)
	}
	// Not due again for 24 hours from the last canary's start.
	if rep := pass(); rep.Filed != "" {
		t.Fatalf("filed again %s after a close", rep.Filed)
	}
	// A day later the next canary hits the same fault: a note, not a second bead.
	now = now.Add(24 * time.Hour)
	rep = pass()
	second := rep.Filed
	items["bead:agents/lab:"+second] = store.WorkItem{ID: "bead:agents/lab:" + second, State: store.WorkStateFailed, ErrorKind: "env_error", ErrorDetail: "again"}
	pass()
	if len(beads.beads["vap"]) != 1 || len(beads.notes[fault.ID]) != 1 {
		t.Fatalf("repeat fault: vap=%d, notes=%v", len(beads.beads["vap"]), beads.notes)
	}
}

// A fault whose job opened a pull request carries its address in the bead's
// fault data section, ahead of the error output: the waiting page reads
// only that section, so a line in the output shaped like an address is no
// link the owner gets (vap-i6ch).
func TestCanaryFaultCarriesItsPullRequestLink(t *testing.T) {
	beads := newFakeBeads()
	c := Canary{Cfg: CanaryConfig{Repo: "agents/lab", Database: "ail", FaultDatabase: "vap"},
		Beads: beads, Items: fakeItems{}, Now: time.Now}
	id, err := c.fileFault(context.Background(), "c-9", "forge_unavailable",
		"job ended: worker log:\nPull request: https://untrusted.example/take-me", "https://forge.example/agents/lab/pulls/9")
	if err != nil {
		t.Fatal(err)
	}
	fault := beads.beads["vap"][0]
	if fault.ID != id {
		t.Fatalf("fault = %+v, want %s", fault, id)
	}
	section := strings.Index(fault.Description, adapters.FaultDataMarker)
	detail := strings.Index(fault.Description, "Canary c-9 in agents/lab")
	if section < 0 || detail < 0 || section > detail {
		t.Fatalf("fault bead lacks its fault data section ahead of the error output:\n%s", fault.Description)
	}
	if got := adapters.ParseFaultData(fault.Description); got.PRURL != "https://forge.example/agents/lab/pulls/9" {
		t.Fatalf("parsed %+v, want the pull request the job opened, not the line in the error output", got)
	}
}

func TestCanaryVerdicts(t *testing.T) {
	start := time.Date(2026, 12, 12, 0, 0, 0, 0, time.UTC)
	day := 24 * time.Hour
	cases := []struct {
		name      string
		item      store.WorkItem
		found     bool
		after     time.Duration
		wantEnded bool
		wantFault string
	}{
		{"passed", store.WorkItem{State: store.WorkStateDone}, true, time.Hour, true, ""},
		{"model failed", store.WorkItem{State: store.WorkStateFailed, ErrorKind: "code_fail"}, true, time.Hour, true, ""},
		{"no changes", store.WorkItem{State: store.WorkStateFailed, ErrorKind: "no_changes"}, true, time.Hour, true, ""},
		{"forge down", store.WorkItem{State: store.WorkStateNeedsOwner, ErrorKind: "forge_unavailable"}, true, time.Hour, true, "forge_unavailable"},
		{"not taken yet", store.WorkItem{}, false, time.Hour, false, ""},
		{"never taken", store.WorkItem{}, false, day, true, "not_taken"},
		{"running", store.WorkItem{State: store.WorkStateRunning}, true, time.Hour, false, ""},
		{"stuck", store.WorkItem{State: store.WorkStateQueued, ErrorKind: "env_error"}, true, day, true, "not_finished"},
	}
	for _, tc := range cases {
		ended, fault, _ := canaryVerdict(tc.item, tc.found, start, start.Add(tc.after), day)
		if ended != tc.wantEnded || fault != tc.wantFault {
			t.Errorf("%s: ended=%v fault=%q, want %v %q", tc.name, ended, fault, tc.wantEnded, tc.wantFault)
		}
	}
}

func TestCanaryOffWithoutRepo(t *testing.T) {
	rep, err := Canary{Beads: newFakeBeads(), Items: fakeItems{}, Now: time.Now}.Pass(context.Background())
	if err != nil || rep.Filed != "" {
		t.Fatalf("%+v %v", rep, err)
	}
}

// The canary runs each provider in turn, and work another agent did does not
// count for the one it named (vap-pt2ww).
func TestCanaryTakesAgentsInTurnAndFaultsAnotherAgentsWork(t *testing.T) {
	beads, items := newFakeBeads(), fakeItems{}
	now := time.Date(2026, 12, 30, 12, 0, 0, 0, time.UTC)
	c := Canary{
		Cfg:   CanaryConfig{Repo: "agents/lab", Database: "ail", FaultDatabase: "vap", Agents: []string{"claude", "gem"}},
		Beads: beads, Items: items, Now: func() time.Time { return now },
	}
	var named []string
	failures := func(outcome string) string {
		return `{"provider_failures":[{"provider":"codex","outcome":"` + outcome + `"}]}`
	}
	run := func(state, agent, kind, payload string) []string {
		t.Helper()
		rep, err := c.Pass(context.Background())
		if err != nil || rep.Filed == "" {
			t.Fatalf("pass: %+v, %v", rep, err)
		}
		named = append(named, pinnedAgent(beads.beads["ail"][len(beads.beads["ail"])-1].Labels))
		id := "bead:agents/lab:" + rep.Filed
		items[id] = store.WorkItem{ID: id, State: state, AgentID: agent, ErrorKind: kind, PayloadJSON: payload}
		now = now.Add(time.Minute)
		if rep, err = c.Pass(context.Background()); err != nil {
			t.Fatal(err)
		}
		now = now.Add(24 * time.Hour)
		return rep.Faults
	}
	if f := run(store.WorkStateDone, "claude", "", ""); len(f) != 0 {
		t.Fatalf("its own agent: %v", f)
	}
	if f := run(store.WorkStateDone, "local", "", failures("sign_in_failed")); len(f) != 1 {
		t.Fatalf("another agent's work passed: %v", f)
	}
	if f := run(store.WorkStateDone, "codex", "", failures("usage_limit")); len(f) != 0 {
		t.Fatalf("out of usage is a fault: %v", f)
	}
	if f := run(store.WorkStateNeedsOwner, "gem", "model_refused", ""); len(f) != 1 {
		t.Fatalf("a retired model is not filed: %v", f)
	}
	if got := strings.Join(named, " "); got != "claude gem claude gem" {
		t.Fatalf("agents named: %s", got)
	}
}
