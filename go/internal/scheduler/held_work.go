package scheduler

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"

	"vapula.dev/vapula/internal/ownertext"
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
	heldMaxBytes int64 = 50 << 20 // one job's kept work
	heldMaxFile  int64 = 10 << 20 // one file in it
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
	return g.JobsDir != "" && hostGitEnv(filepath.Join(dir, "repo")) != nil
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
// With maxFile above 0 every file larger than that is left out.
// note names what was left out, for the job's record.
func stageWork(ctx context.Context, repoDir, askpass string, maxFile int64, secrets []string) (fork, note string, err error) {
	// vapulad's own git may have been killed mid-command (runJob does the same).
	_ = os.Remove(filepath.Join(hostGitDir(repoDir), "index.lock"))
	_ = os.Remove(filepath.Join(repoDir, reviewResultFile))
	removeTryItEvidence(repoDir)
	if fork, err = forkPoint(ctx, repoDir, askpass); err != nil {
		return "", "", err
	}
	if fork, err = runGit(ctx, repoDir, askpass, "rev-parse", "--verify", fork); err != nil {
		return "", "", fmt.Errorf("git rev-parse: %s", fork)
	}
	if out, err := runGit(ctx, repoDir, askpass, "reset", "-q", "--soft", fork); err != nil {
		return "", "", fmt.Errorf("git reset: %s", out)
	}
	dropCoreDumps(ctx, repoDir, askpass)
	dropNestedRepos(ctx, repoDir, askpass)
	// What git cannot read is named, and the rest is still taken. For a
	// folder it only warns, and succeeds.
	if out, err := stageJobChanges(ctx, repoDir, askpass); err != nil || strings.Contains(out, "could not open directory") {
		note = " Not all of it could be read: " + out + "."
	}
	// Before the scan: a huge file makes the diff itself fail.
	if maxFile > 0 {
		names, err := gitStdout(ctx, repoDir, "diff", "--cached", "--name-only", "--no-renames", "-z", "HEAD")
		if err != nil {
			return "", "", err
		}
		var large []string
		for _, f := range strings.Split(names, "\x00") {
			if st, err := os.Lstat(filepath.Join(repoDir, f)); f == "" || err != nil || st.Size() <= maxFile {
				continue
			}
			if out, err := runGit(ctx, repoDir, askpass, "reset", "-q", "HEAD", "--", ":(literal)"+f); err != nil {
				return "", "", fmt.Errorf("git reset: %s", out)
			}
			large = append(large, f)
		}
		if len(large) > 0 {
			note += fmt.Sprintf(" Left out because they are over %d bytes: %s.", maxFile, fileList(large, secrets))
		}
	}
	dropped, err := stagedCredentialLeaks(ctx, repoDir, secrets)
	if err != nil {
		return "", "", err
	}
	for _, f := range dropped {
		if out, err := runGit(ctx, repoDir, askpass, "reset", "-q", "HEAD", "--", ":(literal)"+f); err != nil {
			return "", "", fmt.Errorf("git reset: %s", out)
		}
	}
	if left, err := stagedCredentialLeaks(ctx, repoDir, secrets); err != nil || len(left) > 0 {
		return "", "", fmt.Errorf("a credential could not be taken out of the change (%v)", err)
	}
	if len(dropped) > 0 {
		note += " Left out because they hold a credential: " + fileList(dropped, secrets) + "."
	}
	return fork, strings.TrimSpace(redact(note, secrets)), nil
}

// jobSecrets are the job's own credentials, which must not leave it: its
// broker grant and, while a review runs, the reviewer's.
func jobSecrets(js *jobState) []string {
	secrets := []string{js.BrokerToken}
	if js.Review != nil {
		secrets = append(secrets, js.Review.GrantToken)
	}
	return secrets
}

