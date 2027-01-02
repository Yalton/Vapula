package store

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
	"time"
)

const (
	WorkStateQueued     = "queued"
	WorkStateClaimed    = "claimed"
	WorkStateRunning    = "running"
	WorkStateVerifying  = "verifying"
	WorkStateHeld       = "held"
	WorkStateNeedsOwner = "needs_owner"
	WorkStateFailed     = "failed"
	WorkStateDone       = "done"
	// WorkStateBlocked ends a job whose worker changed nothing and left no
	// pull request: it is not done, so owners and supervisors can see it
	// waits on them (CIT-215). Its ErrorDetail carries the worker's answer.
	WorkStateBlocked = "blocked"
)

// WorkItem is a single unit of work scheduled by Vapula regardless of producer
// (enrolled bead, Forge issue, direct task, team piece, or EOL upkeep).
type WorkItem struct {
	ID              string
	SourceKind      string
	Repo            string
	ExternalID      string
	EpicID          string
	AgentID         string
	Tier            string
	Priority        int
	State           string
	Phase           string
	LeaseOwner      string
	LeasedUntil     int64
	Attempts        int
	InfraAttempts   int
	CandidateBranch string
	CandidateSHA    string
	PRNumber        int
	PRURL           string
	DependsOn       []string
	LockKeys        []string
	PayloadJSON     string
	ErrorKind       string
	ErrorDetail     string
	CreatedAt       int64
	UpdatedAt       int64
}

// EnqueueWorkItem inserts a new queued WorkItem or ignores if already present.
func (s *Store) EnqueueWorkItem(ctx context.Context, item WorkItem, now time.Time) error {
	_, err := s.EnqueueNewWorkItem(ctx, item, now)
	return err
}

// EnqueueNewWorkItem is EnqueueWorkItem, and reports whether the item was new:
// one already present is left as it is and reports false.
func (s *Store) EnqueueNewWorkItem(ctx context.Context, item WorkItem, now time.Time) (bool, error) {
	return insertWorkItem(ctx, s.db, item, now)
}

func insertWorkItem(ctx context.Context, db execer, item WorkItem, now time.Time) (bool, error) {
	if item.State == "" {
		item.State = WorkStateQueued
	}
	if item.PayloadJSON == "" {
		item.PayloadJSON = "{}"
	}
	depJSON, err := json.Marshal(nonNilSlice(item.DependsOn))
	if err != nil {
		return false, err
	}
	lockJSON, err := json.Marshal(nonNilSlice(item.LockKeys))
	if err != nil {
		return false, err
	}
	ts := now.Unix()
	if item.CreatedAt == 0 {
		item.CreatedAt = ts
	}
	item.UpdatedAt = ts

	res, err := db.ExecContext(ctx, `
		INSERT INTO work_items (
			id, source_kind, repo, external_id, epic_id, agent_id, tier, priority,
			state, phase, depends_on_json, lock_keys_json, payload_json, created_at, updated_at
		) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
		ON CONFLICT (source_kind, repo, external_id) DO NOTHING
	`, item.ID, item.SourceKind, item.Repo, item.ExternalID, item.EpicID, item.AgentID,
		item.Tier, item.Priority, item.State, item.Phase, string(depJSON), string(lockJSON),
		item.PayloadJSON, item.CreatedAt, item.UpdatedAt)
	if err != nil {
		return false, err
	}
	n, err := res.RowsAffected()
	return n > 0, err
}

// threadItems matches the work items of a thread; threadItemArgs fills it.
const threadItems = `(external_id = ? OR (repo = ? AND LOWER(external_id) = LOWER(?)) OR payload_json LIKE ?)`

func threadItemArgs(threadID, repo, externalID string, before ...any) []any {
	return append(before, threadID, repo, externalID, `%"thread_id":"`+threadID+`"%`)
}

