package scheduler

import (
	"context"
	"fmt"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/intake"
	"vapula.dev/vapula/internal/store"
)

// walkBeads is a beads database holding one fleet epic, for the walk loop.
type walkBeads struct {
	fakeBeadsSource
	wmu      sync.Mutex
	epic     adapters.SourceBead
	children []adapters.SourceBead
	epicGone string // the close reason, once closed
	notes    []string
	labels   []string
}

func (b *walkBeads) ListOpenEpics(context.Context, string) ([]adapters.SourceBead, error) {
	b.wmu.Lock()
	defer b.wmu.Unlock()
	if b.epicGone != "" || b.hasLabel("human") {
		return nil, nil
	}
	e := b.epic
	e.Labels = append([]string{"fleet"}, b.labels...)
	return []adapters.SourceBead{e}, nil
}

func (b *walkBeads) hasLabel(l string) bool {
	for _, x := range b.labels {
		if x == l {
			return true
		}
	}
	return false
}

func (b *walkBeads) ListChildren(_ context.Context, _, id string) ([]adapters.SourceBead, error) {
	b.wmu.Lock()
	defer b.wmu.Unlock()
	if id != b.epic.ID {
		return nil, nil
	}
	return append([]adapters.SourceBead(nil), b.children...), nil
}

func (b *walkBeads) Close(_ context.Context, _, id, reason string) error {
	b.wmu.Lock()
	defer b.wmu.Unlock()
	if id == b.epic.ID {
		b.epicGone = reason
	}
	return nil
}

func (b *walkBeads) Create(_ context.Context, _ string, nb adapters.NewBead) (string, error) {
	b.wmu.Lock()
	defer b.wmu.Unlock()
	id := fmt.Sprintf("%s.%d", nb.Parent, len(b.children)+1)
	b.children = append(b.children, adapters.SourceBead{ID: id, Title: nb.Title, Description: nb.Description,
		Status: "open", Parent: nb.Parent, Labels: nb.Labels, IssueType: nb.IssueType})
	return id, nil
}

func (b *walkBeads) Note(_ context.Context, _, id, text string) error {
	b.wmu.Lock()
	defer b.wmu.Unlock()
	b.notes = append(b.notes, id+": "+text)
	return nil
}

func (b *walkBeads) AddLabel(_ context.Context, _, id, label string) error {
	b.wmu.Lock()
	defer b.wmu.Unlock()
	if id == b.epic.ID {
		b.labels = append(b.labels, label)
	}
	return nil
}

func (b *walkBeads) closeChildren() {
	b.wmu.Lock()
	defer b.wmu.Unlock()
	for i := range b.children {
		b.children[i].Status = "closed"
	}
}

type walkLoop struct {
	t      *testing.T
	st     *store.Store
	beads  *walkBeads
	sched  *Scheduler
	w      intake.Watcher
	repos  []intake.EnrolledRepo
	walked []intake.WalkPayload
	next   []ExecutionOutcome
}

func newWalkLoop(t *testing.T, repo intake.EnrolledRepo) *walkLoop {
	t.Helper()
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { st.Close() })
	l := &walkLoop{t: t, st: st, repos: []intake.EnrolledRepo{repo}, beads: &walkBeads{
		epic:     adapters.SourceBead{ID: "e", Title: "Quizzes", Description: "Take a quiz.", Status: "open"},
		children: []adapters.SourceBead{{ID: "e.1", Title: "Quiz page", Status: "closed"}},
	}}
	exec := &stubWorkExecutor{fn: func(it *store.WorkItem) ExecutionOutcome {
		l.walked = append(l.walked, *itemWalk(it))
		out := l.next[0]
		l.next = l.next[1:]
		return out
	}}
	l.sched = &Scheduler{OwnerID: "v", Store: st, Beads: l.beads, Executor: exec, AgentSlots: map[string]int{"*": 1}, LeaseTTL: time.Minute}
	l.w = intake.Watcher{Beads: l.beads, Store: st, Now: time.Now}
	return l
}

// poll runs the epic-closing pass and returns how many epics it closed.
func (l *walkLoop) poll() int {
	n, errs := l.w.CloseFinishedEpics(context.Background(), l.repos)
	if len(errs) != 0 {
		l.t.Fatalf("CloseFinishedEpics: %v", errs)
	}
	return n
}

// walk runs the queued walk, which ends with out.
func (l *walkLoop) walk(out ExecutionOutcome) {
	l.t.Helper()
	l.next = append(l.next, out)
	before := len(l.walked)
	if _, err := l.sched.Tick(context.Background(), 1); err != nil {
		l.t.Fatal(err)
	}
	l.sched.Wait()
	if len(l.walked) != before+1 {
		l.t.Fatalf("no walk ran (queued items: %d walks so far)", len(l.walked))
	}
}

func walked(res intake.WalkResult) ExecutionOutcome {
	return ExecutionOutcome{FinalState: store.WorkStateDone, Phase: PhaseWalked, ErrorKind: res.Outcome, Walk: &res}
}

