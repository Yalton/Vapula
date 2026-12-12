package store

import (
	"context"
	"path/filepath"
	"testing"
	"time"
)

// Mail is deleted a month after it expires, and not before (vap-ygek.9).
func TestPruneCoordMailDeletesOnlyLongExpiredMail(t *testing.T) {
	st, err := Open(filepath.Join(t.TempDir(), "vapula.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	ctx := context.Background()
	now := time.Now()
	for id, expires := range map[string]time.Time{
		"old":    now.Add(-MailRetainAfterExpiry - time.Hour),
		"recent": now.Add(-MailRetainAfterExpiry + time.Hour),
		"live":   now.Add(time.Hour),
	} {
		if _, err := st.SendCoordMail(ctx, CoordMail{ID: id, RecipientKey: "cs-x", Body: id,
			CreatedAt: expires.Add(-24 * time.Hour).Unix(), ExpiresAt: expires.Unix()}); err != nil {
			t.Fatal(err)
		}
	}
	n, err := st.PruneCoordMail(ctx, now)
	if err != nil || n != 1 {
		t.Fatalf("pruned %d, %v; want 1", n, err)
	}
	var left []string
	rows, _ := st.db.QueryContext(ctx, `SELECT id FROM vap_coord_mail ORDER BY id`)
	for rows.Next() {
		var id string
		_ = rows.Scan(&id)
		left = append(left, id)
	}
	_ = rows.Close()
	if len(left) != 2 || left[0] != "live" || left[1] != "recent" {
		t.Fatalf("left %v; want [live recent]", left)
	}
}
