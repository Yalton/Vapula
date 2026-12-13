package main

import (
	"context"
	"fmt"
	"os"
	"syscall"
	"time"

	"vapula.dev/vapula/internal/notify"
	"vapula.dev/vapula/internal/store"
)

// diskAlertPercent is how full the state directory's filesystem may get before the owner
// is alerted: before job checkouts and images fill it and every job fails (vap-gu45).
const diskAlertPercent = 80

// diskPagePercent is how full it may get before the owner is also paged:
// pages are for severe problems only (vap-wyfl).
const diskPagePercent = 92

// diskUsage is the used share of the filesystem holding dir, as df counts it, and the bytes
// left to unprivileged writers.
func diskUsage(dir string) (usedPercent float64, free uint64, err error) {
	var st syscall.Statfs_t
	if err := syscall.Statfs(dir, &st); err != nil {
		return 0, 0, err
	}
	used := (st.Blocks - st.Bfree) * uint64(st.Bsize)
	avail := st.Bavail * uint64(st.Bsize)
	if used+avail == 0 {
		return 0, 0, fmt.Errorf("statfs %s: no blocks", dir)
	}
	return 100 * float64(used) / float64(used+avail), avail, nil
}

// diskAlert is the alert for a filesystem this full, or "" below the threshold.
func diskAlert(dir string, usedPercent float64, free uint64, threshold int) string {
	if usedPercent < float64(threshold) {
		return ""
	}
	gib := float64(free) / (1 << 30)
	label := fmt.Sprintf("%.1f", gib)
	if gib >= 10 {
		label = fmt.Sprintf("%.0f", gib)
	}
	return fmt.Sprintf("Disk usage at %s is %d%% (%s GiB free, alert threshold %d%%)", dir, int(usedPercent), label, threshold)
}

// runDiskWatch checks the state directory's disk every five minutes and on start.
// Past diskPagePercent the alert also pages the owner, at most once in the
// pager's dedup window.
func runDiskWatch(ctx context.Context, st *store.Store, dir string, signals *notify.Signals) {
	check := func() {
		pct, free, err := diskUsage(dir)
		if err != nil {
			fmt.Fprintf(os.Stderr, "disk watch: %v\n", err)
			return
		}
		if msg := diskAlert(dir, pct, free, diskAlertPercent); msg != "" {
			fmt.Fprintf(os.Stderr, "vapulad: %s\n", msg)
			if err := st.RecordAlert(ctx, msg, time.Now()); err != nil {
				fmt.Fprintf(os.Stderr, "disk watch: could not record the alert: %v\n", err)
			}
			if pct >= diskPagePercent {
				signals.Alert(ctx, "disk:"+dir, msg)
			}
		}
	}
	check()
	ticker := time.NewTicker(5 * time.Minute)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			check()
		}
	}
}
