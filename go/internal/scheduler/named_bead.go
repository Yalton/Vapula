package scheduler

import (
	"context"
	"encoding/json"
	"fmt"
	"regexp"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// A direct job may do the work of a bead in its own repository: its task
// then carries a line "bead: <id>" (Paperclip files the bead with
// create_bead, then submits the job; vap-ik6s). When the job's PR merges,
// the bead is closed, as a bead job's own bead is; a PR closed without
// merging releases it with a note. The bead is claimed for the job
// (assignee "vapula:<job id>") when the scheduler first runs it, so no one
// else takes it from bd ready meanwhile, and released when the job fails or
// stops (vap-7cnf). Bead jobs settle their bead themselves and are never
// handled here.

// namedBeadLine is the one accepted form: the whole line, nothing else on it.
var namedBeadLine = regexp.MustCompile(`(?m)^[ \t]*bead:[ \t]*([A-Za-z0-9][A-Za-z0-9._-]*)[ \t]*\r?$`)

// namedBead is the bead a direct job's task names, or "" when it names none,
// or names more than one.
func namedBead(item *store.WorkItem) string {
	if item.SourceKind != "direct" {
		return ""
	}
	var m map[string]any
	if json.Unmarshal([]byte(item.PayloadJSON), &m) != nil {
		return ""
	}
	instr, _ := m["instruction"].(string)
	return NamedBeadIn(instr)
}

// NamedBeadIn is the bead a direct job's task text names on a "bead: <id>"
// line, or "" when it names none, or names more than one.
func NamedBeadIn(instr string) string {
	id := ""
	for _, match := range namedBeadLine.FindAllStringSubmatch(instr, -1) {
		if id != "" && match[1] != id {
			return ""
		}
		id = match[1]
	}
	return id
}

// settleNamedBead closes (merged) or notes (closed unmerged) the bead a
// direct job names, in the beads database enrolled for the job's repository.
// It reports false only when the bead could not be updated and the caller
// should try again later.
func (s *Scheduler) settleNamedBead(ctx context.Context, item *store.WorkItem, merged bool, number int, url string) bool {
	id := namedBead(item)
	if id == "" || s.Beads == nil || s.BeadsDirFor == nil {
		return true
	}
	db := s.BeadsDirFor(item.Repo)
	if db == "" {
		fmt.Printf("vapulad: job %s names bead %s, but %s has no beads enrolled\n", item.ExternalID, id, item.Repo)
		return true
	}
	if r, ok := s.Beads.(adapters.BeadReader); ok {
		b, err := r.Get(ctx, db, id)
		if err != nil {
			// Not in this repository's database (or bd failed): never
			// touch a bead elsewhere.
			fmt.Printf("vapulad: job %s names bead %s, not found in %s: %v\n", item.ExternalID, id, item.Repo, err)
			return true
		}
		if strings.EqualFold(b.Status, "closed") {
			return true
		}
	}
	pr := fmt.Sprintf("PR #%d", number)
	if url != "" {
		pr += " (" + url + ")"
	}
	if merged {
		if err := s.Beads.Close(ctx, db, id, fmt.Sprintf("Merged in %s, Vapula job %s", pr, item.ExternalID)); err != nil {
			fmt.Printf("vapulad bead close failed bead=%s db=%s err=%v\n", id, db, err)
			return false
		}
		return true
	}
	if err := s.Beads.Release(ctx, db, id); err != nil {
		return false
	}
	if noter, ok := s.Beads.(adapters.BeadNoter); ok {
		if err := noter.Note(ctx, db, id, fmt.Sprintf("%s of Vapula job %s was closed without merging; the bead stays open and is released.", pr, item.ExternalID)); err != nil {
			return false
		}
	}
	return true
}

// NamedBeadAssignee is who a direct job's named bead is claimed for.
func NamedBeadAssignee(jobID string) string { return "vapula:" + jobID }

// namedBeadDB is the bead a direct job names and its repository's beads
// database, or "" for either when there is nothing to claim.
func (s *Scheduler) namedBeadDB(item *store.WorkItem) (bead, db string) {
	bead = namedBead(item)
	if bead == "" || s.Beads == nil || s.BeadsDirFor == nil {
		return "", ""
	}
	if db = s.BeadsDirFor(item.Repo); db == "" {
		fmt.Printf("vapulad: job %s names bead %s, but %s has no beads enrolled; the bead is not claimed\n", item.ExternalID, bead, item.Repo)
		return "", ""
	}
	return bead, db
}

// claimNamedBead claims the bead a direct job names before the job runs. It
// reports false when someone else holds the bead (or it was closed
// elsewhere): the job is then ended as a bead job's would be, and never runs
// the work twice. A job that names no bead, or a repository with no beads,
// always runs.
func (s *Scheduler) claimNamedBead(ctx context.Context, item *store.WorkItem, now time.Time) bool {
	bead, db := s.namedBeadDB(item)
	if bead == "" {
		return true
	}
	if r, ok := s.Beads.(adapters.BeadReader); ok {
		b, err := r.Get(ctx, db, bead)
		if err != nil {
			// Not in this repository's database: never touch a bead elsewhere.
			fmt.Printf("vapulad: job %s names bead %s, not found in %s: %v\n", item.ExternalID, bead, item.Repo, err)
			return true
		}
		if strings.EqualFold(b.Status, "closed") {
			// Claiming would reopen it; the job has nothing left to do.
			s.settleClaimConflict(ctx, item, db, bead, fmt.Errorf("bead %s is closed", bead), now)
			return false
		}
	}
	if err := s.Beads.Claim(ctx, db, bead, NamedBeadAssignee(item.ExternalID)); err != nil {
		s.settleClaimConflict(ctx, item, db, bead, err, now)
		return false
	}
	return true
}

// namedBeadEnded reports whether a direct job's run ended without landing its
// work, so the bead it claimed goes back: it failed, stopped, was blocked with
// no change, or finished some other way without a pull request. A merged job
// closes its bead instead, one whose PR waits for the owner keeps the claim
// until FollowOwnerPRs settles it, and one queued again keeps it for its next
// run.
func namedBeadEnded(o ExecutionOutcome) bool {
	switch o.FinalState {
	case store.WorkStateFailed, store.WorkStateNeedsOwner, store.WorkStateBlocked:
		return true
	case store.WorkStateDone:
		return o.Phase != "merged" && o.Phase != store.PhasePROpened
	}
	return false
}

// releaseNamedBead gives back the claim on a direct job's named bead when the
// job failed or stopped, with a note saying why; a retry claims it again.
func (s *Scheduler) releaseNamedBead(ctx context.Context, item *store.WorkItem, outcome ExecutionOutcome) {
	bead, db := s.namedBeadDB(item)
	if bead == "" {
		return
	}
	if err := s.Beads.Release(ctx, db, bead); err != nil {
		fmt.Printf("vapulad bead release failed bead=%s db=%s err=%v\n", bead, db, err)
		return
	}
	if noter, ok := s.Beads.(adapters.BeadNoter); ok {
		why := outcome.Phase
		if outcome.ErrorDetail != "" {
			why += ": " + outcome.ErrorDetail
		}
		_ = noter.Note(ctx, db, bead, fmt.Sprintf("Vapula job %s ended without merging (%s, %s); the bead is released.", item.ExternalID, outcome.FinalState, why))
	}
}
