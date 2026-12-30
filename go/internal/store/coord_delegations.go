package store

import (
	"context"
	"crypto/rand"
	"database/sql"
	"encoding/hex"
	"errors"
	"strings"
	"time"
)

// Delegation offers (vap-ygek.8.2), ported from the retired Python store's
// coordination_delegations: a bead's holder offers it to another live
// session, which may decline it. Accepting and publishing come later.

// durably runs fn in a transaction committed with synchronous=FULL, so an
// offer's change survives a power loss.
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

// CoordDelegationTTL is how long a proposed offer stays open.
const CoordDelegationTTL = 15 * time.Minute

const (
	DelegationProposed = "proposed"
	DelegationDeclined = "declined"
	DelegationExpired  = "expired"
)

// CoordDelegation is one offer.
type CoordDelegation struct {
	ID, Repo, BeadID                                  string
	SenderPrincipal, SenderSession, SenderActor       string
	ReceiverPrincipal, ReceiverSession, ReceiverActor string
	ClientRef, Fingerprint, Reason, State             string
	CreatedAt, ExpiresAt, UpdatedAt                   time.Time
}

// Offer and transition outcomes.
const (
	DelegationCreated  = "created"
	DelegationReplayed = "replayed"
	DelegationConflict = "conflict" // clientRef used for another offer, or not proposed
	DelegationBusy     = "busy"     // the bead already has a live offer
	DelegationChanged  = "changed"
	DelegationMissing  = "missing"
)

const delegationCols = `id, repo, bead_id, sender_principal, sender_session, sender_actor,
	receiver_principal, receiver_session, receiver_actor, client_ref, fingerprint, reason, state,
	created_at, expires_at, updated_at`

type rowScanner interface{ Scan(...any) error }

func scanDelegation(r rowScanner) (*CoordDelegation, error) {
	var d CoordDelegation
	var c, e, u int64
	if err := r.Scan(&d.ID, &d.Repo, &d.BeadID, &d.SenderPrincipal, &d.SenderSession, &d.SenderActor,
		&d.ReceiverPrincipal, &d.ReceiverSession, &d.ReceiverActor, &d.ClientRef, &d.Fingerprint,
		&d.Reason, &d.State, &c, &e, &u); err != nil {
		return nil, err
	}
	d.CreatedAt, d.ExpiresAt, d.UpdatedAt = time.Unix(c, 0), time.Unix(e, 0), time.Unix(u, 0)
	return &d, nil
}

// expireDelegations marks proposed offers past their time as expired.
func expireDelegations(ctx context.Context, tx *sql.Tx, now time.Time) error {
	_, err := tx.ExecContext(ctx, `UPDATE vap_coord_delegations SET state = 'expired', updated_at = ?
		WHERE state = 'proposed' AND expires_at <= ?`, now.Unix(), now.Unix())
	return err
}

func delegationWhere(ctx context.Context, tx *sql.Tx, where string, args ...any) (*CoordDelegation, error) {
	d, err := scanDelegation(tx.QueryRowContext(ctx, `SELECT `+delegationCols+` FROM vap_coord_delegations WHERE `+where, args...))
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	return d, err
}

// CoordDelegationByRef is the principal's offer under clientRef, nil when
// there is none, with expiry applied.
func (s *Store) CoordDelegationByRef(ctx context.Context, principal, clientRef string, now time.Time) (*CoordDelegation, error) {
	var d *CoordDelegation
	err := s.durably(ctx, func(tx *sql.Tx) error {
		if err := expireDelegations(ctx, tx, now); err != nil {
			return err
		}
		var err error
		d, err = delegationWhere(ctx, tx, `sender_principal = ? AND client_ref = ?`, principal, clientRef)
		return err
	})
	return d, err
}

// CoordDelegationGet is offer id, nil when there is none, with expiry applied.
func (s *Store) CoordDelegationGet(ctx context.Context, id string, now time.Time) (*CoordDelegation, error) {
	var d *CoordDelegation
	err := s.durably(ctx, func(tx *sql.Tx) error {
		if err := expireDelegations(ctx, tx, now); err != nil {
			return err
		}
		var err error
		d, err = delegationWhere(ctx, tx, `id = ?`, id)
		return err
	})
	return d, err
}

