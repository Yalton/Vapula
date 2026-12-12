package intake

import (
	"context"
	"path/filepath"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// killedBeads fails as a bd command killed by a cancelled context does.
type killedBeads struct{ adapters.BeadsSource }

func (killedBeads) ListReady(ctx context.Context, _ string) ([]adapters.SourceBead, error) {
	return nil, ctx.Err()
}

// A poll cut short by vapulad stopping reports no repository errors
// (vap-btqy): the killed bd commands are not the repositories' fault.
func TestAPollCutShortByShutdownReportsNoErrors(t *testing.T) {
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	w := Watcher{Beads: killedBeads{}, Store: st, Now: time.Now}
	repos := []EnrolledRepo{{Repo: "o/a", Database: "/beads/a"}, {Repo: "o/b", Database: "/beads/b"}}
	if rep := w.PollOnce(ctx, repos); len(rep.RepoErrors) != 0 {
		t.Fatalf("RepoErrors = %v; want none after shutdown", rep.RepoErrors)
	}
}
