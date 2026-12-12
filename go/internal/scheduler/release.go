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
// on from it by hand. The work is the checkout the job left in
// held-checkouts (holdCheckout); a job that left none has nothing to release.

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

// Release pushes the work item's held checkout to
// vapula/released/<threadID>-<sha8> and returns the branch. An error other
// than ErrNothingToRelease or ErrReleaseRefused means nothing was pushed.
func (g GitPipelineExecutor) Release(ctx context.Context, item *store.WorkItem, threadID string) (string, error) {
	if item.ErrorKind == "tamper" {
		return "", ErrReleaseRefused
	}
	repo := g.HeldCheckoutDir(item)
	if repo == "" {
		return "", ErrNothingToRelease
	}
	if st, err := os.Stat(filepath.Join(repo, ".git")); err != nil || !st.IsDir() {
		return "", ErrNothingToRelease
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
	status, err := runGit(ctx, repo, askpass, "status", "--porcelain")
	if err != nil {
		return "", fmt.Errorf("git status: %s", status)
	}
	if status != "" {
		if out, err := runGit(ctx, repo, askpass, "add", "-A"); err != nil {
			return "", fmt.Errorf("git add: %s", out)
		}
		if out, err := runGit(ctx, repo, askpass, "commit", "-q", "-m", "Vapula: unpublished work of "+threadID); err != nil {
			return "", fmt.Errorf("git commit: %s", out)
		}
	}
	sha, err := runGit(ctx, repo, askpass, "rev-parse", "HEAD")
	if err != nil {
		return "", fmt.Errorf("git rev-parse: %s", sha)
	}
	// A HEAD some branch of the forge already holds is no new work.
	if on, err := runGit(ctx, repo, askpass, "branch", "-r", "--contains", sha); err == nil && strings.TrimSpace(on) != "" {
		return "", ErrNothingToRelease
	}
	branch := ReleaseBranchPrefix + sanitizeName(threadID) + "-" + sha[:8]
	if out, err := runGit(ctx, repo, askpass, "push", "origin", sha+":refs/heads/"+branch); err != nil {
		return "", fmt.Errorf("git push: %s", out)
	}
	return branch, nil
}

// HeldCheckoutDir is where holdCheckout keeps item's checkout ("" without a
// JobsDir).
func (g GitPipelineExecutor) HeldCheckoutDir(item *store.WorkItem) string {
	root := g.heldCheckoutsDir()
	if root == "" {
		return ""
	}
	return filepath.Join(root, filepath.Base(g.namedJobDir(item)))
}
