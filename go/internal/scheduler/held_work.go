package scheduler

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"vapula.dev/vapula/internal/store"
)

// A job can end holding work that was never pushed: a change the tamper or
// core-dump guard stopped, or one whose CI repair failed. Cleanup would
// delete it with the job directory, so it is held on the host, never pushed
// (pushing a change a guard stopped would let the forge's CI run it), as one
// git bundle per job: <state dir>/held-work/<job>@<fork commit>.bundle. The
// bundle holds one commit on a commit the forge already has, so it has no
// ignored file and, by stageWork, no credential.
var (
	heldMaxBytes   int64 = 50 << 20 // one bundle
	heldTotalBytes int64 = 1 << 30  // all of them
)

const (
	heldRef    = "refs/vapula/held" // the bundle's one ref
	heldKeep   = 100
	heldMaxAge = 14 * 24 * time.Hour
)

// heldDir is <name> beside the jobs directory ("" without a JobsDir).
func (g GitPipelineExecutor) heldDir(name string) string {
	if g.JobsDir == "" {
		return ""
	}
	return filepath.Join(filepath.Dir(g.JobsDir), name)
}

// hasCheckout reports whether dir holds a checkout whose work can be held.
func (g GitPipelineExecutor) hasCheckout(dir string) bool {
	repo := filepath.Join(dir, "repo")
	if st, err := os.Lstat(repo); g.JobsDir == "" || err != nil || !st.IsDir() {
		return false
	}
	return hostGitEnv(repo) != nil
}

// holdsWork reports whether a job that ends in state has its work held: it
// did not finish and will not run again by itself. What a benchmark or a walk
// changes is not work anyone goes on from.
func holdsWork(item *store.WorkItem, state string) bool {
	return state != store.WorkStateDone && state != store.WorkStateQueued && itemBench(item) == nil && itemWalk(item) == nil
}

// stageWork makes repoDir's index hold what may leave the job: everything the
// forge does not have, as one change on fork, without try-it evidence, core
// dumps, generated files, nested repositories or files holding a credential.
func stageWork(ctx context.Context, repoDir, askpass string, secrets []string) (fork string, dropped []string, err error) {
	// vapulad's own git may have been killed mid-command (runJob does the same).
	_ = os.Remove(filepath.Join(hostGitDir(repoDir), "index.lock"))
	_ = os.Remove(filepath.Join(repoDir, reviewResultFile))
	removeTryItEvidence(repoDir)
	if fork, err = forkPoint(ctx, repoDir, askpass); err != nil {
		return "", nil, err
	}
	if fork, err = runGit(ctx, repoDir, askpass, "rev-parse", "--verify", fork); err != nil {
		return "", nil, fmt.Errorf("git rev-parse: %s", fork)
	}
	if out, err := runGit(ctx, repoDir, askpass, "reset", "-q", "--soft", fork); err != nil {
		return "", nil, fmt.Errorf("git reset: %s", out)
	}
	dropCoreDumps(ctx, repoDir, askpass)
	dropNestedRepos(ctx, repoDir, askpass)
	if out, err := runGit(ctx, repoDir, askpass, "add", "-A"); err != nil {
		return "", nil, fmt.Errorf("git add: %s", out)
	}
	if dropped, err = stagedCredentialLeaks(ctx, repoDir, secrets); err != nil {
		return "", nil, err
	}
	for _, f := range dropped {
		if out, err := runGit(ctx, repoDir, askpass, "reset", "-q", "HEAD", "--", ":(literal)"+f); err != nil {
			return "", nil, fmt.Errorf("git reset: %s", out)
		}
	}
	if left, err := stagedCredentialLeaks(ctx, repoDir, secrets); err != nil || len(left) > 0 {
		return "", nil, fmt.Errorf("a credential could not be taken out of the change (%v)", err)
	}
	return fork, dropped, nil
}

// fileList names files for a job's record, at most 50 of them. A name that is
// itself a credential is not repeated.
func fileList(files []string, secrets []string) string {
	var names []string
	for i, f := range files {
		if i == 50 {
			names = append(names, fmt.Sprintf("and %d more", len(files)-i))
			break
		}
		if googleToken.MatchString(f) || holdsSecret(f, secrets) {
			f = "(a file whose name holds a credential)"
		}
		names = append(names, f)
	}
	return strings.Join(names, ", ")
}