// RequeueWorkItemForThread resets a failed/needs_owner/held/blocked work item matching
// threadID or (repo, externalID) back to queued so the scheduler claims it again
// under normal per-agent slot limits. Returns true if an existing item was requeued.
func (s *Store) RequeueWorkItemForThread(ctx context.Context, threadID, repo, externalID string, now time.Time) (bool, error) {
	return s.updateItems(ctx, `
		UPDATE work_items
		SET state = ?, phase = 'requeued', error_kind = '', error_detail = '',
		    attempts = 0, lease_owner = '', leased_until = 0, updated_at = ?,
		    -- a retry reruns the whole job, also after Review again
		    -- (review_again.go), with every provider to choose from again
		    payload_json = CASE WHEN json_valid(payload_json)
		                        THEN json_remove(payload_json, '$.`+ReviewOnlyKey+`', '$.`+ProviderFailuresKey+`') ELSE payload_json END
		WHERE state IN (?, ?, ?, ?) AND `+threadItems,
		threadItemArgs(threadID, repo, externalID, WorkStateQueued, now.Unix(),
			WorkStateNeedsOwner, WorkStateFailed, WorkStateHeld, WorkStateBlocked)...)
}

// ActiveExternalIDForThread is the external id of the work item running for
// threadID or (repo, externalID), or "" when none is.
func (s *Store) ActiveExternalIDForThread(ctx context.Context, threadID, repo, externalID string) (string, error) {
	var id string
	err := s.db.QueryRowContext(ctx, `
		SELECT external_id FROM work_items
		WHERE state IN (?, ?, ?) AND `+threadItems+`
		ORDER BY updated_at DESC LIMIT 1
	`, threadItemArgs(threadID, repo, externalID, WorkStateClaimed, WorkStateRunning, WorkStateVerifying)...).Scan(&id)
	if errors.Is(err, sql.ErrNoRows) {
		return "", nil
	}
	return id, err
}

// StopWorkItemsForThread records the owner's stop on the thread's items that
// are not done or failed: a running one is marked, for its job to write over,
// and any other waits for the owner. A tamper mark stays, so Release refuses.
func (s *Store) StopWorkItemsForThread(ctx context.Context, threadID, repo, externalID string, now time.Time) (bool, error) {
	return s.updateItems(ctx, `
		UPDATE work_items
		SET phase = 'stopped', error_kind = IIF(error_kind = 'tamper', error_kind, 'stopped'), error_detail = 'stopped by operator', updated_at = ?,
		    state = CASE WHEN state IN (?, ?, ?) THEN ? ELSE state END,
		    payload_json = CASE WHEN phase = 'stopped' OR NOT json_valid(payload_json) THEN payload_json
		                        ELSE json_set(payload_json, '$.stopped_from', phase) END
		WHERE state IN (?, ?, ?, ?, ?, ?, ?) AND `+threadItems,
		threadItemArgs(threadID, repo, externalID, now.Unix(), WorkStateQueued, WorkStateBlocked, WorkStateHeld, WorkStateNeedsOwner,
			WorkStateQueued, WorkStateClaimed, WorkStateRunning, WorkStateVerifying, WorkStateNeedsOwner, WorkStateBlocked, WorkStateHeld)...)
}

// ReassignWorkItemForThread moves a non-done work item matching threadID or
// (repo, externalID) to newAgentID and requeues it under normal slot limits.
func (s *Store) ReassignWorkItemForThread(ctx context.Context, threadID, repo, externalID, newAgentID string, now time.Time) (bool, error) {
	return s.updateItems(ctx, `
		UPDATE work_items
		SET agent_id = ?, state = ?, phase = 'handoff', error_kind = '', error_detail = '',
		    attempts = 0, lease_owner = '', leased_until = 0, updated_at = ?
		WHERE state IN (?, ?, ?, ?, ?) AND `+threadItems,
		threadItemArgs(threadID, repo, externalID, newAgentID, WorkStateQueued, now.Unix(),
			WorkStateNeedsOwner, WorkStateFailed, WorkStateHeld, WorkStateBlocked, WorkStateQueued)...)
}

