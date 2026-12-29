package main

import (
	"context"
	"path/filepath"
	"testing"

	"vapula.dev/vapula/internal/scheduler"
	"vapula.dev/vapula/internal/store"
)

func TestDiskAlertStartsAtTheThreshold(t *testing.T) {
	if msg := diskAlert("/state", 79.9, 40<<30, 80); msg != "" {
		t.Fatalf("below the threshold: %q", msg)
	}
	if msg, want := diskAlert("/state", 85.2, 23<<30, 80), "Disk usage at /state is 85% (23 GiB free, alert threshold 80%)"; msg != want {
		t.Fatalf("got %q, want %q", msg, want)
	}
	if msg, want := diskAlert("/state", 97, 3<<29, 80), "Disk usage at /state is 97% (1.5 GiB free, alert threshold 80%)"; msg != want {
		t.Fatalf("got %q, want %q", msg, want)
	}
	if pct, free, err := diskUsage(t.TempDir()); err != nil || pct <= 0 || pct > 100 || free == 0 {
		t.Fatalf("diskUsage = %v %v %v", pct, free, err)
	}
}

// vap-i6ch: past 92% an agent gets one bead and the owner no page; past 97%
// the owner gets one page. Neither repeats until the disk has dropped below
// 92% and filled again.
func TestADiskFillingUpGoesToAnAgentThenPagesOnce(t *testing.T) {
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	var faults []scheduler.AgentFault
	type page struct{ key, title, text string }
	var pages []page
	w := &diskWatch{dir: "/state", st: st, helper: "Helper Example",
		fault: func(_ context.Context, f scheduler.AgentFault) error { faults = append(faults, f); return nil },
		page:  func(_ context.Context, key, title, text, _ string) { pages = append(pages, page{key, title, text}) }}
	ctx := context.Background()
	for _, pct := range []float64{85, 92.5, 95, 97.4, 98, 99} {
		w.check(ctx, pct, 12e9)
	}
	if len(faults) != 1 || faults[0].Phase != "disk_full" || faults[0].Repo != "" {
		t.Fatalf("faults = %+v, want one disk bead", faults)
	}
	want := page{"disk:/state", "Vapula: its disk is almost full",
		"The disk is 97 % full, with 12 GB left.\nAll jobs stop when it is full.\nAsk Helper Example to free space."}
	if len(pages) != 1 || pages[0] != want {
		t.Fatalf("pages = %+v, want\n%+v", pages, want)
	}
	if alerts, err := st.ListAlerts(ctx); err != nil || len(alerts) != 1 || alerts[0].Count != 6 ||
		alerts[0].Text != "Disk usage at /state is 99% (11 GiB free, alert threshold 80%)" {
		t.Fatalf("alerts = %+v %v, want one row with the newest reading", alerts, err)
	}
	w.check(ctx, 91, 20e9)
	w.check(ctx, 97, 3.5e9)
	if len(faults) != 2 || len(pages) != 2 || pages[1].text[:39] != "The disk is 97 % full, with 3.5 GB left" {
		t.Fatalf("after dropping below 92%%: faults %d, pages %+v", len(faults), pages)
	}
}