// recordKept puts what was kept or lost on the job's thread as an event, which
// the job page and the job API show with the reason (store.ThreadReason) even
// after the job has run again.
func (g GitPipelineExecutor) recordKept(ctx context.Context, threadID, note string) {
	if g.Store == nil || threadID == "" || note == "" {
		return
	}
	body, _ := json.Marshal(map[string]string{"type": "kept", "text": note})
	_, _ = g.Store.AddEvent(context.WithoutCancel(ctx), store.ThreadEvent{ThreadID: threadID,
		EventID: fmt.Sprintf("%s%d", store.KeptEventPrefix, time.Now().UnixNano()), BodyJSON: string(body)})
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

// holdWork holds the unpublished work of the checkout in dir as a bundle,
// records what was kept and returns that sentence ("" when there was no work).
// It never fails a job.
func (g GitPipelineExecutor) holdWork(ctx context.Context, dir string, js *jobState) (note string) {
	if !g.hasCheckout(dir) {
		return ""
	}
	note, err := g.bundleWork(ctx, dir, jobSecrets(js))
	if err != nil {
		note = redact("The job's unpublished work could not be kept: "+err.Error()+".", jobSecrets(js))
	}
	if note != "" {
		note = ownertext.KeptMarker + " " + note
	}
	g.recordKept(ctx, js.ThreadID, note)
	g.PruneHeld(time.Now())
	return note
}

func (g GitPipelineExecutor) bundleWork(ctx context.Context, dir string, secrets []string) (string, error) {
	repoDir := filepath.Join(dir, "repo")
	fork, note, err := stageWork(ctx, repoDir, "", heldMaxFile, secrets)
	if err != nil {
		return "", err
	}
	names, err := gitStdout(ctx, repoDir, "diff", "--cached", "--name-only", "--no-renames", "-z", "HEAD")
	if err != nil {
		return "", err
	}
	if names == "" {
		if note != "" {
			note = "Nothing was kept of the job's unpublished work. " + note
		}
		return note, nil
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
	if out, err := runGit(ctx, repoDir, "", "bundle", "create", "-q", tmp, fork+".."+heldRef); err != nil {
		return "", fmt.Errorf("git bundle: %s", out)
	}
	st, err := os.Stat(tmp)
	if err != nil {
		return "", err
	}
	if st.Size() > heldMaxBytes {
		files := strings.Split(strings.TrimSuffix(names, "\x00"), "\x00")
		return strings.TrimSpace(fmt.Sprintf("Nothing was kept: the job's unpublished work is over the limit of %d bytes. Its files: %s. %s",
			heldMaxBytes, fileList(files, secrets), note)), nil
	}
	// The tree is in the name: each attempt's work keeps its own bundle.
	path := filepath.Join(root, filepath.Base(dir)+"@"+fork+"@"+tree+".bundle")
	if err := os.Rename(tmp, path); err != nil {
		return "", err
	}
	return strings.TrimSpace("The job's unpublished work is kept on the Vapula host in " + path + " for up to 14 days. " + note), nil
}

// heldBundle is the job's newest bundle and the commit it applies to ("" for none).
func (g GitPipelineExecutor) heldBundle(job string) (path, fork string) {
	found, _ := filepath.Glob(filepath.Join(g.heldDir("held-work"), job+"@*.bundle"))
	var newest time.Time
	for _, p := range found {
		if st, err := os.Stat(p); g.JobsDir != "" && err == nil && st.ModTime().After(newest) {
			path, newest = p, st.ModTime()
			fork = strings.Split(filepath.Base(p), "@")[1]
		}
	}
	return path, fork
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
		// So forkPoint counts it as the forge's, even with its branch gone.
		{"update-ref", "refs/remotes/held/fork", fork},
	} {
		if out, err := runGit(ctx, repo, askpass, args...); err != nil {
			return fmt.Errorf("git %s: %s", args[0], out)
		}
	}
	return nil
}

// PruneHeld removes bundles past 14 days and the oldest beyond 100, and the
// half-written ones a crash left.
func (g GitPipelineExecutor) PruneHeld(now time.Time) {
	if g.JobsDir == "" {
		return
	}
	ending := func(suffix string) func(os.DirEntry) bool {
		return func(e os.DirEntry) bool { return strings.HasSuffix(e.Name(), suffix) }
	}
	pruneOldest(g.heldDir("held-work"), heldKeep, heldMaxAge, now, ending(".bundle"))
	pruneOldest(g.heldDir("held-work"), heldKeep, time.Hour, now, ending(".tmp"))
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
