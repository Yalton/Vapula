package scheduler

import (
	"context"
	"encoding/json"
	"fmt"
	"regexp"
	"strings"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// A direct job may do the work of a bead in its own repository: its task
// then carries a line "bead: <id>" (Paperclip files the bead with
// create_bead, then submits the job; vap-ik6s). When the job's PR merges,
// the bead is closed, as a bead job's own bead is; a PR closed without
// merging leaves it open with a note. Bead jobs settle their bead themselves
// and are never handled here.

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
	if noter, ok := s.Beads.(adapters.BeadNoter); ok {
		if err := noter.Note(ctx, db, id, fmt.Sprintf("%s of Vapula job %s was closed without merging; the bead stays open.", pr, item.ExternalID)); err != nil {
			return false
		}
	}
	return true
}