// CoordDelegationOffer records offer d (ID, state and times are set here)
// unless its clientRef already names one (replayed when the fingerprint
// matches, else conflict) or its bead has a live offer (busy).
func (s *Store) CoordDelegationOffer(ctx context.Context, d CoordDelegation, now time.Time) (string, *CoordDelegation, error) {
	var outcome string
	var out *CoordDelegation
	err := s.durably(ctx, func(tx *sql.Tx) error {
		if err := expireDelegations(ctx, tx, now); err != nil {
			return err
		}
		old, err := delegationWhere(ctx, tx, `sender_principal = ? AND client_ref = ?`, d.SenderPrincipal, d.ClientRef)
		if err != nil {
			return err
		}
		if old != nil {
			outcome, out = DelegationConflict, old
			if old.Fingerprint == d.Fingerprint {
				outcome = DelegationReplayed
			}
			return nil
		}
		busy, err := delegationWhere(ctx, tx, `repo = ? AND bead_id = ? AND state IN ('proposed', 'accepted', 'preparing', 'committed')`, d.Repo, d.BeadID)
		if err != nil {
			return err
		}
		if busy != nil {
			outcome = DelegationBusy
			return nil
		}
		var b [12]byte
		if _, err := rand.Read(b[:]); err != nil {
			return err
		}
		d.ID = "cd-" + hex.EncodeToString(b[:])
		_, err = tx.ExecContext(ctx, `INSERT INTO vap_coord_delegations (`+delegationCols+`)
			VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'proposed', ?, ?, ?)`,
			d.ID, d.Repo, d.BeadID, d.SenderPrincipal, d.SenderSession, d.SenderActor,
			d.ReceiverPrincipal, d.ReceiverSession, d.ReceiverActor, d.ClientRef, d.Fingerprint, d.Reason,
			now.Unix(), now.Add(CoordDelegationTTL).Unix(), now.Unix())
		if err != nil {
			if strings.Contains(err.Error(), "UNIQUE") {
				outcome = DelegationBusy
				return nil
			}
			return err
		}
		outcome = DelegationCreated
		out, err = delegationWhere(ctx, tx, `id = ?`, d.ID)
		return err
	})
	if err != nil {
		return "", nil, err
	}
	return outcome, out, nil
}

// CoordDelegationTransition moves the receiver's proposed offer id to state
// (only DelegationDeclined today): changed, replayed when it is already
// there, missing when it is not the receiver's, expired, or conflict when
// it has left proposed.
func (s *Store) CoordDelegationTransition(ctx context.Context, id, receiverSession, state string, now time.Time) (string, *CoordDelegation, error) {
	if state != DelegationDeclined {
		return "", nil, errors.New("unsupported delegation transition " + state)
	}
	var outcome string
	var out *CoordDelegation
	err := s.durably(ctx, func(tx *sql.Tx) error {
		if err := expireDelegations(ctx, tx, now); err != nil {
			return err
		}
		d, err := delegationWhere(ctx, tx, `id = ?`, id)
		if err != nil {
			return err
		}
		switch {
		case d == nil || d.ReceiverSession != receiverSession:
			outcome = DelegationMissing
			return nil
		case d.State == state:
			outcome, out = DelegationReplayed, d
			return nil
		case d.State == DelegationExpired:
			outcome = DelegationExpired
			return nil
		case d.State != DelegationProposed:
			outcome, out = DelegationConflict, d
			return nil
		}
		if _, err := tx.ExecContext(ctx, `UPDATE vap_coord_delegations SET state = ?, updated_at = ? WHERE id = ? AND state = 'proposed'`,
			state, now.Unix(), id); err != nil {
			return err
		}
		outcome = DelegationChanged
		out, err = delegationWhere(ctx, tx, `id = ?`, id)
		return err
	})
	if err != nil {
		return "", nil, err
	}
	return outcome, out, nil
}