func bugsFound(titles ...string) ExecutionOutcome {
	res := intake.WalkResult{Outcome: intake.WalkBugs, Journeys: []intake.WalkJourney{{Name: "take a quiz", Result: "fail"}}}
	for _, t := range titles {
		res.Bugs = append(res.Bugs, intake.WalkBug{Title: t, Body: "steps for " + t})
	}
	return walked(res)
}

var walkedClean = walked(intake.WalkResult{Outcome: intake.WalkClean, Journeys: []intake.WalkJourney{{Name: "take a quiz", Result: "pass"}}})

// vap-ygek.5.5: a finished epic is walked before it closes; the bugs a walk
// finds become bug beads under the epic, the next walk runs once they have
// closed and is told what the last one found, and a clean walk closes it.
func TestAFinishedEpicIsWalkedUntilClean(t *testing.T) {
	l := newWalkLoop(t, intake.EnrolledRepo{Repo: "org/r", Database: "/db", MarkedOnly: true, DefaultAgent: "frontier"})
	if n := l.poll(); n != 0 {
		t.Fatalf("closed %d epics before any walk", n)
	}
	l.poll() // a second pass while the walk is queued enqueues nothing more
	l.walk(bugsFound("Quiz page errors", "Score is wrong"))
	if l.walked[0].Round != 1 || l.walked[0].Epic.ID != "e" || len(l.walked[0].Children) != 1 {
		t.Fatalf("walk 1 payload = %+v", l.walked[0])
	}
	if len(l.beads.children) != 3 {
		t.Fatalf("children = %+v; want the two bugs filed", l.beads.children)
	}
	bug := l.beads.children[1]
	if bug.Status != "open" || bug.IssueType != "bug" || strings.Join(bug.Labels, ",") != "bug,fleet" ||
		!strings.Contains(bug.Description, intake.WalkBugMarker("e", 1, 1)) {
		t.Fatalf("bug bead = %+v", bug)
	}
	if len(l.beads.notes) != 1 || !strings.Contains(l.beads.notes[0], "e.2") {
		t.Fatalf("epic notes = %v; want the walk with the filed bug ids", l.beads.notes)
	}
	if n := l.poll(); n != 0 {
		t.Fatal("the epic closed with its walk bugs open")
	}
	l.noWalkQueued()

	l.beads.closeChildren()
	l.poll()
	l.walk(walkedClean)
	if w := l.walked[1]; w.Round != 2 || strings.Join(w.Previous, "|") != "Quiz page errors|Score is wrong" || len(w.Children) != 3 {
		t.Fatalf("walk 2 payload = %+v; want round 2 told of both bugs", w)
	}
	if n := l.poll(); n != 1 || l.beads.epicGone == "" {
		t.Fatalf("closed %d after a clean walk", n)
	}
	items, _ := intake.WalkItems(context.Background(), l.st, "e")
	if len(items) != 2 || items[0].AgentID != "frontier" || items[1].ErrorKind != intake.WalkClean {
		t.Fatalf("walk items = %+v", items)
	}
}

func (l *walkLoop) noWalkQueued() {
	l.t.Helper()
	items, _ := intake.WalkItems(context.Background(), l.st, "e")
	for _, it := range items {
		if it.State == store.WorkStateQueued {
			l.t.Fatalf("walk %s is queued", it.ID)
		}
	}
}

// After WalkRounds walks that found bugs, the epic is labelled human and no
// further walk runs.
func TestAnEpicWhoseWalksKeepFindingBugsGoesToTheOwner(t *testing.T) {
	l := newWalkLoop(t, intake.EnrolledRepo{Repo: "org/r", Database: "/db", MarkedOnly: true})
	for round := 1; round <= intake.WalkRounds; round++ {
		l.poll()
		l.walk(bugsFound(fmt.Sprintf("Bug %d", round)))
		l.beads.closeChildren()
	}
	if strings.Join(l.beads.labels, ",") != "human" {
		t.Fatalf("labels = %v; want human", l.beads.labels)
	}
	if last := l.beads.notes[len(l.beads.notes)-1]; !strings.Contains(last, "labelled human") {
		t.Fatalf("last note = %q", last)
	}
	if n := l.poll(); n != 0 {
		t.Fatal("an epic handed to the owner closed")
	}
	l.noWalkQueued()
}

// WalkRetries walks in a row with no usable result hand the epic to the
// owner; a worker failure counts as one.
func TestWalksWithNoResultGoToTheOwner(t *testing.T) {
	l := newWalkLoop(t, intake.EnrolledRepo{Repo: "org/r", Database: "/db", MarkedOnly: true})
	l.poll()
	l.walk(walked(intake.WalkResult{Outcome: intake.WalkInvalid, Problem: "no .fleet-journeys.json was written"}))
	if len(l.beads.labels) != 0 {
		t.Fatalf("labelled %v after one invalid walk", l.beads.labels)
	}
	l.poll()
	l.walk(ExecutionOutcome{FinalState: store.WorkStateFailed, Phase: "worker_failed", ErrorDetail: "container died"})
	if strings.Join(l.beads.labels, ",") != "human" {
		t.Fatalf("labels = %v; want human after %d failed walks", l.beads.labels, intake.WalkRetries)
	}
	if !strings.Contains(l.beads.notes[1], "worker_failed: container died") {
		t.Fatalf("note = %q", l.beads.notes[1])
	}
	l.poll()
	l.noWalkQueued()
}

