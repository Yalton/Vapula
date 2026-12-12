package scheduler

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
)

// Job PRs often conflict only in the blocks arc generates: the architecture
// map's file and symbol counts change with every PR (vap-1qr6). Such a
// rebase is finished here instead of being left for the owner (vap-h959).
// The base's version of each such file is taken, and arc then rewrites its
// generated block in the job's worker container, from the rebased tree.

// arcBlock is the markers around what arc writes in one kind of file:
// `arc sync` in architecture/*.c4, `arc render` in ARCHITECTURE.md. Text
// outside them is hand-written and arc keeps it.
type arcBlock struct{ begin, end string }

var (
	likeC4Block   = arcBlock{"// arc:likec4:begin", "// arc:likec4:end"}
	renderedBlock = arcBlock{"<!-- arc:begin -->", "<!-- arc:end -->"}
)

// arcBlockOf is the block arc generates in path, if it generates one there.
// Any other file is never resolved, even one that quotes the markers (a
// test fixture, say).
func arcBlockOf(path string) (arcBlock, bool) {
	switch {
	case path == "ARCHITECTURE.md":
		return renderedBlock, true
	case filepath.Dir(path) == "architecture" && strings.HasSuffix(path, ".c4"):
		return likeC4Block, true
	}
	return arcBlock{}, false
}

// regenerateArchCommand rewrites arc's generated blocks in a checkout. The
// snapshot push is off: the job's container is not the place to publish it.
const regenerateArchCommand = "arc sync --push=false --quiet && arc render"

// archRebaseLimit bounds the conflict stops one rebase may resolve.
const archRebaseLimit = 200

// withoutArcBlock is text with its arc-generated block removed, and whether
// it had one.
func withoutArcBlock(text string, m arcBlock) (string, bool) {
	start := strings.Index(text, m.begin)
	if start < 0 {
		return text, false
	}
	end := strings.Index(text[start:], m.end)
	if end < 0 {
		return text, false
	}
	return text[:start] + text[start+end+len(m.end):], true
}

// errNotArcOnly is a rebase stop that is not only in arc's generated blocks.
var errNotArcOnly = errors.New("the conflict is not only in arc's generated architecture blocks")

// resolveArcOnlyRebase carries a stopped rebase to its end when each stop
// conflicts only in arc-generated blocks the replayed commit changed. For
// every conflicted file, the commit must have changed nothing outside the
// block (the merge base's and the commit's versions match once the block is
// removed); the base's version is then kept. Any other stop returns an
// error, and the caller aborts the rebase.
func resolveArcOnlyRebase(ctx context.Context, repoDir, askpass string) error {
	for stop := 0; stop < archRebaseLimit; stop++ {
		out, err := runGit(ctx, repoDir, askpass, "diff", "--name-only", "--diff-filter=U")
		if err != nil {
			return fmt.Errorf("list conflicted files: %v: %s", err, out)
		}
		files := strings.Fields(out)
		if len(files) == 0 {
			return errNotArcOnly
		}
		for _, f := range files {
			if !onlyArcBlockChanged(ctx, repoDir, askpass, f) {
				return fmt.Errorf("%w: %s", errNotArcOnly, f)
			}
		}
		for _, f := range files {
			if out, err := runGit(ctx, repoDir, askpass, "checkout", "--ours", "--", f); err != nil {
				return fmt.Errorf("take the base's %s: %v: %s", f, err, out)
			}
			if out, err := runGit(ctx, repoDir, askpass, "add", "--", f); err != nil {
				return fmt.Errorf("git add %s: %v: %s", f, err, out)
			}
		}
		if err := continueRebase(ctx, repoDir, askpass, "--continue"); err != nil {
			return err
		}
		if !rebaseInProgress(ctx, repoDir, askpass) {
			return nil
		}
	}
	return fmt.Errorf("the rebase stopped more than %d times", archRebaseLimit)
}

// onlyArcBlockChanged reports whether the commit being replayed changed f
// only inside its arc-generated block.
func onlyArcBlockChanged(ctx context.Context, repoDir, askpass, f string) bool {
	block, ok := arcBlockOf(f)
	if !ok {
		return false
	}
	base, err := runGit(ctx, repoDir, askpass, "show", ":1:"+f)
	if err != nil {
		return false // added on both sides, or deleted on one
	}
	theirs, err := runGit(ctx, repoDir, askpass, "show", ":3:"+f)
	if err != nil {
		return false
	}
	if _, err := runGit(ctx, repoDir, askpass, "show", ":2:"+f); err != nil {
		return false
	}
	b, okB := withoutArcBlock(base, block)
	t, okT := withoutArcBlock(theirs, block)
	return okB && okT && b == t
}

// continueRebase runs git rebase --continue (or --skip). A stop on the next
// commit's conflict is not an error: the caller resolves it. A commit left
// empty by taking the base's version is skipped.
func continueRebase(ctx context.Context, repoDir, askpass, how string) error {
	out, err := runGit(ctx, repoDir, askpass, "-c", "core.editor=true", "rebase", how)
	if err == nil || !rebaseInProgress(ctx, repoDir, askpass) || hasConflicts(ctx, repoDir, askpass) {
		return nil
	}
	if staged, _ := runGit(ctx, repoDir, askpass, "diff", "--cached", "--name-only"); staged == "" && how == "--continue" {
		return continueRebase(ctx, repoDir, askpass, "--skip")
	}
	return fmt.Errorf("git rebase %s: %v: %s", how, err, out)
}

func rebaseInProgress(ctx context.Context, repoDir, askpass string) bool {
	for _, d := range []string{"rebase-merge", "rebase-apply"} {
		p, err := runGit(ctx, repoDir, askpass, "rev-parse", "--path-format=absolute", "--git-path", d)
		if err != nil {
			continue
		}
		if st, err := os.Stat(p); err == nil && st.IsDir() {
			return true
		}
	}
	return false
}

func hasConflicts(ctx context.Context, repoDir, askpass string) bool {
	out, _ := runGit(ctx, repoDir, askpass, "diff", "--name-only", "--diff-filter=U")
	return out != ""
}

// commitRegeneratedArch commits what regenerating arc's blocks changed, if
// anything.
func commitRegeneratedArch(ctx context.Context, repoDir, askpass, baseBranch string) error {
	// Only paths that exist: git add fails on a pathspec that matches nothing.
	paths := []string{}
	for _, p := range []string{"architecture", "ARCHITECTURE.md"} {
		if _, err := os.Stat(filepath.Join(repoDir, p)); err == nil {
			paths = append(paths, p)
		}
	}
	if len(paths) == 0 {
		return nil
	}
	out, err := runGit(ctx, repoDir, askpass, append([]string{"status", "--porcelain", "--"}, paths...)...)
	if err != nil {
		return fmt.Errorf("git status: %v: %s", err, out)
	}
	if out == "" {
		return nil
	}
	if out, err := runGit(ctx, repoDir, askpass, append([]string{"add", "-A", "--"}, paths...)...); err != nil {
		return fmt.Errorf("git add the regenerated map: %v: %s", err, out)
	}
	msg := "chore(arch): regenerate the architecture map after rebasing onto " + baseBranch
	if out, err := runGit(ctx, repoDir, askpass, "commit", "-q", "-m", msg); err != nil {
		return fmt.Errorf("commit the regenerated map: %v: %s", err, out)
	}
	return nil
}
