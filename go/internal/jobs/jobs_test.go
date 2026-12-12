package jobs

import (
	"context"
	"path/filepath"
	"testing"
	"time"

	"vapula.dev/vapula/internal/store"
)

func TestDirectSubmitAndGoalKeepBest(t *testing.T) {
	ctx := context.Background()
	st, err := store.Open(filepath.Join(t.TempDir(), "jobs.db"))
	if err != nil {
		t.Fatalf("store.Open: %v", err)
	}
	defer st.Close()

	svc := DirectService{Store: st}
	th, err := svc.SubmitDirect(ctx, "local", "org/app", "fix bug", "inherit", "")
	if err != nil || th.ID == "" {
		t.Fatalf("SubmitDirect = (%+v, %v)", th, err)
	}
	item, ok, err := st.ClaimNextWorkItem(ctx, "sched", map[string]int{"local": 1}, time.Minute, time.Now())
	if err != nil || !ok || item.ExternalID != th.ID {
		t.Fatalf("ClaimNextWorkItem = (%+v, %v, %v)", item, ok, err)
	}

	// Goal keep=best keeps only improving iterations.
	target := 10.0
	metrics := []float64{20, 25, 15, 9}
	out, err := RunGoalLoop(ctx, GoalSpec{
		Mode: "metric", Direction: "min", Target: &target, MaxIterations: 5, Keep: "best",
	}, func(_ context.Context, iter int) (GoalStepResult, error) {
		return GoalStepResult{Metric: metrics[iter-1], CommitSHA: "sha-" + string(rune('0'+iter))}, nil
	})
	if err != nil || !out.Met || len(out.KeptSHAs) != 3 || out.BestSHA != "sha-4" {
		t.Fatalf("GoalOutcome = (%+v, %v)", out, err)
	}

}
