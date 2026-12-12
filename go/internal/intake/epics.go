package intake

import (
	"context"
	"fmt"
	"sort"
	"strings"

	"vapula.dev/vapula/internal/adapters"
)

// maxEpicReason keeps the close reason short enough for bd.
const maxEpicReason = 900

// CloseFinishedEpics closes each fleet epic whose work is all done, and returns how many it
// closed (vap-ygek.14). Nothing else closes an epic, and an open epic that blocks the next one
// holds all of that one's work, since bd ready hands out nothing under a blocked epic.
//
// A fleet epic is one a project names, or, in a marked repository, one labelled fleet,
// agent:<id> or team:<name>. It needs at least one child, and every child and deeper
// descendant must be closed: a closed child can still have open work filed under it. An epic
// labelled human or fleet:held, which the owner set to stop the fleet, stays open. Unless the
// repository opts out, a finished epic is walked first and closes after a clean walk
// (epic_walk.go). One repository's failure is reported and does not stop the others.
func (w Watcher) CloseFinishedEpics(ctx context.Context, repos []EnrolledRepo) (int, map[string]error) {
	lister, ok := w.Beads.(adapters.EpicLister)
	if !ok {
		return 0, nil
	}
	errs := map[string]error{}
	closed := 0
	groups, order := groupByDatabase(repos)
	for _, db := range order {
		named := map[string]bool{}
		marked := false
		// A shared database's epic is walked in the repository that owns
		// the database, else the first one listed.
		walkRepo := groups[db][0]
		for _, er := range groups[db] {
			if er.OwnsDatabase {
				walkRepo = er
			}
			for _, ep := range er.Epics {
				named[strings.ToLower(strings.TrimSpace(ep))] = true
			}
			marked = marked || er.MarkedOnly
		}
		epics, err := lister.ListOpenEpics(ctx, db)
		if err != nil {
			if ctx.Err() != nil {
				return closed, nil // stopping, not a failure (vap-btqy)
			}
			errs[db] = err
			continue
		}
		for _, epic := range epics {
			if hasLabel(epic.Labels, "human") || hasLabel(epic.Labels, "fleet:held") {
				continue
			}
			agent, team, fleet := beadMarks(epic.Labels)
			if !named[strings.ToLower(epic.ID)] && !(marked && (agent != "" || team || fleet)) {
				continue
			}
			children, done, err := allDone(ctx, lister, db, epic.ID, 0)
			if err != nil {
				if ctx.Err() != nil {
					return closed, nil
				}
				errs[db+" "+epic.ID] = err
				continue
			}
			if !done || len(children) == 0 {
				continue
			}
			if gate, err := w.gateEpic(ctx, groups[db], walkRepo, db, epic, children); err != nil || gate != walkClose {
				if err != nil && ctx.Err() == nil {
					errs[db+" "+epic.ID] = err
				}
				continue
			}
			if err := w.Beads.Close(ctx, db, epic.ID, epicReason(children)); err != nil {
				if ctx.Err() != nil {
					return closed, nil
				}
				errs[db+" "+epic.ID] = err
				continue
			}
			closed++
		}
	}
	return closed, errs
}

// allDone returns the bead's children and whether they and everything under them are closed.
func allDone(ctx context.Context, lister adapters.EpicLister, db, id string, depth int) ([]adapters.SourceBead, bool, error) {
	children, err := lister.ListChildren(ctx, db, id)
	if err != nil {
		return nil, false, err
	}
	for _, child := range children {
		if !strings.EqualFold(child.Status, "closed") {
			return children, false, nil
		}
		if depth >= maxMarkDepth {
			continue
		}
		if _, done, err := allDone(ctx, lister, db, child.ID, depth+1); err != nil || !done {
			return children, false, err
		}
	}
	return children, true, nil
}

func epicReason(children []adapters.SourceBead) string {
	ids := make([]string, 0, len(children))
	for _, c := range children {
		ids = append(ids, c.ID)
	}
	sort.Strings(ids)
	reason := fmt.Sprintf("All %d children closed: %s", len(ids), strings.Join(ids, ", "))
	if len(reason) > maxEpicReason {
		cut := reason[:maxEpicReason-5]
		if i := strings.LastIndex(cut, ", "); i > 0 {
			cut = cut[:i]
		}
		reason = cut + ", ..."
	}
	return reason
}
