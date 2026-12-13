package store

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"slices"
	"strings"
)

// SafeForLocal reports whether item's job may run on the local model when
// no frontier provider has usage (vap-vvgh): not a size:l bead, not a large
// job (large: its thread is counted against the large-job budget), and not a
// bead that has already moved up its ladder because a lower agent failed it,
// and not a frontier review of a held PR.
// Its PR is then held for a frontier or owner review (scheduler
// local_hold.go).
func SafeForLocal(item *WorkItem, large bool) bool {
	if large {
		return false
	}
	var p struct {
		Labels []string `json:"labels"`
		Ladder []string `json:"ladder"`
		Large  bool     `json:"large"`
		Review string   `json:"frontier_review"`
	}
	_ = json.Unmarshal([]byte(item.PayloadJSON), &p)
	// A frontier review of a held PR is the frontier's job by definition.
	if p.Large || p.Review != "" {
		return false
	}
	for _, l := range p.Labels {
		if strings.EqualFold(strings.TrimSpace(l), "size:l") {
			return false
		}
	}
	return slices.Index(p.Ladder, item.AgentID) <= 0
}

// IsLargeJob reports whether threadID was counted as a large job.
func (s *Store) IsLargeJob(ctx context.Context, threadID string) (bool, error) {
	if threadID == "" {
		return false, nil
	}
	var one int
	err := s.db.QueryRowContext(ctx, `SELECT 1 FROM vap_large_jobs WHERE thread_id = ?`, threadID).Scan(&one)
	if errors.Is(err, sql.ErrNoRows) {
		return false, nil
	}
	return err == nil, err
}

// WorkItemSafeForLocal is SafeForLocal with the item's large-job record read.
func (s *Store) WorkItemSafeForLocal(ctx context.Context, item *WorkItem) bool {
	large, err := s.IsLargeJob(ctx, workItemThreadID(item))
	return err == nil && SafeForLocal(item, large)
}
