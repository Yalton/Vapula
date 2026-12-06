package maintenance

import (
	"context"
	"path/filepath"
	"testing"
	"time"

	"vapula.dev/vapula/internal/store"
)

func TestSweeperDetectsEOLAndEnqueuesDecoupledWorkItems(t *testing.T) {
	ctx := context.Background()
	st, err := store.Open(filepath.Join(t.TempDir(), "maint.db"))
	if err != nil {
		t.Fatalf("store.Open: %v", err)
	}
	defer st.Close()

	sw := Sweeper{Store: st, MinGo: "1.22", MinPython: "3.10"}
	n, err := sw.SweepRepo(ctx, RepoSnapshot{
		Repo:          "org/legacy",
		GoMod:         "module example.com/legacy\n\ngo 1.19\n",
		PyprojectTOML: "[project]\nrequires-python = \">=3.9\"\n",
	}, 5)
	if err != nil || n != 2 {
		t.Fatalf("SweepRepo = (%d, %v), want 2", n, err)
	}

	item, ok, err := st.ClaimNextWorkItem(ctx, "sched", map[string]int{"local": 1}, time.Minute, time.Now())
	if err != nil || !ok || item.SourceKind != "maintenance" {
		t.Fatalf("ClaimNextWorkItem = (%+v, %v, %v)", item, ok, err)
	}
}