// holdWork holds the unpublished work of the checkout in dir as a bundle and
// returns what the job's record says about it ("" when there was none). It
// never fails a job.
func (g GitPipelineExecutor) holdWork(ctx context.Context, dir string, secrets []string) string {
	if !g.hasCheckout(dir) {
		return ""
	}
	note, err := g.bundleWork(ctx, dir, secrets)
	if err != nil {
		return "The job's unpublished work could not be kept: " + err.Error() + "."
	}
	g.PruneHeld(time.Now())
	return note
}

func (g GitPipelineExecutor) bundleWork(ctx context.Context, dir string, secrets []string) (string, error) {
	repoDir := filepath.Join(dir, "repo")
	fork, dropped, err := stageWork(ctx, repoDir, "", secrets)
	if err != nil {
		return "", err
	}
	note := ""
	if len(dropped) > 0 {
		note = " Left out because they hold a credential: " + fileList(dropped, secrets) + "."
	}
	names, err := gitStdout(ctx, repoDir, "diff", "--cached", "--name-only", "--no-renames", "-z", "HEAD")
	if err != nil || names == "" {
		return strings.TrimSpace(note), err
	}
	// The commit is made beside HEAD, never on it: a push that follows must
	// still find the whole change staged, for its guards to see.
	tree, err := runGit(ctx, repoDir, "", "write-tree")
	if err != nil {
		return "", fmt.Errorf("git write-tree: %s", tree)
	}
	commit, err := runGit(ctx, repoDir, "", "-c", "user.name=Vapula Bot", "-c", "user.email=vapula@localhost",
		"commit-tree", tree, "-p", fork, "-m", fmt.Sprintf(savedWorkMessage, filepath.Base(dir)))
	if err != nil {
		return "", fmt.Errorf("git commit-tree: %s", commit)
	}
	if out, err := runGit(ctx, repoDir, "", "update-ref", heldRef, commit); err != nil {
		return "", fmt.Errorf("git update-ref: %s", out)
	}
	root, err := filepath.Abs(g.heldDir("held-work"))
	if err != nil {
		return "", err
	}
	if err := os.MkdirAll(root, 0o700); err != nil {
		return "", err
	}
	tmp := filepath.Join(root, filepath.Base(dir)+".tmp")
	defer os.Remove(tmp)
	over, err := writeBundle(ctx, repoDir, tmp, fork+".."+heldRef)
	if err != nil {
		return "", err
	}
	if over {
		files := strings.Split(strings.TrimSuffix(names, "\x00"), "\x00")
		return fmt.Sprintf("Nothing was kept: the job's unpublished work is over the limit of %d bytes. Its files: %s.%s",
			heldMaxBytes, fileList(files, secrets), note), nil
	}
	// One bundle per job: a new one replaces the last, once it is in place.
	old, _ := g.heldBundle(filepath.Base(dir))
	path := filepath.Join(root, filepath.Base(dir)+"@"+fork+".bundle")
	if err := os.Rename(tmp, path); err != nil {
		return "", err
	}
	if old != "" && old != path {
		_ = os.Remove(old)
		fmt.Printf("vapulad: removed held work %s: this job's newer work replaces it\n", old)
	}
	return "The job's unpublished work is kept on the Vapula host in " + path + " for 14 days." + note, nil
}

// limitedFile takes at most left bytes, then refuses the rest.
type limitedFile struct {
	f    *os.File
	left int64
	over bool
}

func (l *limitedFile) Write(p []byte) (int, error) {
	if int64(len(p)) > l.left {
		l.over = true
		return 0, errors.New("over the byte limit")
	}
	l.left -= int64(len(p))
	return l.f.Write(p)
}

