package store

import (
	"context"
	"database/sql"
	"fmt"
	"os"
	"path/filepath"
	"strings"

	_ "modernc.org/sqlite"
)

// Store wraps Vapula's single SQLite WAL database.
type Store struct {
	db *sql.DB
}

// Open initializes (or opens) the SQLite WAL database at path and applies SchemaSQL.
func Open(path string) (*Store, error) {
	if path != ":memory:" {
		if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
			return nil, fmt.Errorf("create db dir: %w", err)
		}
	}
	db, err := sql.Open("sqlite", path)
	if err != nil {
		return nil, fmt.Errorf("open sqlite: %w", err)
	}
	// SQLite allows one writer at a time; pooling to 1 connection prevents SQLITE_BUSY under -race.
	db.SetMaxOpenConns(1)

	for _, pragma := range []string{
		"PRAGMA journal_mode=WAL",
		"PRAGMA busy_timeout=5000",
		"PRAGMA synchronous=NORMAL",
		"PRAGMA foreign_keys=ON",
	} {
		if _, err := db.Exec(pragma); err != nil {
			_ = db.Close()
			return nil, fmt.Errorf("exec %s: %w", pragma, err)
		}
	}
	if _, err := db.Exec(SchemaSQL); err != nil {
		_ = db.Close()
		return nil, fmt.Errorf("apply schema: %w", err)
	}
	if err := addColumns(db); err != nil {
		_ = db.Close()
		return nil, fmt.Errorf("apply schema: %w", err)
	}
	return &Store{db: db}, nil
}

// addedColumns are the columns a table gained after databases were made with
// it: SchemaSQL creates only what is missing as a whole.
var addedColumns = []string{
	"vap_attempts ADD COLUMN outcome TEXT NOT NULL DEFAULT ''",
	"vap_attempts ADD COLUMN phase TEXT NOT NULL DEFAULT ''",
	"vap_attempts ADD COLUMN kept TEXT NOT NULL DEFAULT ''",
}

func addColumns(db *sql.DB) error {
	for _, c := range addedColumns {
		if _, err := db.Exec("ALTER TABLE " + c); err != nil && !strings.Contains(err.Error(), "duplicate column name") {
			return err
		}
	}
	return nil
}

// Close closes the underlying SQLite connection.
func (s *Store) Close() error {
	if s == nil || s.db == nil {
		return nil
	}
	return s.db.Close()
}

// Ping verifies database connectivity for /healthz checks.
func (s *Store) Ping(ctx context.Context) error {
	return s.db.PingContext(ctx)
}
