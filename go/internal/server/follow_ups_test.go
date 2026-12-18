package server

import (
	"context"
	"os"
	"path/filepath"
	"slices"
	"testing"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/scheduler"
)

type fakeBeadCreator struct {
	db   string
	bead adapters.NewBead
}

func (f *fakeBeadCreator) Create(_ context.Context, db string, b adapters.NewBead) (string, error) {
	f.db, f.bead = db, b
	return "acme-1", nil
}

// A reviewer's follow-up is filed in the job repository's beads, labelled by
// its route: the follow-up labels, plus the hands-on label when it needs a
// host (vap-bc0j). Both come from settings, with defaults.
func TestFollowUpBeadsAreFiledWithTheirRouteLabels(t *testing.T) {
	srv, _, _ := newTestServer(t)
	home := t.TempDir()
	t.Setenv("HOME", home)
	if err := os.MkdirAll(filepath.Join(home, "agent-fleet", "beads", "acme-tools", ".beads"), 0o755); err != nil {
		t.Fatal(err)
	}
	fc := &fakeBeadCreator{}
	srv.followUpBeads = fc
	file := func(handsOn bool) []string {
		t.Helper()
		id, err := srv.FileFollowUp(context.Background(), "acme/tools", scheduler.FollowUp{Title: "Sync the host", Description: "why", HandsOn: handsOn})
		if err != nil || id != "acme-1" {
			t.Fatalf("FileFollowUp = %q, %v", id, err)
		}
		if fc.db != filepath.Join(home, "agent-fleet", "beads", "acme-tools") || fc.bead.Title != "Sync the host" || fc.bead.Description != "why" {
			t.Fatalf("filed %+v in %q", fc.bead, fc.db)
		}
		return fc.bead.Labels
	}
	if got := file(false); !slices.Equal(got, DefaultFollowUpLabels) {
		t.Errorf("labels = %q; want the defaults", got)
	}
	if got := file(true); !slices.Equal(got, append(slices.Clone(DefaultFollowUpLabels), DefaultHandsOnLabel)) {
		t.Errorf("hands-on labels = %q", got)
	}
	settings := `{"version":1,"fleet":{"follow_up_labels":["ops:later"," "],"hands_on_label":"ops:host"}}`
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(settings), 0o600); err != nil {
		t.Fatal(err)
	}
	if got := file(true); !slices.Equal(got, []string{"ops:later", "ops:host"}) {
		t.Errorf("configured labels = %q", got)
	}
	if got := srv.HandsOnLabel(); got != "ops:host" {
		t.Errorf("HandsOnLabel = %q, want the configured ops:host", got)
	}
	settings = `{"version":1,"fleet":{"follow_up_labels":["-"],"hands_on_label":"-"}}`
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(settings), 0o600); err != nil {
		t.Fatal(err)
	}
	if got := file(true); len(got) != 0 {
		t.Errorf("labels = %q; want none", got)
	}
	if got := srv.HandsOnLabel(); got != "" {
		t.Errorf("HandsOnLabel = %q; want none for \"-\"", got)
	}
	if _, err := srv.FileFollowUp(context.Background(), "acme/none", scheduler.FollowUp{Title: "x"}); err == nil {
		t.Error("a repository with no beads filed a follow-up")
	}
}
