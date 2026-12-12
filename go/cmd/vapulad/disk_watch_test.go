package main

import "testing"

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
