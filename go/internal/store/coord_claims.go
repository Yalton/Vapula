package store

import (
	"context"
	"crypto/rand"
	"database/sql"
	"encoding/hex"
	"errors"
	"fmt"
	"time"
)

// The shared-Beads claim ledger (vap-ygek.8.1), ported from the retired
// Python store's coordination_claims.

// CoordClaim is one claim a principal asked for under its clientRef.
type CoordClaim struct {
	PrincipalID, ClientRef, Repo, SessionID, Actor string
	// State is CoordClaimPending, CoordClaimClaimed or CoordClaimEmpty.
	State        string
	BeadID       string
	DatabaseName string
	RequestToken string
}

const (
	CoordClaimPending = "pending"
	CoordClaimClaimed = "claimed"
	CoordClaimEmpty   = "empty"
)

// CoordClaimDecision is what the ledger says about a claim request.
type CoordClaimDecision string

const (
	// ClaimEligible: no row for the clientRef and none pending; a new claim
	// may be reserved.
	ClaimEligible CoordClaimDecision = "eligible"
	// ClaimCreated: CoordClaimBegin reserved a new pending row.
	ClaimCreated CoordClaimDecision = "created"
	// ClaimReplayed: the clientRef already names a claim in this repo by
	// this actor (returned as prior).
	ClaimReplayed CoordClaimDecision = "replayed"
	// ClaimConflict: the clientRef names a claim in another repo or by
	// another actor.
	ClaimConflict CoordClaimDecision = "conflict"
	// ClaimPendingOther: another of the principal's claims is pending.
	ClaimPendingOther CoordClaimDecision = "pending"
)

func coordClaimDecision(ctx context.Context, q interface {
	QueryRowContext(context.Context, string, ...any) *sql.Row
}, principal, clientRef, repo, actor string) (CoordClaimDecision, *CoordClaim, error) {
	var c CoordClaim
	err := q.QueryRowContext(ctx, `SELECT principal_id, client_ref, repo, session_id, actor, state, bead_id, database_name, request_token
		FROM vap_coord_claims WHERE principal_id = ? AND client_ref = ?`, principal, clientRef).
		Scan(&c.PrincipalID, &c.ClientRef, &c.Repo, &c.SessionID, &c.Actor, &c.State, &c.BeadID, &c.DatabaseName, &c.RequestToken)
	switch {
	case err == nil:
		if c.Repo == repo && c.Actor == actor {
			return ClaimReplayed, &c, nil
		}
		return ClaimConflict, &c, nil
	case !errors.Is(err, sql.ErrNoRows):
		return "", nil, err
	}
	var one int
	err = q.QueryRowContext(ctx, `SELECT 1 FROM vap_coord_claims WHERE principal_id = ? AND state = 'pending'`, principal).Scan(&one)
	switch {
	case err == nil:
		return ClaimPendingOther, nil, nil
	case errors.Is(err, sql.ErrNoRows):
		return ClaimEligible, nil, nil
	default:
		return "", nil, err
	}
}

// CoordClaimInspect reads what the ledger says about clientRef without
// reserving anything.
func (s *Store) CoordClaimInspect(ctx context.Context, principal, clientRef, repo, actor string) (CoordClaimDecision, *CoordClaim, error) {
	return coordClaimDecision(ctx, s.db, principal, clientRef, repo, actor)
}

// durably runs fn in a transaction committed with synchronous=FULL, so a
// reservation survives a power loss before bd is called.
func (s *Store) durably(ctx context.Context, fn func(*sql.Tx) error) error {
	conn, err := s.db.Conn(ctx)
	if err != nil {
		return err
	}
	defer conn.Close()
	if _, err := conn.ExecContext(ctx, "PRAGMA synchronous=FULL"); err != nil {
		return err
	}
	defer func() { _, _ = conn.ExecContext(context.WithoutCancel(ctx), "PRAGMA synchronous=NORMAL") }()
	tx, err := conn.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	if err := fn(tx); err != nil {
		_ = tx.Rollback()
		return err
	}
	return tx.Commit()
}

// CoordClaimBegin reserves a pending claim with a fresh request token, or
// says why not (replayed, conflict, another pending). A pending row is never
// retried by the server: bd may already have claimed.
func (s *Store) CoordClaimBegin(ctx context.Context, c CoordClaim, now time.Time) (CoordClaimDecision, *CoordClaim, error) {
	var decision CoordClaimDecision
	var prior *CoordClaim
	err := s.durably(ctx, func(tx *sql.Tx) error {
		d, p, err := coordClaimDecision(ctx, tx, c.PrincipalID, c.ClientRef, c.Repo, c.Actor)
		if err != nil {
			return err
		}
		decision, prior = d, p
		if d != ClaimEligible {
			return nil
		}
		var raw [16]byte
		if _, err := rand.Read(raw[:]); err != nil {
			return err
		}
		token := hex.EncodeToString(raw[:])
		_, err = tx.ExecContext(ctx, `INSERT INTO vap_coord_claims (principal_id, client_ref, repo, session_id, actor, state, database_name, request_token, created_at, updated_at)
			VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)`,
			c.PrincipalID, c.ClientRef, c.Repo, c.SessionID, c.Actor, c.DatabaseName, token, now.Unix(), now.Unix())
		if err != nil {
			return err
		}
		decision = ClaimCreated
		res := c
		res.State, res.RequestToken = CoordClaimPending, token
		prior = &res
		return nil
	})
	if err != nil {
		return "", nil, err
	}
	return decision, prior, nil
}

// CoordClaimFinish records a pending claim's outcome: CoordClaimClaimed
// with beadID, or CoordClaimEmpty. Recording the same outcome again is a
// no-op; any other change to the row is an error.
func (s *Store) CoordClaimFinish(ctx context.Context, principal, clientRef, state, beadID string, now time.Time) error {
	if state != CoordClaimClaimed && state != CoordClaimEmpty {
		return fmt.Errorf("claim outcome %q", state)
	}
	return s.durably(ctx, func(tx *sql.Tx) error {
		res, err := tx.ExecContext(ctx, `UPDATE vap_coord_claims SET state = ?, bead_id = ?, updated_at = ?
			WHERE principal_id = ? AND client_ref = ? AND state = 'pending'`, state, beadID, now.Unix(), principal, clientRef)
		if err != nil {
			return err
		}
		if n, _ := res.RowsAffected(); n == 1 {
			return nil
		}
		var gotState, gotBead string
		err = tx.QueryRowContext(ctx, `SELECT state, bead_id FROM vap_coord_claims WHERE principal_id = ? AND client_ref = ?`, principal, clientRef).Scan(&gotState, &gotBead)
		if err != nil || gotState != state || gotBead != beadID {
			return errors.New("claim reservation changed before its result was recorded")
		}
		return nil
	})
}