// SetWorkItemAgent moves a work item to agentID, keeping its state and its
// count of starts: a move is not a fresh job (vap-oxa29).
func (s *Store) SetWorkItemAgent(ctx context.Context, id, agentID string, now time.Time) error {
	_, err := s.db.ExecContext(ctx, `UPDATE work_items SET agent_id = ?, updated_at = ? WHERE id = ?`,
		agentID, now.Unix(), id)
	return err
}

// ReconcileInterruptedWorkItems requeues any claimed/running work items left
// behind by ownerID from a prior daemon lifecycle and releases their locks.
func (s *Store) ReconcileInterruptedWorkItems(ctx context.Context, ownerID string, now time.Time, keep ...string) (int64, error) {
	// keep lists items whose workers are being reattached; they stay running.
	keepJSON, _ := json.Marshal(append([]string{}, keep...))
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return 0, err
	}
	defer func() { _ = tx.Rollback() }()

	if _, err := tx.ExecContext(ctx, `
		DELETE FROM resource_locks
		WHERE work_item_id IN (
			SELECT id FROM work_items
			WHERE state IN (?, ?) AND (lease_owner = ? OR lease_owner = '')
			  AND id NOT IN (SELECT value FROM json_each(?))
		)
	`, WorkStateClaimed, WorkStateRunning, ownerID, string(keepJSON)); err != nil {
		return 0, err
	}
	res, err := tx.ExecContext(ctx, `
		UPDATE work_items
		SET state = ?, phase = 'requeued', lease_owner = '', leased_until = 0, updated_at = ?
		WHERE state IN (?, ?) AND (lease_owner = ? OR lease_owner = '')
		  AND id NOT IN (SELECT value FROM json_each(?))
	`, WorkStateQueued, now.Unix(), WorkStateClaimed, WorkStateRunning, ownerID, string(keepJSON))
	if err != nil {
		return 0, err
	}
	n, _ := res.RowsAffected()
	if err := tx.Commit(); err != nil {
		return 0, err
	}
	return n, nil
}

// ClaimNextWorkItem atomically expires stale leases, checks per-agent slot limits,
// dependencies, and resource_locks, and claims the highest-priority eligible WorkItem.
func (s *Store) ClaimNextWorkItem(
	ctx context.Context,
	owner string,
	agentSlots map[string]int,
	leaseTTL time.Duration,
	now time.Time,
) (*WorkItem, bool, error) {
	return s.ClaimNextWorkItemHolding(ctx, owner, agentSlots, nil, leaseTTL, now)
}

