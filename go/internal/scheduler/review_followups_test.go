package scheduler

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/store"
)

// recordFollowUps is a FollowUpFiler that records what it filed; fail makes
// the next filing fail once.
type recordFollowUps struct {
	repos []string
	filed []FollowUp
	fail  bool
}

func (r *recordFollowUps) file(_ context.Context, repo string, f FollowUp) (string, error) {
	if r.fail {
		r.fail = false
		return "", errors.New("beads server down")
	}
	r.repos = append(r.repos, repo)
	r.filed = append(r.filed, f)
	return fmt.Sprintf("x-%d", len(r.filed)), nil
}

const approveWithFollowUps = `{"nonce": "NONCE", "verdict": "approve", "summary": "Right for what the checkout can hold.",
 "follow_ups": [{"title": "Sync the live inventory on the host", "description": "The repo copy lags the live file.", "hands_on": true},
                {"title": "  Track the lag check   in its own bead ", "description": "Later work."},
                {"title": "   "}]}`

// A reviewer that names work the worker cannot do (homelab-xqmw: "the task
// requires a follow-up bead") lists it as follow-ups: Vapula files each as a
// bead, links them on the PR, and the approved PR merges instead of stalling
// in repair rounds (vap-bc0j).
func TestReviewerFollowUpsBecomeBeadsAndThePRMerges(t *testing.T) {
	d := &reviewDriver{ciDriver: ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}}}, verdicts: map[string]string{"review1": approveWithFollowUps}}
	f, rf := newReviewFixture(t, "agent", d)
	rec := &recordFollowUps{}
	f.g.FileFollowUp = rec.file
	f.restart(t)
	if got := f.state(t); got.State != store.WorkStateDone || got.Phase != "merged" {
		t.Fatalf("item = %s/%s %s; want done/merged", got.State, got.Phase, got.ErrorDetail)
	}
	if p := d.runs[1].Prompt; !strings.Contains(p, `"follow_ups"`) || !strings.Contains(p, "cannot reach hosts") {
		t.Fatalf("review prompt does not explain follow-ups:\n%s", p)
	}
	if len(rec.filed) != 2 {
		t.Fatalf("filed %d follow-ups; want 2 (the empty title dropped): %+v", len(rec.filed), rec.filed)
	}
	first, second := rec.filed[0], rec.filed[1]
	if first.Title != "Sync the live inventory on the host" || !first.HandsOn || second.HandsOn || second.Title != "Track the lag check in its own bead" {
		t.Fatalf("follow-ups = %+v", rec.filed)
	}
	if !strings.Contains(first.Description, "The repo copy lags the live file.") || !strings.Contains(first.Description, "pull request #7") {
		t.Fatalf("description = %q", first.Description)
	}
	if !strings.Contains(rec.repos[0], "/") {
		t.Fatalf("repo = %q; want owner/name", rec.repos[0])
	}
	if len(rf.comments) != 1 || !strings.Contains(rf.comments[0], "bead x-1, needs hands on a host") || !strings.Contains(rf.comments[0], "bead x-2)") {
		t.Fatalf("comments = %q", rf.comments)
	}
}

// A follow-up is filed once per job, even when a second review names it
// again; one that could not be filed is tried again by the next review.
func TestFollowUpsAreFiledOnceAndRetried(t *testing.T) {
	requestWithFollowUp := `{"nonce": "NONCE", "verdict": "request_changes", "summary": "One bug.", "findings": [{"file": "work.txt", "line": 1, "problem": "x is wrong", "fix": "write y"}],
 "follow_ups": [{"title": "File the host bead", "hands_on": true}, {"title": "Second"}]}`
	approveSame := `{"nonce": "NONCE", "verdict": "approve", "summary": "ok", "follow_ups": [{"title": "File the host bead", "hands_on": true}, {"title": "Second"}]}`
	d := &reviewDriver{
		ciDriver: ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}, "revfix1": {"work.txt": "y\n"}}},
		verdicts: map[string]string{"review1": requestWithFollowUp, "review2": approveSame},
	}
	f, rf := newReviewFixture(t, "agent", d)
	rec := &recordFollowUps{fail: true} // the first filing fails
	f.g.FileFollowUp = rec.file
	f.restart(t)
	if got := f.state(t); got.State != store.WorkStateDone || got.Phase != "merged" {
		t.Fatalf("item = %s/%s %s", got.State, got.Phase, got.ErrorDetail)
	}
	var titles []string
	for _, x := range rec.filed {
		titles = append(titles, x.Title)
	}
	if strings.Join(titles, "|") != "Second|File the host bead" {
		t.Fatalf("filed %q; want Second once, then the failed one retried", titles)
	}
	if !strings.Contains(rf.comments[0], "not filed: beads server down") {
		t.Fatalf("first comment = %q", rf.comments[0])
	}
	if strings.Contains(d.runs[2].Prompt, "File the host bead") {
		t.Fatalf("repair prompt asks for a follow-up:\n%s", d.runs[2].Prompt)
	}
}

// No filer: the comment says the follow-ups were not filed, and the PR goes
// on.
func TestFollowUpsWithoutAFilerAreNamedOnThePR(t *testing.T) {
	d := &reviewDriver{ciDriver: ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}}}, verdicts: map[string]string{"review1": approveWithFollowUps}}
	f, rf := newReviewFixture(t, "agent", d)
	f.restart(t)
	if got := f.state(t); got.State != store.WorkStateDone {
		t.Fatalf("item = %s/%s", got.State, got.Phase)
	}
	if !strings.Contains(rf.comments[0], "not filed: Vapula files no beads here") {
		t.Fatalf("comment = %q", rf.comments[0])
	}
}

func TestCleanFollowUpsCapsAndTrims(t *testing.T) {
	var in []reviewFollowUp
	for i := range 8 {
		in = append(in, reviewFollowUp{Title: fmt.Sprintf(" t%d ", i)})
	}
	in = append([]reviewFollowUp{{Title: strings.Repeat("é", 300)}}, in...)
	out := cleanFollowUps(in)
	if len(out) != maxFollowUps || len([]rune(out[0].Title)) != 200 || out[1].Title != "t0" {
		t.Fatalf("out = %d %q", len(out), out[1].Title)
	}
}