// writeBundle writes the bundle of revs to path and stops at heldMaxBytes,
// which over reports.
func writeBundle(ctx context.Context, repoDir, path, revs string) (over bool, err error) {
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_TRUNC, 0o600)
	if err != nil {
		return false, err
	}
	defer f.Close()
	out := &limitedFile{f: f, left: heldMaxBytes}
	var stderr strings.Builder
	cmd := exec.CommandContext(ctx, "git", "bundle", "create", "-q", "-", revs)
	cmd.Dir, cmd.Stdout, cmd.Stderr = repoDir, out, &stderr
	cmd.Env = append(os.Environ(), hostGitCmdEnv(repoDir)...)
	if err := cmd.Run(); err != nil && !out.over {
		return false, fmt.Errorf("git bundle: %v: %s", err, stderr.String())
	}
	return out.over, nil
}

// heldBundle is the job's bundle and the commit it applies to ("" for none).
func (g GitPipelineExecutor) heldBundle(job string) (path, fork string) {
	found, _ := filepath.Glob(filepath.Join(g.heldDir("held-work"), job+"@*.bundle"))
	if g.JobsDir == "" || len(found) == 0 {
		return "", ""
	}
	_, fork, _ = strings.Cut(strings.TrimSuffix(filepath.Base(found[0]), ".bundle"), "@")
	return found[0], fork
}

// restoreHeld checks a held bundle out on a fresh clone in repo.
func restoreHeld(ctx context.Context, repo, askpass, cloneURL, bundle, fork string) error {
	if _, err := runGit(ctx, filepath.Dir(repo), askpass, "clone", "-q", cloneURL, repo); err != nil {
		return fmt.Errorf("git clone of %s failed", cloneURL)
	}
	// The branch the work was made on may be gone, so ask for its commit. A
	// forge may refuse that; the clone usually has it, and the bundle's fetch
	// fails below when it does not.
	_, _ = runGit(ctx, repo, askpass, "fetch", "-q", "origin", fork)
	for _, args := range [][]string{
		{"config", "user.name", "Vapula Bot"}, {"config", "user.email", "vapula@localhost"},
		{"fetch", "-q", bundle, heldRef}, {"checkout", "-q", "FETCH_HEAD"},
	} {
		if out, err := runGit(ctx, repo, askpass, args...); err != nil {
			return fmt.Errorf("git %s: %s", args[0], out)
		}
	}
	return nil
}

// PruneHeld removes bundles past 14 days, and the oldest beyond 100 bundles
// or 1 GB in all.
func (g GitPipelineExecutor) PruneHeld(now time.Time) {
	if g.JobsDir == "" {
		return
	}
	root := g.heldDir("held-work")
	entries, _ := os.ReadDir(root)
	var held []os.FileInfo
	for _, e := range entries {
		st, err := e.Info()
		switch {
		case err != nil:
		case strings.HasSuffix(e.Name(), ".bundle"):
			held = append(held, st)
		case strings.HasSuffix(e.Name(), ".tmp") && now.Sub(st.ModTime()) > time.Hour:
			_ = os.Remove(filepath.Join(root, e.Name())) // a crash left it half-written
		}
	}
	sort.Slice(held, func(i, j int) bool { return held[i].ModTime().After(held[j].ModTime()) })
	var total int64
	for i, st := range held {
		total += st.Size()
		if i < heldKeep && total <= heldTotalBytes && now.Sub(st.ModTime()) < heldMaxAge {
			continue
		}
		if p := filepath.Join(root, st.Name()); os.Remove(p) == nil {
			fmt.Printf("vapulad: removed held work %s (%d bytes, kept since %s)\n", p, st.Size(), st.ModTime().Format(time.RFC3339))
		}
	}
}

// PruneHeldDaily runs PruneHeld now and once a day until ctx ends.
func (g GitPipelineExecutor) PruneHeldDaily(ctx context.Context) {
	for {
		g.PruneHeld(time.Now())
		select {
		case <-ctx.Done():
			return
		case <-time.After(24 * time.Hour):
		}
	}
}

// HeldCheckoutDir is where an earlier vapulad kept item's whole checkout.
// Only Release still reads it; remove with that read by 2027-01-13 (vap-r628h).
func (g GitPipelineExecutor) HeldCheckoutDir(item *store.WorkItem) string {
	root := g.heldDir("held-checkouts")
	if root == "" {
		return ""
	}
	return filepath.Join(root, filepath.Base(g.namedJobDir(item)))
}