// A repository with "journey_walk": false closes finished epics unwalked.
func TestAnOptedOutRepositoryClosesEpicsUnwalked(t *testing.T) {
	l := newWalkLoop(t, intake.EnrolledRepo{Repo: "org/r", Database: "/db", MarkedOnly: true, NoJourneyWalk: true})
	if n := l.poll(); n != 1 {
		t.Fatalf("closed %d; want the epic closed without a walk", n)
	}
	l.noWalkQueued()
}

// Settling the same walk twice files each bug once.
func TestASettledWalkFilesItsBugsOnce(t *testing.T) {
	l := newWalkLoop(t, intake.EnrolledRepo{Repo: "org/r", Database: "/db", MarkedOnly: true})
	l.poll()
	items, _ := intake.WalkItems(context.Background(), l.st, "e")
	out := bugsFound("A", "B", "C", "D", "E", "F", "G", "H", "I", "J")
	l.sched.settleWalk(context.Background(), &items[0], out)
	l.sched.settleWalk(context.Background(), &items[0], out)
	if len(l.beads.children) != 11 {
		t.Fatalf("children = %d; want 10 bugs filed once", len(l.beads.children))
	}
}

func (b *walkBeads) unlabel() {
	b.wmu.Lock()
	defer b.wmu.Unlock()
	b.labels = nil
}

func (l *walkLoop) queuedWalk() store.WorkItem {
	l.t.Helper()
	items, _ := intake.WalkItems(context.Background(), l.st, "e")
	for _, it := range items {
		if it.State == store.WorkStateQueued {
			return it
		}
	}
	l.t.Fatalf("no walk queued among %d", len(items))
	return store.WorkItem{}
}

// A walk stopped by hand hands the epic to the owner; removing the human
// label walks it again, and so does it after the bug-round limit.
func TestTheOwnerHandsAWalkedEpicBack(t *testing.T) {
	l := newWalkLoop(t, intake.EnrolledRepo{Repo: "org/r", Database: "/db", MarkedOnly: true})
	l.poll()
	l.walk(stoppedOutcome(ExecutionOutcome{}))
	if strings.Join(l.beads.labels, ",") != "human" || !strings.Contains(l.beads.notes[0], "stopped by hand") {
		t.Fatalf("labels %v notes %v; want human after a stop", l.beads.labels, l.beads.notes)
	}
	l.poll()
	l.noWalkQueued()
	l.beads.unlabel()
	l.poll()
	if w := l.queuedWalk(); intake.ItemWalkPayload(w.PayloadJSON).Round != 1 {
		t.Fatalf("walk after the hand-back = %+v", w)
	}
	for round := 1; round <= intake.WalkRounds; round++ {
		l.walk(bugsFound(fmt.Sprintf("Bug %d", round)))
		l.beads.closeChildren()
		l.poll()
	}
	l.noWalkQueued()
	l.beads.unlabel()
	l.poll()
	if p := intake.ItemWalkPayload(l.queuedWalk().PayloadJSON); p.Round != intake.WalkRounds+1 {
		t.Fatalf("round %d after the hand-back; want %d", p.Round, intake.WalkRounds+1)
	}
	l.walk(bugsFound("Bug again"))
	if strings.Join(l.beads.labels, ",") != "human" {
		t.Fatalf("labels %v; want human again after another walk with bugs", l.beads.labels)
	}
}

// A repository whose .fleet.json could not be read waits: it may have opted
// out.
func TestAnUnreadFleetFileNeitherWalksNorCloses(t *testing.T) {
	l := newWalkLoop(t, intake.EnrolledRepo{Repo: "org/r", Database: "/db", MarkedOnly: true, FleetUnread: true})
	if n := l.poll(); n != 0 {
		t.Fatal("closed with the opt-out unknown")
	}
	l.noWalkQueued()
	if items, _ := intake.WalkItems(context.Background(), l.st, "e"); len(items) != 0 {
		t.Fatalf("walks %v", items)
	}
}

// In a shared database the epic is walked in the repository its beads ran in.
func TestASharedDatabaseEpicIsWalkedWhereItsBeadsRan(t *testing.T) {
	l := newWalkLoop(t, intake.EnrolledRepo{Repo: "org/suite", Database: "/db", MarkedOnly: true, OwnsDatabase: true})
	l.repos = append(l.repos, intake.EnrolledRepo{Repo: "org/part", Database: "/db", MarkedOnly: true, DefaultAgent: "frontier"})
	_ = l.st.EnqueueWorkItem(context.Background(), store.WorkItem{ID: "bead:org/part:e.1", SourceKind: "bead",
		Repo: "org/part", ExternalID: "e.1", EpicID: "e", State: store.WorkStateDone}, time.Now())
	l.poll()
	if w := l.queuedWalk(); w.Repo != "org/part" || w.AgentID != "frontier" {
		t.Fatalf("walk = %s on %s; want org/part on frontier", w.Repo, w.AgentID)
	}
}
