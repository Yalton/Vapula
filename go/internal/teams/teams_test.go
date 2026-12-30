package teams

import (
	"context"
	"path/filepath"
	"testing"
	"time"

	"vapula.dev/vapula/internal/store"
)

func TestTeamDAGSchedulesPiecesInDependencyOrder(t *testing.T) {
	ctx := context.Background()
	st, err := store.Open(filepath.Join(t.TempDir(), "teams.db"))
	if err != nil {
		t.Fatalf("store.Open: %v", err)
	}
	defer st.Close()

	now := time.Unix(1700000000, 0)
	eng := Engine{Store: st, Now: func() time.Time { return now }}
	n, err := eng.EnqueuePieces(ctx, "tm-1", []PieceSpec{
		{ID: "p1", Repo: "org/app", Title: "Base types", Builder: "local"},
		{ID: "p2", Repo: "org/app", Title: "API handler", Builder: "local", DependsOn: []string{"p1"}},
	})
	if err != nil || n != 2 {
		t.Fatalf("EnqueuePieces = (%d, %v)", n, err)
	}

	slots := map[string]int{"local": 4}
	first, ok, err := st.ClaimNextWorkItem(ctx, "sched", slots, time.Minute, now)
	if err != nil || !ok || first.ID != "team:tm-1:p1" {
		t.Fatalf("first claim = (%+v, %v, %v), want p1", first, ok, err)
	}
	// p2 cannot start while p1 is still running.
	if _, ok, _ := st.ClaimNextWorkItem(ctx, "sched", slots, time.Minute, now); ok {
		t.Fatal("p2 claimed before p1 completed")
	}
	_, _ = st.TransitionWorkItem(ctx, first.ID, store.WorkStateDone, "merged", "", "", now.Add(time.Second))

	second, ok, err := st.ClaimNextWorkItem(ctx, "sched", slots, time.Minute, now.Add(2*time.Second))
	if err != nil || !ok || second.ID != "team:tm-1:p2" {
		t.Fatalf("second claim = (%+v, %v, %v), want p2", second, ok, err)
	}
}
