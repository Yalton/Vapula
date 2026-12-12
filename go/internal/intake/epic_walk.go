package intake

import (
	"context"
	"fmt"
	"sort"
	"strconv"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// The journey walk gate on closing an epic (vap-ygek.5.5). When every child
// of a fleet epic has closed, the epic is walked (a "walk" work item, run by
// the scheduler's stage_walk.go) before it closes. The scheduler files the
// bugs a walk finds as children of the epic, so the epic is not finished
// again until they close, and then the next walk runs. A repository opts out
// with .fleet.json "journey_walk": false.

// walkGate says what to do with a finished epic.
type walkGate int

const (
	walkClose walkGate = iota // walked clean (or not walked): close it
	walkWait                  // a walk is queued or running, or the owner has it
	walkStart                 // enqueue the next walk
)

// WalkItems are the epic's walk work items, oldest first.
func WalkItems(ctx context.Context, st *store.Store, epicID string) ([]store.WorkItem, error) {
	all, err := st.ListWorkItemsByEpic(ctx, epicID)
	if err != nil {
		return nil, err
	}
	var out []store.WorkItem
	for _, it := range all {
		if it.SourceKind == SourceKindWalk {
			out = append(out, it)
		}
	}
	sort.Slice(out, func(i, j int) bool { return walkNumber(out[i].ID) < walkNumber(out[j].ID) })
	return out, nil
}

// walkNumber is n in a walk item id "walk:<repo>:<epic>:<n>".
func walkNumber(id string) int {
	n, _ := strconv.Atoi(id[strings.LastIndex(id, ":")+1:])
	return n
}

// walkEnded reports whether a walk item has stopped for good.
func walkEnded(it store.WorkItem) bool {
	switch it.State {
	case store.WorkStateDone, store.WorkStateFailed, store.WorkStateNeedsOwner, store.WorkStateHeld:
		return true
	}
	return false
}

// WalkFailed reports whether a walk item ended without a usable result: a
// walk that judged invalid, or one that stopped some other way.
func WalkFailed(it store.WorkItem) bool {
	if it.State == store.WorkStateDone {
		return it.ErrorKind == WalkInvalid
	}
	return walkEnded(it)
}

// WalkTally counts an epic's walks: bugRounds walks found bugs, and the last
// failed walks in a row left no usable result.
func WalkTally(items []store.WorkItem) (bugRounds, failed int) {
	for _, it := range items {
		switch {
		case it.State == store.WorkStateDone && it.ErrorKind == WalkBugs:
			bugRounds++
			failed = 0
		case WalkFailed(it):
			failed++
		default:
			failed = 0
		}
	}
	return bugRounds, failed
}

// walkGateFor decides from the epic's walks. The limits (WalkRounds,
// WalkRetries) are not checked here: the scheduler labels the epic human when
// one is reached, which keeps it out of CloseFinishedEpics, and an owner who
// removes the label gives it another walk.
func walkGateFor(items []store.WorkItem) walkGate {
	if len(items) == 0 {
		return walkStart
	}
	for _, it := range items {
		if !walkEnded(it) {
			return walkWait
		}
	}
	last := items[len(items)-1]
	if last.State == store.WorkStateDone && last.ErrorKind == WalkClean {
		return walkClose
	}
	return walkStart
}

// gateEpic decides a finished epic's walk, enqueueing the next one if due.
// group is the repositories sharing db; the walk runs in the one most of the
// epic's beads ran in, else in walkRepo.
func (w Watcher) gateEpic(ctx context.Context, group []EnrolledRepo, walkRepo EnrolledRepo, db string, epic adapters.SourceBead, children []adapters.SourceBead) (walkGate, error) {
	if w.Store == nil {
		return walkClose, nil
	}
	all, err := w.Store.ListWorkItemsByEpic(ctx, epic.ID)
	if err != nil {
		return walkWait, err
	}
	er := epicRepo(group, walkRepo, all)
	if er.FleetUnread {
		return walkWait, nil // journey_walk unknown this poll
	}
	if er.NoJourneyWalk {
		return walkClose, nil
	}
	items, err := WalkItems(ctx, w.Store, epic.ID)
	if err != nil {
		return walkWait, err
	}
	gate := walkGateFor(items)
	if gate != walkStart {
		return gate, nil
	}
	bugRounds, _ := WalkTally(items)
	p := WalkPayload{Database: db, Round: bugRounds + 1,
		Epic: WalkBead{ID: epic.ID, Title: epic.Title, Description: epic.Description}}
	prevMarker := fmt.Sprintf("fleet-walk:%s:%d:", epic.ID, bugRounds)
	for _, c := range children {
		p.Children = append(p.Children, WalkBead{ID: c.ID, Title: c.Title, Description: c.Description})
		if bugRounds > 0 && hasMarkerLine(c.Description, prevMarker, true) {
			p.Previous = append(p.Previous, c.Title)
		}
	}
	payload, err := WalkItemPayload(p)
	if err != nil {
		return walkWait, err
	}
	agent := er.DefaultAgent
	if agent == "" {
		agent = "local"
	}
	n := len(items) + 1
	now := time.Now()
	if w.Now != nil {
		now = w.Now()
	}
	_, err = w.Store.EnqueueNewWorkItem(ctx, store.WorkItem{
		ID: fmt.Sprintf("walk:%s:%s:%d", er.Repo, epic.ID, n), SourceKind: SourceKindWalk, Repo: er.Repo,
		ExternalID: fmt.Sprintf("%s-walk-%d", epic.ID, n), EpicID: epic.ID, AgentID: agent, PayloadJSON: payload,
	}, now)
	return walkStart, err
}

// HasWalkMarker reports whether a bead description carries marker
// (WalkBugMarker) on a line of its own.
func HasWalkMarker(description, marker string) bool {
	return hasMarkerLine(description, marker, false)
}

func hasMarkerLine(description, marker string, prefix bool) bool {
	for _, line := range strings.Split(description, "\n") {
		line = strings.TrimSpace(line)
		if line == marker || (prefix && strings.HasPrefix(line, marker)) {
			return true
		}
	}
	return false
}

// epicRepo is the repository of group that ran most of the epic's beads
// (items), else fallback.
func epicRepo(group []EnrolledRepo, fallback EnrolledRepo, items []store.WorkItem) EnrolledRepo {
	runs := map[string]int{}
	for _, it := range items {
		if it.SourceKind == "bead" {
			runs[it.Repo]++
		}
	}
	best, most := fallback, 0
	for _, er := range group {
		if n := runs[er.Repo]; n > most {
			best, most = er, n
		}
	}
	return best
}
