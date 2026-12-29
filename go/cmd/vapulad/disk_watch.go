package main

import (
	"context"
	"fmt"
	"os"
	"syscall"
	"time"

	"vapula.dev/vapula/internal/scheduler"
	"vapula.dev/vapula/internal/server"
	"vapula.dev/vapula/internal/store"
)

// diskAlertPercent is how full the state directory's filesystem may get before the owner
// is alerted: before job checkouts and images fill it and every job fails (vap-gu45).
const diskAlertPercent = 80

// diskAgentPercent is how full it may get before an agent is given a bead
// to free space (vap-i6ch); the owner is not paged for it.
const diskAgentPercent = 92

// diskPagePercent is how full it may get before the owner is also paged:
// a full disk can stop the agents that should free it (vap-i6ch).
const diskPagePercent = 97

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
	return diskAlertKey(dir) + fmt.Sprintf("%d%% (%s GiB free, alert threshold %d%%)", int(usedPercent), label, threshold)
}

// diskAlertKey starts every alert for dir, so a new reading replaces the
// listed one instead of adding a row (vap-2123).
func diskAlertKey(dir string) string {
	return fmt.Sprintf("Disk usage at %s is ", dir)
}

// diskWatch turns disk readings into the alert, an agent bead past
// diskAgentPercent and a page past diskPagePercent. The bead and the page
// go out once, and again only after the disk has dropped below
// diskAgentPercent. A restart forgets what was sent: the fault bead's notes
// and the pager's dedup window hold a repeat back then.
type diskWatch struct {
	dir    string
	st     *store.Store
	fault  scheduler.FaultFiler
	page   server.OwnerAlerter
	helper string
	filed  bool
	paged  bool
}

func (w *diskWatch) check(ctx context.Context, pct float64, free uint64) {
	msg := diskAlert(w.dir, pct, free, diskAlertPercent)
	if msg == "" {
		w.filed, w.paged = false, false
		return
	}
	fmt.Fprintf(os.Stderr, "vapulad: %s\n", msg)
	if err := w.st.RecordKeyedAlert(ctx, diskAlertKey(w.dir), msg, time.Now()); err != nil {
		fmt.Fprintf(os.Stderr, "disk watch: could not record the alert: %v\n", err)
	}
	if pct < diskAgentPercent {
		w.filed, w.paged = false, false
		return
	}
	if !w.filed && w.fault != nil {
		f := scheduler.AgentFault{Title: fmt.Sprintf("Vapula's state disk is over %d%% full", diskAgentPercent), Phase: "disk_full", Detail: msg}
		if err := w.fault(ctx, f); err != nil {
			fmt.Fprintf(os.Stderr, "disk watch: agent bead not filed: %v\n", err)
		} else {
			w.filed = true
		}
	}
	if pct >= diskPagePercent && !w.paged && w.page != nil {
		title, text := diskPageText(pct, free, w.helper)
		w.page(ctx, "disk:"+w.dir, title, text, "")
		w.paged = true
	}
}

// diskPageText is the owner's page for a disk almost full.
func diskPageText(pct float64, free uint64, helper string) (title, text string) {
	gb := float64(free) / 1e9
	left := fmt.Sprintf("%.1f", gb)
	if gb >= 10 {
		left = fmt.Sprintf("%.0f", gb)
	}
	return "Vapula: its disk is almost full", fmt.Sprintf("The disk is %d %% full, with %s GB left.\nAll jobs stop when it is full.\nAsk %s to free space.", int(pct), left, helper)
}

// runDiskWatch checks the state directory's disk every five minutes and on start.
func runDiskWatch(ctx context.Context, w *diskWatch) {
	check := func() {
		pct, free, err := diskUsage(w.dir)
		if err != nil {
			fmt.Fprintf(os.Stderr, "disk watch: %v\n", err)
			return
		}
		w.check(ctx, pct, free)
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
