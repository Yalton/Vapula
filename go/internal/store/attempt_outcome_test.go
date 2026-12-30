package store

import (
	"context"
	"database/sql"
	"path/filepath"
	"testing"
	"time"
)

// A database made before attempts had a typed outcome gets the columns on
// open, and an attempt's end keeps them.
func TestAnOlderDatabaseStoresTheAttemptOutcome(t *testing.T) {
	ctx := context.Background()
	path := filepath.Join(t.TempDir(), "s.db")
	old, err := sql.Open("sqlite", path)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := old.Exec(`CREATE TABLE vap_attempts (id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL,
		work_item_id TEXT NOT NULL, agent TEXT NOT NULL, runtime TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL,
		stage TEXT NOT NULL DEFAULT '', verify_command TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'running',
		detail TEXT NOT NULL DEFAULT '', started_at TEXT NOT NULL, finished_at TEXT NOT NULL DEFAULT '')`); err != nil {
		t.Fatal(err)
	}
	old.Close()
	for range 2 { // the second open finds the columns there
		st, err := Open(path)
		if err != nil {
			t.Fatal(err)
		}
		id, err := st.StartAttempt(ctx, Attempt{ThreadID: "d-1"}, time.Now())
		if err != nil {
			t.Fatal(err)
		}
		if err := st.FinishAttempt(ctx, id, AttemptEnd{Status: "queued", Outcome: "usage_limit", Phase: "usage_limit"}, time.Now()); err != nil {
			t.Fatal(err)
		}
		a, err := st.LatestAttempt(ctx, "d-1")
		if err != nil || a.Outcome != "usage_limit" || a.Phase != "usage_limit" {
			t.Fatalf("attempt %+v %v", a, err)
		}
		st.Close()
	}
}
