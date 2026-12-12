package scheduler

import (
	"context"
	"fmt"
	"strings"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/intake"
	"vapula.dev/vapula/internal/store"
)

// settleWalk records a finished journey walk on its epic (vap-ygek.5.5):
// each bug it found is filed as a bug bead under the epic, the walk is noted
// on the epic, and the epic is labelled human for the owner once WalkRounds
// walks have found bugs or WalkRetries walks in a row left no usable result.
// A clean walk is only noted: intake closes the epic. A walk that will run
// again (requeued) records nothing yet.
func (s *Scheduler) settleWalk(ctx context.Context, item *store.WorkItem, outcome ExecutionOutcome) {
	p := itemWalk(item)
	if p == nil || s.Beads == nil || outcome.FinalState == store.WorkStateQueued {
		return
	}
	db, epic := p.Database, p.Epic.ID
	res := intake.WalkResult{Outcome: intake.WalkInvalid, Problem: "the walker did not finish: " + oneLineDetail(outcome)}
	if outcome.Walk != nil && outcome.FinalState == store.WorkStateDone {
		res = *outcome.Walk
	}
	var filed []string
	if res.Outcome == intake.WalkBugs {
		filed = s.fileWalkBugs(ctx, db, epic, p.Round, res.Bugs)
	}
	note := intake.WalkNote(res, p.Round, filed)
	handOff := ""
	switch res.Outcome {
	case intake.WalkBugs:
		if p.Round >= intake.WalkRounds {
			handOff = fmt.Sprintf("Journey walk %d still found bugs, the last walk allowed; the epic is labelled human for the owner.", p.Round)
		}
	case intake.WalkInvalid:
		if outcome.ErrorKind == "stopped" {
			handOff = "The journey walk was stopped by hand; the epic is labelled human for the owner, and removing the label walks it again."
		} else if s.walkFailuresInARow(ctx, item) >= intake.WalkRetries {
			handOff = fmt.Sprintf("%d journey walks in a row left no usable result; the epic is labelled human for the owner.", intake.WalkRetries)
		}
	}
	if handOff != "" {
		note += "\n" + handOff
	}
	if noter, ok := s.Beads.(adapters.BeadNoter); ok {
		if err := noter.Note(ctx, db, epic, note); err != nil {
			fmt.Printf("vapulad walk note failed epic=%s db=%s err=%v\n", epic, db, err)
		}
	}
	if handOff != "" {
		if labeler, ok := s.Beads.(adapters.BeadLabeler); ok {
			if err := labeler.AddLabel(ctx, db, epic, "human"); err != nil {
				fmt.Printf("vapulad walk hand-off label failed epic=%s db=%s err=%v\n", epic, db, err)
			}
		}
	}
}

// fileWalkBugs files each bug as a bug bead under the epic and returns the
// ids, "" for one not filed. A bug whose marker is already on a child (an
// earlier settle of the same walk) is not filed again.
func (s *Scheduler) fileWalkBugs(ctx context.Context, db, epic string, round int, bugs []intake.WalkBug) []string {
	creator, ok := s.Beads.(adapters.BeadCreator)
	filed := make([]string, len(bugs))
	if !ok {
		return filed
	}
	var children []adapters.SourceBead
	if lister, ok := s.Beads.(adapters.EpicLister); ok {
		children, _ = lister.ListChildren(ctx, db, epic)
	}
	for i, b := range bugs {
		marker := intake.WalkBugMarker(epic, round, i+1)
		for _, c := range children {
			if intake.HasWalkMarker(c.Description, marker) {
				filed[i] = c.ID
			}
		}
		if filed[i] != "" {
			continue
		}
		id, err := creator.Create(ctx, db, adapters.NewBead{Title: b.Title, IssueType: "bug", Parent: epic,
			Labels: []string{"bug", "fleet"}, Description: intake.WalkBugDescription(b, epic, round, i+1)})
		if err != nil {
			fmt.Printf("vapulad walk bug not filed epic=%s db=%s err=%v\n", epic, db, err)
			continue
		}
		filed[i] = id
	}
	return filed
}

// walkFailuresInARow counts the epic's walks that left no usable result, in a
// row up to and including item.
func (s *Scheduler) walkFailuresInARow(ctx context.Context, item *store.WorkItem) int {
	all, err := intake.WalkItems(ctx, s.Store, item.EpicID)
	if err != nil {
		return 1
	}
	var earlier []store.WorkItem
	for _, it := range all {
		if it.ID != item.ID {
			earlier = append(earlier, it)
		}
	}
	_, failed := intake.WalkTally(earlier)
	return failed + 1
}

func oneLineDetail(o ExecutionOutcome) string {
	d := strings.Join(strings.Fields(o.ErrorDetail), " ")
	if len(d) > 300 {
		d = d[:300] + "…"
	}
	if d == "" {
		return o.Phase
	}
	return o.Phase + ": " + d
}