// ClaimNextWorkItemHolding is ClaimNextWorkItem that also passes over the
// queued items holds keeps waiting for their provider's usage (vap-dqju.1).
// A passed-over item stays queued, untouched, and is claimed on a later
// tick once its agent no longer holds. Items skip names are passed over too;
// it is asked inside the claim's transaction, so it knows of every job whose
// end was committed before (vap-cb9lc).
func (s *Store) ClaimNextWorkItemHolding(
	ctx context.Context,
	owner string,
	agentSlots map[string]int,
	holds UsageHolds,
	leaseTTL time.Duration,
	now time.Time,
	skip ...func(id string) bool,
) (*WorkItem, bool, error) {
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return nil, false, err
	}
	defer func() { _ = tx.Rollback() }()

	nowUnix := now.Unix()
	if _, err := expireStaleLeasesTx(ctx, tx, nowUnix); err != nil {
		return nil, false, err
	}

	activeByAgent, err := activeAgentCountsTx(ctx, tx)
	if err != nil {
		return nil, false, err
	}
	doneSet, err := doneItemIDsTx(ctx, tx)
	if err != nil {
		return nil, false, err
	}
	heldLocks, err := activeLockKeysTx(ctx, tx, nowUnix)
	if err != nil {
		return nil, false, err
	}

	candidates, err := queuedWorkItemsTx(ctx, tx)
	if err != nil {
		return nil, false, err
	}
	gates, err := threadGatesTx(ctx, tx, holds)
	if err != nil {
		return nil, false, err
	}

	var chosen *WorkItem
	for i := range candidates {
		c := &candidates[i]
		limit, ok := agentSlots[c.AgentID]
		if !ok {
			limit, ok = agentSlots["*"]
		}
		if ok && (limit < 0 || limit > 0 && activeByAgent[c.AgentID] >= limit) {
			continue
		}
		if !allDone(c.DependsOn, doneSet) {
			continue
		}
		if anyLocked(c.LockKeys, heldLocks) {
			continue
		}
		if holds.reason(c, gates) != "" || slices.ContainsFunc(skip, func(f func(string) bool) bool { return f(c.ID) }) {
			continue
		}
		chosen = c
		break
	}
	if chosen == nil {
		if err := tx.Commit(); err != nil {
			return nil, false, err
		}
		return nil, false, nil
	}

	leaseUntil := now.Add(leaseTTL).Unix()
	_, err = tx.ExecContext(ctx, `
		UPDATE work_items
		SET state = ?, lease_owner = ?, leased_until = ?, attempts = attempts + 1, updated_at = ?,
		    -- this attempt's prompt carries every follow-up so far (vap-ygek.36)
		    payload_json = CASE WHEN json_valid(payload_json)
		                        THEN json_remove(payload_json, '$.`+followUpPending+`') ELSE payload_json END
		WHERE id = ?
	`, WorkStateClaimed, owner, leaseUntil, nowUnix, chosen.ID)
	if err != nil {
		return nil, false, err
	}
	for _, lk := range chosen.LockKeys {
		if _, err := tx.ExecContext(ctx, `
			INSERT INTO resource_locks (lock_key, work_item_id, leased_until)
			VALUES (?, ?, ?)
		`, lk, chosen.ID, leaseUntil); err != nil {
			return nil, false, fmt.Errorf("acquire lock %q: %w", lk, err)
		}
	}
	if err := tx.Commit(); err != nil {
		return nil, false, err
	}

	chosen.State = WorkStateClaimed
	chosen.LeaseOwner = owner
	chosen.LeasedUntil = leaseUntil
	chosen.Attempts++
	chosen.UpdatedAt = nowUnix
	return chosen, true, nil
}

// HeartbeatWorkItem extends the lease on an active WorkItem and all of its resource locks.
func (s *Store) HeartbeatWorkItem(ctx context.Context, id, owner string, leaseTTL time.Duration, now time.Time) error {
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback() }()

	until := now.Add(leaseTTL).Unix()
	res, err := tx.ExecContext(ctx, `
		UPDATE work_items SET leased_until = ?, updated_at = ?
		WHERE id = ? AND lease_owner = ? AND state IN (?, ?, ?)
	`, until, now.Unix(), id, owner, WorkStateClaimed, WorkStateRunning, WorkStateVerifying)
	if err != nil {
		return err
	}
	n, _ := res.RowsAffected()
	if n == 0 {
		return errors.New("work item lease not owned or inactive")
	}
	if _, err := tx.ExecContext(ctx, `
		UPDATE resource_locks SET leased_until = ? WHERE work_item_id = ?
	`, until, id); err != nil {
		return err
	}
	return tx.Commit()
}

// ends reports whether state is one an attempt ends in, other than queued.
func ends(state string) bool {
	return state == WorkStateDone || state == WorkStateBlocked || state == WorkStateFailed ||
		state == WorkStateHeld || state == WorkStateNeedsOwner
}

// followUpCanOverride reports whether an owner's message that waited for this
// end queues the job instead: a job the owner stopped or one that merged stays.
func followUpCanOverride(state, phase, errKind string) bool {
	return ends(state) && errKind != "stopped" && phase != "merged"
}

