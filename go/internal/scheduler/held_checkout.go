package scheduler

import (
	"os"
	"path/filepath"
	"time"

	"vapula.dev/vapula/internal/store"
)

// A job that ends waiting for the owner (needs_owner) may hold work that was
// never pushed: a change the tamper or core-dump guard stopped, or one whose
// CI repair failed. Cleanup would delete it with the job directory, so the
// checkout the owner is told to look at is gone (vap-ygek.15.4). It is kept
// in <state dir>/held-checkouts/<job> instead, on the host only: pushing a
// change a guard stopped would let the forge's CI run it.
//
// The kept checkout's .git is vapulad's own git directory, never the one the
// worker could write, so git commands in it run no hooks or config the agent
// planted. Files the agent wrote in the work tree are kept as they are.
const (
	heldCheckoutKeep   = 20
	heldCheckoutMaxAge = 14 * 24 * time.Hour
)

// heldCheckoutsDir is where kept checkouts go: beside the jobs directory.
func (g GitPipelineExecutor) heldCheckoutsDir() string {
	if g.JobsDir == "" {
		return ""
	}
	return filepath.Join(filepath.Dir(g.JobsDir), "held-checkouts")
}

// holdsCheckout reports whether out leaves a checkout for the owner to look
// at: the job waits for the owner and its checkout with vapulad's git
// directory exists.
func (g GitPipelineExecutor) holdsCheckout(out ExecutionOutcome, dir string) bool {
	return out.FinalState == store.WorkStateNeedsOwner && g.hasCheckout(dir)
}

// hasCheckout reports whether dir holds a checkout that can be kept.
func (g GitPipelineExecutor) hasCheckout(dir string) bool {
	if g.heldCheckoutsDir() == "" {
		return false
	}
	repo := filepath.Join(dir, "repo")
	if st, err := os.Lstat(repo); err != nil || !st.IsDir() {
		return false
	}
	st, err := os.Lstat(hostGitDir(repo))
	return err == nil && st.IsDir()
}

// heldCheckoutNote tells the owner where the job's checkout is kept.
func (g GitPipelineExecutor) heldCheckoutNote(dir string) string {
	return "The job's checkout is kept on the Vapula host at " +
		filepath.Join(g.heldCheckoutsDir(), filepath.Base(dir)) + " for 14 days."
}

// holdCheckout moves the job's checkout out of dir before dir is removed,
// with vapulad's git directory as its .git, then prunes old kept checkouts.
// Errors are ignored: a checkout that could not be kept never fails a job.
func (g GitPipelineExecutor) holdCheckout(dir string) {
	root := g.heldCheckoutsDir()
	repo := filepath.Join(dir, "repo")
	if os.MkdirAll(root, 0o700) != nil {
		return
	}
	if os.RemoveAll(filepath.Join(repo, ".git")) != nil {
		return
	}
	if os.Rename(hostGitDir(repo), filepath.Join(repo, ".git")) != nil {
		return
	}
	dest := filepath.Join(root, filepath.Base(dir))
	_ = os.RemoveAll(dest)
	if os.Rename(repo, dest) == nil {
		now := time.Now()
		_ = os.Chtimes(dest, now, now)
	}
	pruneDirs(root, heldCheckoutKeep, heldCheckoutMaxAge, time.Now())
}
