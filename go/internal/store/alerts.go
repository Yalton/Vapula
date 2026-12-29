package store

import (
	"context"
	"database/sql"
	"regexp"
	"strings"
	"time"
)

// Owner alerts: short controller problems the Settings page lists, such as a workspace disk
// filling up (vap-gu45). A repeat of a listed alert raises its count and last-seen time
// instead of stacking copies, as the Python controller did.
const (
	maxAlerts    = 20
	maxAlertText = 240
)

// Alert is one listed alert. Time is when it was last seen and First when it first was.
type Alert struct {
	Text   string `json:"text"`
	Time   string `json:"time"`
	First  string `json:"first"`
	Count  int    `json:"count"`
	Repo   string `json:"-"`
	Thread string `json:"-"` // the job's thread, when the alert is about one
}

var (
	alertURL        = regexp.MustCompile(`(?i)https?://\S+`)
	alertCredential = regexp.MustCompile(`(?i)\b(?:key|token|secret|authorization|password)\s*[:=]\s*\S+`)
)

// CleanDetailText cleans a longer fault detail as CleanAlertText does, but
// keeps up to limit runes, and when it must cut, keeps the start and the end:
// a failure's cause is in the last lines of its output, after the command.
func CleanDetailText(message string, limit int) string {
	text := strings.Join(strings.Fields(message), " ")
	text = alertURL.ReplaceAllString(text, "[redacted endpoint]")
	text = alertCredential.ReplaceAllString(text, "[redacted credential]")
	r := []rune(text)
	if limit <= 0 || len(r) <= limit {
		return text
	}
	head := limit / 4
	tail := limit - head - 3
	return string(r[:head]) + " … " + string(r[len(r)-tail:])
}

// CleanAlertText keeps an alert to one short line with no endpoint or credential in it.
func CleanAlertText(message string) string {
	text := strings.Join(strings.Fields(message), " ")
	text = alertURL.ReplaceAllString(text, "[redacted endpoint]")
	text = alertCredential.ReplaceAllString(text, "[redacted credential]")
	if r := []rune(text); len(r) > maxAlertText {
		text = string(r[:maxAlertText])
	}
	return text
}

// RecordAlert lists an alert for the owner, or counts a repeat of one already listed. Only
// the newest maxAlerts are kept.
func (s *Store) RecordAlert(ctx context.Context, message string, now time.Time) error {
	return s.RecordJobAlert(ctx, message, "", "", now)
}

// RecordJobAlert is RecordAlert for an alert about one job: repo and
// thread name it, so the alerts panel can open the job (vap-wmv6). A
// repeat counts only against the same job's alert.
func (s *Store) RecordJobAlert(ctx context.Context, message, repo, thread string, now time.Time) error {
	text := CleanAlertText(message)
	if text == "" {
		return nil
	}
	at := now.UTC().Format(time.RFC3339)
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback() }()
	res, err := tx.ExecContext(ctx, `UPDATE vap_alerts SET last_at = ?, count = count + 1 WHERE text = ? AND thread_id = ? AND dismissed = 0`, at, text, thread)
	if err != nil {
		return err
	}
	if n, _ := res.RowsAffected(); n == 0 {
		if _, err := tx.ExecContext(ctx, `INSERT INTO vap_alerts (text, first_at, last_at, repo, thread_id) VALUES (?, ?, ?, ?, ?)`, text, at, at, repo, thread); err != nil {
			return err
		}
	}
	if _, err := tx.ExecContext(ctx, `DELETE FROM vap_alerts WHERE id NOT IN
		(SELECT id FROM vap_alerts ORDER BY last_at DESC, id DESC LIMIT ?)`, maxAlerts); err != nil {
		return err
	}
	return tx.Commit()
}

// RecordKeyedAlert lists an alert whose reading changes, such as a disk's
// fill level: the open alert whose text starts with key takes the new text
// and counts the repeat, so each new reading does not add a row (vap-2123).
// The message must start with key.
func (s *Store) RecordKeyedAlert(ctx context.Context, key, message string, now time.Time) error {
	text := CleanAlertText(message)
	key = CleanAlertText(key)
	if text == "" || key == "" || !strings.HasPrefix(text, key) {
		return s.RecordAlert(ctx, message, now)
	}
	at := now.UTC().Format(time.RFC3339)
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback() }()
	var id int64
	err = tx.QueryRowContext(ctx, `SELECT id FROM vap_alerts WHERE substr(text, 1, ?) = ? AND thread_id = '' AND dismissed = 0
		ORDER BY last_at DESC, id DESC LIMIT 1`, len([]rune(key)), key).Scan(&id)
	switch {
	case err == sql.ErrNoRows:
		if _, err := tx.ExecContext(ctx, `INSERT INTO vap_alerts (text, first_at, last_at, repo, thread_id) VALUES (?, ?, ?, '', '')`, text, at, at); err != nil {
			return err
		}
	case err != nil:
		return err
	default:
		if _, err := tx.ExecContext(ctx, `UPDATE vap_alerts SET text = ?, last_at = ?, count = count + 1 WHERE id = ?`, text, at, id); err != nil {
			return err
		}
		if _, err := tx.ExecContext(ctx, `DELETE FROM vap_alerts WHERE substr(text, 1, ?) = ? AND thread_id = '' AND dismissed = 0 AND id <> ?`, len([]rune(key)), key, id); err != nil {
			return err
		}
	}
	if _, err := tx.ExecContext(ctx, `DELETE FROM vap_alerts WHERE id NOT IN
		(SELECT id FROM vap_alerts ORDER BY last_at DESC, id DESC LIMIT ?)`, maxAlerts); err != nil {
		return err
	}
	return tx.Commit()
}

// ListAlerts lists the alerts not dismissed, newest first.
func (s *Store) ListAlerts(ctx context.Context) ([]Alert, error) {
	rows, err := s.db.QueryContext(ctx, `SELECT text, last_at, first_at, count, repo, thread_id FROM vap_alerts
		WHERE dismissed = 0 ORDER BY last_at DESC, id DESC`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := []Alert{}
	for rows.Next() {
		var a Alert
		if err := rows.Scan(&a.Text, &a.Time, &a.First, &a.Count, &a.Repo, &a.Thread); err != nil {
			return nil, err
		}
		out = append(out, a)
	}
	return out, rows.Err()
}

// DismissAlert removes the alert with this text seen first or last at this time, and
// reports whether there was one. The first-seen time does not move when the alert repeats.
func (s *Store) DismissAlert(ctx context.Context, text, at string) (bool, error) {
	res, err := s.db.ExecContext(ctx, `DELETE FROM vap_alerts WHERE text = ? AND (first_at = ? OR last_at = ?)`, text, at, at)
	if err != nil {
		return false, err
	}
	n, _ := res.RowsAffected()
	return n > 0, nil
}

// DismissAlertsStartingWith removes every alert whose text starts with
// prefix, such as a provider's sign-in alert once it is signed in again.
func (s *Store) DismissAlertsStartingWith(ctx context.Context, prefix string) error {
	if prefix == "" {
		return nil
	}
	_, err := s.db.ExecContext(ctx, `DELETE FROM vap_alerts WHERE substr(text, 1, ?) = ?`, len(prefix), prefix)
	return err
}

// DismissAllAlerts removes every alert.
func (s *Store) DismissAllAlerts(ctx context.Context) error {
	_, err := s.db.ExecContext(ctx, `DELETE FROM vap_alerts`)
	return err
}