// TransitionWorkItem moves a WorkItem to newState. Any terminal or parked state
// (done, blocked, failed, held, needs_owner, queued) atomically releases all resource_locks.
//
// It returns the state it stored, which is not newState when an owner's
// message waited for the attempt's end (vap-96by2): callers act on the
// returned state, not on the one they asked for. An end or a requeue writes
// the job's thread from the stored item in the same transaction
// (writeThreadTx); nothing else writes a job's end to its thread.
func (s *Store) TransitionWorkItem(
	ctx context.Context,
	id, newState, phase, errKind, errDetail string,
	now time.Time,
) (string, error) {
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return "", err
	}
	defer func() { _ = tx.Rollback() }()

	release := newState == WorkStateQueued || ends(newState)

	if followUpCanOverride(newState, phase, errKind) {
		// The owner wrote while this attempt ran: run again with the message (vap-ygek.36).
		again, err := takeFollowUpPending(ctx, tx, id)
		if err != nil {
			return "", err
		}
		if again {
			newState, phase, errKind, errDetail = WorkStateQueued, "follow_up", "", ""
		}
	}
	if release {
		_, err = tx.ExecContext(ctx, `
			UPDATE work_items
			SET state = ?, phase = ?, lease_owner = '', leased_until = 0,
				error_kind = ?, error_detail = ?, updated_at = ?
			WHERE id = ?
		`, newState, phase, errKind, errDetail, now.Unix(), id)
		if err != nil {
			return "", err
		}
		if _, err := tx.ExecContext(ctx, `DELETE FROM resource_locks WHERE work_item_id = ?`, id); err != nil {
			return "", err
		}
	} else {
		_, err = tx.ExecContext(ctx, `
			UPDATE work_items
			SET state = ?, phase = ?, error_kind = ?, error_detail = ?, updated_at = ?
			WHERE id = ?
		`, newState, phase, errKind, errDetail, now.Unix(), id)
		if err != nil {
			return "", err
		}
	}
	if release {
		if err := writeThreadTx(ctx, tx, id); err != nil {
			return "", err
		}
	}
	if err := tx.Commit(); err != nil {
		return "", err
	}
	return newState, nil
}

// ExpireStaleLeases requeues expired claimed/running items and frees their resource locks.
func (s *Store) ExpireStaleLeases(ctx context.Context, now time.Time) (int, error) {
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return 0, err
	}
	defer func() { _ = tx.Rollback() }()
	n, err := expireStaleLeasesTx(ctx, tx, now.Unix())
	if err != nil {
		return 0, err
	}
	if err := tx.Commit(); err != nil {
		return 0, err
	}
	return n, nil
}

