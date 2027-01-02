package scheduler

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// Releasing a chat (vap-dqju.5): the owner ends a stopped direct job by
// having its unpublished work pushed to a branch of its own, so they can go
// on from it by hand. The work is the bundle the job left in held-work
// (holdWork), or a checkout an earlier vapulad kept; a job that left neither
// has nothing to release.

// ReleaseBranchPrefix starts every branch a release pushes.
const ReleaseBranchPrefix = "vapula/released/"

var (
	// ErrNothingToRelease: the job left no checkout, or no change in it that
	// the forge does not already have.
	ErrNothingToRelease = errors.New("this chat has no unpublished work on the Vapula host to release")
	// ErrReleaseRefused: a guard stopped the job's change, and pushing it
	// would let the forge's CI run it.
	ErrReleaseRefused = errors.New("a guard stopped this job's change, so it is not pushed; look at the checkout on the Vapula host instead")
)

// Release pushes the work item's held work to
// vapula/released/<threadID>-<sha8> and returns the branch. An error other
// than ErrNothingToRelease or ErrReleaseRefused means nothing was pushed.
func (g GitPipelineExecutor) Release(ctx context.Context, item *store.WorkItem, threadID string) (string, error) {
	if item.ErrorKind == "tamper" {
		return "", ErrReleaseRefused
	}
	bundle, fork := g.heldBundle(filepath.Base(g.namedJobDir(item)))
	repo := g.HeldCheckoutDir(item)
	if bundle == "" {
		if st, err := os.Stat(filepath.Join(repo, ".git")); repo == "" || err != nil || !st.IsDir() {
			if g.Store != nil { // the record says what became of the work
				if kept := g.Store.ThreadKept(ctx, threadID); kept != "" {
					return "", fmt.Errorf("%w (%s)", ErrNothingToRelease, kept)
				}
			}
			return "", ErrNothingToRelease
		}
	}
	target, err := adapters.ParseRepoTarget(item.Repo, g.ForgeURL, g.ForgeToken, g.GitHubToken)
	if err != nil {
		return "", err
	}
	// The credentials stay outside the checkout, whose files the agent wrote.
	tmp, err := os.MkdirTemp("", "vapula-release-")
	if err != nil {
		return "", err
	}
	defer os.RemoveAll(tmp)
	askpass, err := writeAskPass(tmp, target.GitUser, target.GitToken)
	if err != nil {
		return "", err
	}
	// Everything not on the forge goes out as one commit, after the same
	// cleanup and guards a published change gets (publishWork): a job
	// stopped mid-run never reached them.
	if bundle != "" {
		repo = filepath.Join(tmp, "repo")
		if err := g.restoreHeld(ctx, repo, askpass, target.CloneURL, bundle, fork); err != nil {
			return "", err
		}
		if err := g.markRestored(ctx, item, target, repo, askpass, fork); err != nil {
			return "", err
		}
	}
	// The job's broker grant was revoked when it ended, so no secret of its
	// own is left to look for; sign-in files and tokens still are.
	_, leftOut, err := stageWork(ctx, repo, askpass, 0, nil)
	if err != nil {
		return "", err
	}
	if leftOut != "" {
		return "", fmt.Errorf("%w (%s)", ErrReleaseRefused, leftOut)
	}
	if staged, err := runGit(ctx, repo, askpass, "diff", "--cached", "--name-only", "HEAD"); err != nil {
		return "", fmt.Errorf("git diff: %s", staged)
	} else if strings.TrimSpace(staged) == "" {
		return "", ErrNothingToRelease
	}
	if stop, ok := tamperOutcome(ctx, repo); !ok {
		return "", fmt.Errorf("%w (%s)", ErrReleaseRefused, stop.ErrorDetail)
	}
	if out, err := runGit(ctx, repo, askpass, "commit", "-q", "-m", "Vapula: unpublished work of "+threadID); err != nil {
		return "", fmt.Errorf("git commit: %s", out)
	}
	sha, err := runGit(ctx, repo, askpass, "rev-parse", "HEAD")
	if err != nil {
		return "", fmt.Errorf("git rev-parse: %s", sha)
	}
	branch := ReleaseBranchPrefix + sanitizeName(threadID) + "-" + sha[:8]
	if out, err := runGit(ctx, repo, askpass, "push", "origin", sha+":refs/heads/"+branch); err != nil {
		return "", fmt.Errorf("git push: %s", out)
	}
	if bundle != "" {
		_ = os.Remove(bundle) // the forge holds it now
		g.recordKept(ctx, item.ID, "The unpublished work was pushed to branch "+branch+"; the bundle is removed from the Vapula host.")
	}
	return branch, nil
}

// forkPoint is the newest commit of HEAD's history that the forge already
// has: HEAD itself when the job committed nothing of its own.
func forkPoint(ctx context.Context, repo, askpass string) (string, error) {
	local, err := runGit(ctx, repo, askpass, "rev-list", "--reverse", "HEAD", "--not", "--remotes")
	if err != nil {
		return "", fmt.Errorf("git rev-list: %s", local)
	}
	oldest := strings.Fields(local)
	if len(oldest) == 0 {
		return "HEAD", nil
	}
	parent, err := runGit(ctx, repo, askpass, "rev-parse", "--verify", "-q", oldest[0]+"^")
	if err != nil {
		return "", fmt.Errorf("the job's first commit has no parent the forge holds: %s", parent)
	}
	return strings.TrimSpace(parent), nil
}
