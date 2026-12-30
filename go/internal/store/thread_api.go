package store

import (
	"context"
	"database/sql"
	"errors"
)

// The job API's view of threads (vap-ygek.10): what a bearer-token client
// named when it submitted a job, and the listing of its own jobs.

// insertThreadAPITx records th's ClientRef, BaseBranch and Handoff, when it
// has any, in the CreateThread transaction. A ReplacesThread job gives up
// its ClientRef first, so the new job takes it over.
func insertThreadAPITx(ctx context.Context, tx *sql.Tx, th Thread) error {
	if th.ClientRef == "" && th.BaseBranch == "" && !th.Handoff {
		return nil
	}
	if th.ReplacesThread != "" {
		if _, err := tx.ExecContext(ctx, `UPDATE vap_thread_api SET client_ref = '' WHERE thread_id = ? AND client = ?`,
			th.ReplacesThread, th.Client); err != nil {
			return err
		}
	}
	_, err := tx.ExecContext(ctx, `INSERT INTO vap_thread_api (thread_id, client, client_ref, base_branch, handoff) VALUES (?, ?, ?, ?, ?)`,
		th.ID, th.Client, th.ClientRef, th.BaseBranch, th.Handoff)
	return err
}

// ThreadByClientRef is the job client submitted under ref ("" for the
// owner), or nil.
func (s *Store) ThreadByClientRef(ctx context.Context, client, ref string) (*Thread, error) {
	if ref == "" {
		return nil, nil
	}
	var id string
	err := s.db.QueryRowContext(ctx, `SELECT thread_id FROM vap_thread_api WHERE client = ? AND client_ref = ?`, client, ref).Scan(&id)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	return s.GetThread(ctx, id)
}

// APIJobFilter selects the jobs GET /api/v1/jobs lists.
type APIJobFilter struct {
	// Client limits the list to one API client's jobs; All lists every
	// direct and team job (the owner's view) and ignores Client.
	Client string
	All    bool
	// Done keeps only finished jobs (true) or only queued and running ones
	// (false); nil keeps both.
	Done  *bool
	Limit int
}

// ListAPIJobs returns the direct and team jobs f selects, newest first, with
// their ClientRef, BaseBranch, Handoff and Client.
func (s *Store) ListAPIJobs(ctx context.Context, f APIJobFilter) ([]Thread, error) {
	q := `
		SELECT t.id, t.kind, t.contact, t.repo, t.title, t.instruction, t.state,
		       (SELECT ` + threadReason + ` FROM vap_threads WHERE id = t.id),
		       t.pr_number, t.pr_url, t.past_gate, t.standing_team_id, t.ticket_bead,
		       t.created_at, t.updated_at, t.version, COALESCE(c.client, ''),
		       COALESCE(a.client_ref, ''), COALESCE(a.base_branch, ''), COALESCE(a.handoff, 0)
		FROM vap_threads t
		LEFT JOIN vap_thread_clients c ON c.thread_id = t.id
		LEFT JOIN vap_thread_api a ON a.thread_id = t.id
		WHERE t.kind IN ('direct', 'team')`
	var args []any
	if !f.All {
		q += ` AND c.client = ?`
		args = append(args, f.Client)
	}
	if f.Done != nil {
		if *f.Done {
			q += ` AND t.state NOT IN ('queued', 'held', 'running')`
		} else {
			q += ` AND t.state IN ('queued', 'held', 'running')`
		}
	}
	q += ` ORDER BY t.created_at DESC, t.id DESC`
	if f.Limit > 0 {
		q += ` LIMIT ?`
		args = append(args, f.Limit)
	}
	rows, err := s.db.QueryContext(ctx, q, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := []Thread{}
	for rows.Next() {
		var th Thread
		if err := rows.Scan(&th.ID, &th.Kind, &th.Contact, &th.Repo, &th.Title, &th.Instruction,
			&th.State, &th.Reason, &th.PRNumber, &th.PRURL, &th.PastGate,
			&th.StandingTeamID, &th.TicketBead, &th.CreatedAt, &th.UpdatedAt, &th.Version, &th.Client,
			&th.ClientRef, &th.BaseBranch, &th.Handoff); err != nil {
			return nil, err
		}
		out = append(out, th)
	}
	return out, rows.Err()
}

// ActiveAgentCounts is how many work items each agent has claimed, running
// or verifying now: the count ClaimNextWorkItem holds to the agent's slots.
func (s *Store) ActiveAgentCounts(ctx context.Context) (map[string]int, error) {
	tx, err := s.db.BeginTx(ctx, &sql.TxOptions{ReadOnly: true})
	if err != nil {
		return nil, err
	}
	defer func() { _ = tx.Rollback() }()
	return activeAgentCountsTx(ctx, tx)
}
