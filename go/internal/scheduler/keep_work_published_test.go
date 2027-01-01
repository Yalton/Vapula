package scheduler

import (
	"context"
	"path/filepath"
	"testing"

	"vapula.dev/vapula/internal/harnesses"
)

// Unfinished work replaces only what was saved on the job's branch. Anything
// else there, such as what an earlier attempt published before its pull
// request was recorded, is left as it is and the work is held (vap-inuv8).
func TestUnfinishedWorkDoesNotReplaceAPublishedBranch(t *testing.T) {
	for name, c := range map[string]struct {
		startFrom bool
		deleted   bool // saved work is recorded, but the branch is gone
		files     string
		held      int
	}{
		"published by an earlier attempt": {false, false, ".fleet.json\npublished.txt\n", 1},
		"put there by start_from":         {true, false, ".fleet.json\npublished.txt\nwork.txt\n", 0},
		"deleted since it was saved":      {false, true, ".fleet.json\nwork.txt\n", 0},
	} {
		t.Run(name, func(t *testing.T) {
			d := &stopAfterEditDriver{edits: []map[string]string{{"work.txt": "half done\n"}},
				outcomes: []harnesses.RunResult{{Outcome: harnesses.OutcomeUsageLimit, ErrorDetail: "usage limit reached"}}}
			f := newKeepWorkFixture(t, d)
			other := filepath.Join(t.TempDir(), "other")
			gitIn(t, f.state, "clone", "-q", f.bare, other)
			writeFiles(t, other, map[string]string{"published.txt": "done\n"})
			gitIn(t, other, "add", "-A")
			gitIn(t, other, "commit", "-q", "-m", "published")
			to := BranchName("d-5")
			if c.startFrom {
				to = "saved/d-1"
				if err := f.st.SetStartFromForThread(context.Background(), "d-5", "org/r", "d-5", to); err != nil {
					t.Fatal(err)
				}
			}
			if c.deleted {
				if err := f.st.SetSavedWork(context.Background(), f.id, gitIn(t, other, "rev-parse", "HEAD")); err != nil {
					t.Fatal(err)
				}
			} else {
				gitIn(t, other, "push", "-q", "origin", "HEAD:refs/heads/"+to)
			}

			out := f.attempt()
			if files := f.branchFiles(); files != c.files || len(heldBundles(f.state)) != c.held {
				t.Fatalf("branch:\n%sheld %v, record %q", files, heldBundles(f.state), out.ErrorDetail)
			}
		})
	}
}
