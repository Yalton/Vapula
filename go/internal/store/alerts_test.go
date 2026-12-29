package store

import (
	"context"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestCleanDetailTextKeepsTheStartAndTheEnd(t *testing.T) {
	text := "start " + strings.Repeat("middle ", 500) + "token=abc123 the real cause"
	got := CleanDetailText(text, 200)
	if n := len([]rune(got)); n != 200 {
		t.Fatalf("got %d runes: %q", n, got)
	}
	if !strings.HasPrefix(got, "start ") || !strings.HasSuffix(got, "[redacted credential] the real cause") {
		t.Fatalf("got %q", got)
	}
	if short := CleanDetailText("one\n  line", 200); short != "one line" {
		t.Fatalf("short = %q", short)
	}
}

// vap-2123: a disk alert with a new reading replaces the listed one instead of
// adding a row per percent and GiB reading.
func TestKeyedAlertKeepsOneRowWithTheNewestReading(t *testing.T) {
	st, err := Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	ctx := context.Background()
	t0 := time.Date(2026, 12, 29, 12, 0, 0, 0, time.UTC)
	key := "Disk usage at /state is "
	// An older copy recorded before keyed alerts, which the first keyed reading folds in.
	if err := st.RecordAlert(ctx, key+"81% (60 GiB free, alert threshold 80%)", t0); err != nil {
		t.Fatal(err)
	}
	for i, reading := range []string{"82% (55 GiB free, alert threshold 80%)", "83% (50 GiB free, alert threshold 80%)", "85% (44 GiB free, alert threshold 80%)"} {
		if err := st.RecordKeyedAlert(ctx, key, key+reading, t0.Add(time.Duration(i+1)*5*time.Minute)); err != nil {
			t.Fatal(err)
		}
	}
	if err := st.RecordKeyedAlert(ctx, "Disk usage at /other is ", "Disk usage at /other is 90% (5.0 GiB free, alert threshold 80%)", t0); err != nil {
		t.Fatal(err)
	}
	if err := st.RecordAlert(ctx, "Workspace sync failed", t0); err != nil {
		t.Fatal(err)
	}
	alerts, err := st.ListAlerts(ctx)
	if err != nil {
		t.Fatal(err)
	}
	var disk []Alert
	for _, a := range alerts {
		if strings.HasPrefix(a.Text, key) {
			disk = append(disk, a)
		}
	}
	if len(alerts) != 3 || len(disk) != 1 {
		t.Fatalf("alerts = %+v, want one per disk and the other alert", alerts)
	}
	got := disk[0]
	if got.Text != key+"85% (44 GiB free, alert threshold 80%)" || got.Count != 4 ||
		got.First != t0.Format(time.RFC3339) || got.Time != t0.Add(15*time.Minute).Format(time.RFC3339) {
		t.Fatalf("disk alert = %+v", got)
	}
	ok, err := st.DismissAlert(ctx, got.Text, got.Time)
	if err != nil || !ok {
		t.Fatalf("dismiss = %v %v", ok, err)
	}
	if err := st.RecordKeyedAlert(ctx, key, key+"86% (40 GiB free, alert threshold 80%)", t0.Add(time.Hour)); err != nil {
		t.Fatal(err)
	}
	alerts, _ = st.ListAlerts(ctx)
	if len(alerts) != 3 || alerts[0].Count != 1 {
		t.Fatalf("after dismiss, a new reading lists one new alert: %+v", alerts)
	}
}