// ListWorkItemsByEpic returns all work items associated with epicID (e.g. team pieces).
func (s *Store) ListWorkItemsByEpic(ctx context.Context, epicID string) ([]WorkItem, error) {
	rows, err := s.db.QueryContext(ctx, `
		SELECT id, source_kind, repo, external_id, epic_id, agent_id, priority,
		       state, phase, error_kind, error_detail, depends_on_json, payload_json
		FROM work_items
		WHERE epic_id = ?
		ORDER BY created_at ASC, id ASC
	`, epicID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []WorkItem
	for rows.Next() {
		var w WorkItem
		var depsJSON string
		if err := rows.Scan(&w.ID, &w.SourceKind, &w.Repo, &w.ExternalID, &w.EpicID, &w.AgentID,
			&w.Priority, &w.State, &w.Phase, &w.ErrorKind, &w.ErrorDetail, &depsJSON, &w.PayloadJSON); err != nil {
			return nil, err
		}
		_ = json.Unmarshal([]byte(depsJSON), &w.DependsOn)
		out = append(out, w)
	}
	return out, rows.Err()
}

// WorkItemByID returns the work item with id, and whether there is one.
func (s *Store) WorkItemByID(ctx context.Context, id string) (WorkItem, bool, error) {
	var w WorkItem
	var depsJSON string
	err := s.db.QueryRowContext(ctx, `
		SELECT id, source_kind, repo, external_id, epic_id, agent_id, priority,
		       state, phase, error_kind, error_detail, depends_on_json, payload_json
		FROM work_items WHERE id = ?
	`, id).Scan(&w.ID, &w.SourceKind, &w.Repo, &w.ExternalID, &w.EpicID, &w.AgentID,
		&w.Priority, &w.State, &w.Phase, &w.ErrorKind, &w.ErrorDetail, &depsJSON, &w.PayloadJSON)
	if errors.Is(err, sql.ErrNoRows) {
		return WorkItem{}, false, nil
	}
	if err != nil {
		return WorkItem{}, false, err
	}
	_ = json.Unmarshal([]byte(depsJSON), &w.DependsOn)
	return w, true, nil
}

// ListInterruptedWorkItems returns the items a previous vapulad process
// (ownerID) was running when it stopped.
func (s *Store) ListInterruptedWorkItems(ctx context.Context, ownerID string) ([]WorkItem, error) {
	rows, err := s.db.QueryContext(ctx, `
		SELECT id, source_kind, repo, external_id, epic_id, agent_id, priority,
		       state, phase, error_kind, error_detail, depends_on_json, payload_json,
		       lease_owner, attempts, infra_attempts, pr_number, pr_url
		FROM work_items
		WHERE state IN (?, ?) AND lease_owner = ?
		ORDER BY created_at ASC, id ASC
	`, WorkStateClaimed, WorkStateRunning, ownerID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []WorkItem
	for rows.Next() {
		var w WorkItem
		var depsJSON string
		if err := rows.Scan(&w.ID, &w.SourceKind, &w.Repo, &w.ExternalID, &w.EpicID, &w.AgentID,
			&w.Priority, &w.State, &w.Phase, &w.ErrorKind, &w.ErrorDetail, &depsJSON, &w.PayloadJSON,
			&w.LeaseOwner, &w.Attempts, &w.InfraAttempts, &w.PRNumber, &w.PRURL); err != nil {
			return nil, err
		}
		_ = json.Unmarshal([]byte(depsJSON), &w.DependsOn)
		out = append(out, w)
	}
	return out, rows.Err()
}

func expireStaleLeasesTx(ctx context.Context, tx *sql.Tx, nowUnix int64) (int, error) {
	res, err := tx.ExecContext(ctx, `
		UPDATE work_items
		SET state = ?, lease_owner = '', leased_until = 0, updated_at = ?
		WHERE state IN (?, ?, ?) AND leased_until > 0 AND leased_until <= ?
	`, WorkStateQueued, nowUnix, WorkStateClaimed, WorkStateRunning, WorkStateVerifying, nowUnix)
	if err != nil {
		return 0, err
	}
	if _, err := tx.ExecContext(ctx, `DELETE FROM resource_locks WHERE leased_until <= ?`, nowUnix); err != nil {
		return 0, err
	}
	n, _ := res.RowsAffected()
	return int(n), nil
}

func activeAgentCountsTx(ctx context.Context, tx *sql.Tx) (map[string]int, error) {
	rows, err := tx.QueryContext(ctx, `
		SELECT agent_id, COUNT(*) FROM work_items
		WHERE state IN (?, ?, ?) GROUP BY agent_id
	`, WorkStateClaimed, WorkStateRunning, WorkStateVerifying)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := make(map[string]int)
	for rows.Next() {
		var agent string
		var cnt int
		if err := rows.Scan(&agent, &cnt); err != nil {
			return nil, err
		}
		out[agent] = cnt
	}
	return out, rows.Err()
}

func doneItemIDsTx(ctx context.Context, tx *sql.Tx) (map[string]bool, error) {
	rows, err := tx.QueryContext(ctx, `SELECT id FROM work_items WHERE state = ?`, WorkStateDone)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := make(map[string]bool)
	for rows.Next() {
		var id string
		if err := rows.Scan(&id); err != nil {
			return nil, err
		}
		out[id] = true
	}
	return out, rows.Err()
}

func activeLockKeysTx(ctx context.Context, tx *sql.Tx, nowUnix int64) (map[string]bool, error) {
	rows, err := tx.QueryContext(ctx, `SELECT lock_key FROM resource_locks WHERE leased_until > ?`, nowUnix)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := make(map[string]bool)
	for rows.Next() {
		var k string
		if err := rows.Scan(&k); err != nil {
			return nil, err
		}
		out[k] = true
	}
	return out, rows.Err()
}

func queuedWorkItemsTx(ctx context.Context, tx *sql.Tx) ([]WorkItem, error) {
	rows, err := tx.QueryContext(ctx, `
		SELECT id, source_kind, repo, external_id, epic_id, agent_id, tier, priority,
			state, phase, attempts, infra_attempts, depends_on_json, lock_keys_json,
			payload_json, pr_number, pr_url, created_at, updated_at
		FROM work_items
		WHERE state = ? -- a job that waits for its forge goes behind all others
		ORDER BY IIF(phase = 'forge_unavailable', updated_at, 0) ASC, priority ASC, created_at ASC, id ASC
	`, WorkStateQueued)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var items []WorkItem
	for rows.Next() {
		var it WorkItem
		var depRaw, lockRaw string
		if err := rows.Scan(&it.ID, &it.SourceKind, &it.Repo, &it.ExternalID, &it.EpicID,
			&it.AgentID, &it.Tier, &it.Priority, &it.State, &it.Phase, &it.Attempts,
			&it.InfraAttempts, &depRaw, &lockRaw, &it.PayloadJSON, &it.PRNumber, &it.PRURL, &it.CreatedAt, &it.UpdatedAt); err != nil {
			return nil, err
		}
		_ = json.Unmarshal([]byte(depRaw), &it.DependsOn)
		_ = json.Unmarshal([]byte(lockRaw), &it.LockKeys)
		items = append(items, it)
	}
	return items, rows.Err()
}

func allDone(deps []string, done map[string]bool) bool {
	for _, d := range deps {
		if !done[d] {
			return false
		}
	}
	return true
}

func anyLocked(keys []string, locked map[string]bool) bool {
	for _, k := range keys {
		if locked[k] {
			return true
		}
	}
	return false
}

func nonNilSlice(s []string) []string {
	if s == nil {
		return []string{}
	}
	return s
}

// UncountStart takes back one of item id's starts (attempts), for a run that
// ended with the job waiting for a provider.
func (s *Store) UncountStart(ctx context.Context, id string) error {
	_, err := s.db.ExecContext(ctx, `UPDATE work_items SET attempts = MAX(attempts - 1, 0) WHERE id = ?`, id)
	return err
}

// BumpAgentFailures adds one to the count of failed attempts item id has had
// on agentID, kept in its payload as agent_failures, and returns the new
// count. Moving the item to another agent keeps the counts.
func (s *Store) BumpAgentFailures(ctx context.Context, id, agentID string) (int, error) {
	path := `$.agent_failures."` + strings.ReplaceAll(agentID, `"`, "") + `"`
	if _, err := s.db.ExecContext(ctx, `
		UPDATE work_items SET payload_json = json_set(
			CASE WHEN json_valid(payload_json) THEN payload_json ELSE '{}' END,
			?, COALESCE(json_extract(CASE WHEN json_valid(payload_json) THEN payload_json ELSE '{}' END, ?), 0) + 1)
		WHERE id = ?`, path, path, id); err != nil {
		return 0, err
	}
	var n int
	err := s.db.QueryRowContext(ctx, `SELECT COALESCE(json_extract(payload_json, ?), 0) FROM work_items WHERE id = ?`, path, id).Scan(&n)
	return n, err
}

// BumpInfraAttempts adds one to an item's count of attempts that ended for an
// infrastructure reason (such as the model server staying down) and returns
// the new count. Restart requeues and code failures do not count.
func (s *Store) BumpInfraAttempts(ctx context.Context, id string) (int, error) {
	if _, err := s.db.ExecContext(ctx, `UPDATE work_items SET infra_attempts = infra_attempts + 1 WHERE id = ?`, id); err != nil {
		return 0, err
	}
	var n int
	err := s.db.QueryRowContext(ctx, `SELECT infra_attempts FROM work_items WHERE id = ?`, id).Scan(&n)
	return n, err
}

// PhasePROpened marks a finished work item whose pull request waits for the
// owner to merge it. Its source bead stays claimed until the PR is merged or
// closed (scheduler.FollowOwnerPRs).
const PhasePROpened = "pr_opened"

// SetWorkItemPR records the pull request a work item opened.
func (s *Store) SetWorkItemPR(ctx context.Context, id string, number int, url string, now time.Time) error {
	_, err := s.db.ExecContext(ctx, `UPDATE work_items SET pr_number = ?, pr_url = ?, updated_at = ? WHERE id = ?`,
		number, url, now.Unix(), id)
	return err
}

// ListAwaitingOwnerMerge returns bead and direct work items that finished
// with a pull request left for the owner to merge, and those waiting to run
// again (queued, for example by a follow-up message, or handed back as
// needs_owner, failed or held) that have a pull request: a PR merged or
// closed while they wait settles them too (vap-l19j).
func (s *Store) ListAwaitingOwnerMerge(ctx context.Context) ([]WorkItem, error) {
	rows, err := s.db.QueryContext(ctx, `
		SELECT id, source_kind, repo, external_id, state, phase, payload_json, pr_number, pr_url,
			error_kind, error_detail
		FROM work_items
		WHERE source_kind IN ('bead', 'direct')
		  AND ((state = ? AND phase = ?) OR (state IN (?, ?, ?, ?) AND pr_number > 0))
		ORDER BY updated_at ASC, id ASC
	`, WorkStateDone, PhasePROpened, WorkStateQueued, WorkStateNeedsOwner, WorkStateFailed, WorkStateHeld)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []WorkItem
	for rows.Next() {
		var w WorkItem
		if err := rows.Scan(&w.ID, &w.SourceKind, &w.Repo, &w.ExternalID, &w.State, &w.Phase,
			&w.PayloadJSON, &w.PRNumber, &w.PRURL, &w.ErrorKind, &w.ErrorDetail); err != nil {
			return nil, err
		}
		out = append(out, w)
	}
	return out, rows.Err()
}

// FinishWaitingWorkItem ends a work item, still in state from, whose pull
// request was merged or closed before it ran again: it becomes done with
// its PR left to settle (PhasePROpened), and no longer counts as an open
// job. prURL fills in a link the item lacks, and the thread is written from
// the item. It reports false when the item is no longer in state from.
func (s *Store) FinishWaitingWorkItem(ctx context.Context, id, from, prURL string, now time.Time) (bool, error) {
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return false, err
	}
	defer func() { _ = tx.Rollback() }()
	res, err := tx.ExecContext(ctx, `
		UPDATE work_items
		SET state = ?, phase = ?, error_kind = '', error_detail = '',
		    lease_owner = '', leased_until = 0, updated_at = ?,
		    pr_url = CASE WHEN pr_url = '' THEN ? ELSE pr_url END
		WHERE id = ? AND state = ?`, WorkStateDone, PhasePROpened, now.Unix(), prURL, id, from)
	if err != nil {
		return false, err
	}
	if n, err := res.RowsAffected(); err != nil || n == 0 {
		return false, err
	}
	// A claimed item may hold resource locks.
	if _, err := tx.ExecContext(ctx, `DELETE FROM resource_locks WHERE work_item_id = ?`, id); err != nil {
		return false, err
	}
	if err := writeThreadTx(ctx, tx, id); err != nil {
		return false, err
	}
	return true, tx.Commit()
}

// SlotsPaused, as an agent's slot count, starts none of its queued jobs;
// 0 means no limit.
const SlotsPaused = -1
