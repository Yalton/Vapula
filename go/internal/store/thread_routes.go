package store

import (
	"context"
	"database/sql"
	"errors"
	"time"
)

// ThreadStopRoute is where a blocked job's end went instead of the owner's
// Inbox (vap-wulp, notify.StopRouteOf): Route is "agent" or "sender",
// Target the sender's name, Lacking what the job was missing, and State the
// thread state it was routed at.
type ThreadStopRoute struct {
	Route, Target, Lacking, State string
}

// SetThreadStopRoute records that threadID's end went to r.Route. Call it
// only once handing it on succeeded.
func (s *Store) SetThreadStopRoute(ctx context.Context, threadID string, r ThreadStopRoute, now time.Time) error {
	_, err := s.db.ExecContext(ctx, `
		INSERT INTO vap_thread_stop_routes (thread_id, route, target, lacking, state, routed_at) VALUES (?, ?, ?, ?, ?, ?)
		ON CONFLICT (thread_id) DO UPDATE SET route = excluded.route, target = excluded.target,
			lacking = excluded.lacking, state = excluded.state, routed_at = excluded.routed_at`,
		threadID, r.Route, r.Target, r.Lacking, r.State, now.UTC().Format(time.RFC3339))
	return err
}

// ClearThreadStopRoute forgets where threadID's last end went: its newest
// end is the owner's.
func (s *Store) ClearThreadStopRoute(ctx context.Context, threadID string) error {
	_, err := s.db.ExecContext(ctx, `DELETE FROM vap_thread_stop_routes WHERE thread_id = ?`, threadID)
	return err
}

// ThreadStopRoutes maps each routed thread to where its end went.
func (s *Store) ThreadStopRoutes(ctx context.Context) (map[string]ThreadStopRoute, error) {
	rows, err := s.db.QueryContext(ctx, `SELECT thread_id, route, target, lacking, state FROM vap_thread_stop_routes`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := map[string]ThreadStopRoute{}
	for rows.Next() {
		var id string
		var r ThreadStopRoute
		if err := rows.Scan(&id, &r.Route, &r.Target, &r.Lacking, &r.State); err != nil {
			return nil, err
		}
		out[id] = r
	}
	return out, rows.Err()
}

// ThreadStopRouteOf is where threadID's end went, or nil when it stayed
// with the owner.
func (s *Store) ThreadStopRouteOf(ctx context.Context, threadID string) (*ThreadStopRoute, error) {
	var r ThreadStopRoute
	err := s.db.QueryRowContext(ctx, `SELECT route, target, lacking, state FROM vap_thread_stop_routes WHERE thread_id = ?`, threadID).
		Scan(&r.Route, &r.Target, &r.Lacking, &r.State)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	return &r, nil
}

// StopRouteFailed is the route a blocked end records when handing it to an
// agent failed: the owner's Inbox shows it and says so (vap-wulp).
const StopRouteFailed = "failed"

// RoutedNow reports whether th is still in the state its end was routed
// at, so it stays out of the owner's Inbox. A retried thread that stops
// again in another state is the owner's until it is routed again. A failed
// hand-off is never routed: the owner has it.
func RoutedNow(r *ThreadStopRoute, th Thread) bool {
	return r != nil && r.Route != "" && r.Route != StopRouteFailed && r.State == th.State
}

// RouteFailedNow reports whether th's current end could not be handed to an
// agent, so the owner's Inbox entry says so.
func RouteFailedNow(r *ThreadStopRoute, th Thread) bool {
	return r != nil && r.Route == StopRouteFailed && r.State == th.State
}
