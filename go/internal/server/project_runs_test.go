package server

import (
	"context"
	"testing"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/projects"
	"vapula.dev/vapula/internal/store"
)

// vap-ziio: a bead that has run carries its thread, so clicking it in
// Projects opens its agent chat; live is set while the run is going.
func TestProjectBeadsCarryTheirRunThread(t *testing.T) {
	st, err := store.Open(t.TempDir() + "/vapula.db")
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	ctx := context.Background()
	for _, th := range []store.Thread{
		{ID: store.BeadThreadID("app-1.2"), Kind: "ticket", Contact: "local", Repo: "org/app", State: "running"},
		{ID: store.BeadThreadID("app-3"), Kind: "ticket", Contact: "codex", Repo: "org/app", State: "done"},
	} {
		if err := st.CreateThread(ctx, th); err != nil {
			t.Fatal(err)
		}
	}
	if store.BeadThreadID("App_1.2") != "bead-app-1-2" {
		t.Fatalf("BeadThreadID = %q", store.BeadThreadID("App_1.2"))
	}
	srv := New(config.Config{StateDir: t.TempDir()}, st)
	view := &projects.ProjectView{
		Beads:         []projects.ProjectBead{{ID: "app-1.2"}, {ID: "app-9"}},
		FinishedBeads: []projects.ProjectBead{{ID: "app-3"}},
	}
	srv.attachBeadRuns(ctx, view)
	running, _ := view.Beads[0].Ticket.(map[string]any)
	live, _ := running["live"].(map[string]any)
	if running["thread_id"] != "bead-app-1-2" || running["contact"] != "local" || live["thread_id"] != "bead-app-1-2" {
		t.Fatalf("running bead ticket = %v", view.Beads[0].Ticket)
	}
	if view.Beads[1].Ticket != nil {
		t.Fatalf("a bead that never ran has ticket %v", view.Beads[1].Ticket)
	}
	done, _ := view.FinishedBeads[0].Ticket.(map[string]any)
	if done["contact"] != "codex" || done["live"] != nil {
		t.Fatalf("finished bead ticket = %v", view.FinishedBeads[0].Ticket)
	}
}
