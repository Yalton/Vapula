package main

import (
	"context"
	"fmt"
	"os"
	"time"

	"vapula.dev/vapula/internal/maintenance"
)

// runCanary files the canary bead and checks its job every hour, so a fault
// of the factory itself becomes a Vapula bead (vap-yk2y.10). Off unless
// config.json "canary" names a repository.
func runCanary(ctx context.Context, c maintenance.Canary) {
	if !c.Cfg.Enabled() {
		return
	}
	lastErr := ""
	pass := func() {
		rep, err := c.Pass(ctx)
		if err != nil {
			if msg := err.Error(); msg != lastErr && ctx.Err() == nil {
				fmt.Fprintf(os.Stderr, "canary: %v\n", err)
				lastErr = msg
			}
			return
		}
		lastErr = ""
		if rep.Filed != "" {
			fmt.Printf("canary: filed %s in %s\n", rep.Filed, c.Cfg.Repo)
		}
		for _, id := range rep.Checked {
			fmt.Printf("canary: %s ended\n", id)
		}
		for _, id := range rep.Faults {
			fmt.Printf("canary: factory fault recorded in %s\n", id)
		}
	}
	pass()
	ticker := time.NewTicker(time.Hour)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			pass()
		}
	}
}
