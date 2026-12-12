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

// An agent uploads the pictures for its questions to the owner first, then names them in
// the batch (docs/coordination-api.md, Owner approvals); the Inbox shows them (vap-dqju.9).
const (
	// ApprovalImageGrace is how long an uploaded picture waits for a batch to name it.
	ApprovalImageGrace = 24 * time.Hour
	// MaxLooseApprovalImages is how many such pictures one agent may hold.
	MaxLooseApprovalImages = 40
	// MaxApprovalImageAlt is the longest alt text of a picture.
	MaxApprovalImageAlt = 300
)

// ApprovalImage is a picture a question carries, as the Inbox lists it.
type ApprovalImage struct {
	ID  string `json:"id"`
	Alt string `json:"alt"`
}

// ErrApprovalImage is a picture upload or reference the asking agent must correct.
var ErrApprovalImage = errors.New("approval image")

// AddApprovalImage holds one already checked PNG until a batch from the same principal names
// it, and returns its id. Pictures no batch named within ApprovalImageGrace are dropped first.
func (s *Store) AddApprovalImage(ctx context.Context, principalID string, png []byte, alt string, now time.Time) (string, error) {
	if len([]rune(alt)) > MaxApprovalImageAlt {
		return "", fmt.Errorf("%w: alt text must be at most %d characters", ErrApprovalImage, MaxApprovalImageAlt)
	}
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return "", err
	}
	defer func() { _ = tx.Rollback() }()
	if _, err := tx.ExecContext(ctx, `DELETE FROM vap_approval_images WHERE item_id IS NULL AND created_at < ?`,
		now.Add(-ApprovalImageGrace).Unix()); err != nil {
		return "", err
	}
	var loose int
	if err := tx.QueryRowContext(ctx, `SELECT COUNT(*) FROM vap_approval_images WHERE principal_id = ? AND item_id IS NULL`,
		principalID).Scan(&loose); err != nil {
		return "", err
	}
	if loose >= MaxLooseApprovalImages {
		return "", fmt.Errorf("%w: too many uploaded images are not yet attached to a question", ErrApprovalImage)
	}
	b := make([]byte, 12)
	_, _ = rand.Read(b)
	id := "am-" + hex.EncodeToString(b)
	if _, err := tx.ExecContext(ctx, `INSERT INTO vap_approval_images (id, principal_id, alt, png, created_at) VALUES (?, ?, ?, ?, ?)`,
		id, principalID, alt, png, now.Unix()); err != nil {
		return "", err
	}
	return id, tx.Commit()
}

// attachApprovalImages gives a question the pictures it names, in order. Each must be one the
// same principal uploaded and no question has taken yet.
func attachApprovalImages(ctx context.Context, tx *sql.Tx, principalID, itemID string, ids []string) error {
	for place, id := range ids {
		res, err := tx.ExecContext(ctx, `UPDATE vap_approval_images SET item_id = ?, position = ?
			WHERE id = ? AND principal_id = ? AND item_id IS NULL`, itemID, place, id, principalID)
		if err != nil {
			return err
		}
		if n, _ := res.RowsAffected(); n == 0 {
			return fmt.Errorf("%w: image %s is unknown or already used", ErrApprovalImage, id)
		}
	}
	return nil
}

// approvalItemImages lists the pictures of a question in order.
func (s *Store) approvalItemImages(ctx context.Context, itemID string) ([]ApprovalImage, error) {
	rows, err := s.db.QueryContext(ctx, `SELECT id, alt FROM vap_approval_images WHERE item_id = ? ORDER BY position`, itemID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := []ApprovalImage{}
	for rows.Next() {
		var im ApprovalImage
		if err := rows.Scan(&im.ID, &im.Alt); err != nil {
			return nil, err
		}
		out = append(out, im)
	}
	return out, rows.Err()
}

// ApprovalImagePNG is the picture a question carries; ok is false for an unknown id or one no
// question has taken, which only its uploader could have seen.
func (s *Store) ApprovalImagePNG(ctx context.Context, id string) ([]byte, bool, error) {
	var png []byte
	err := s.db.QueryRowContext(ctx, `SELECT png FROM vap_approval_images WHERE id = ? AND item_id IS NOT NULL`, id).Scan(&png)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, false, nil
	}
	return png, err == nil, err
}
