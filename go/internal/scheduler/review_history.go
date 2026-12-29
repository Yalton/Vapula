package scheduler

import (
	"context"
	"fmt"
	"strconv"
)

// A job's checkout is a shallow clone of its base branch (stage_start.go),
// so after the base moves on, the review's "origin/<base>...<head>" diff can
// fail with "no merge base" although the forge has one (homelab-ops PR 115,
// vap-oz4l). reviewHistory deepens the checkout until the two meet, and
// fetches the whole history as a last resort.

// reviewDeepenSteps are the --deepen amounts tried before --unshallow.
var reviewDeepenSteps = []int{50, 500}

// reviewHistory makes sure the checkout in repoDir holds a merge base of
// origin/base and head. It returns an error only when the history could not
// be fetched (the forge is down or refused) or no merge base exists at all.
func reviewHistory(ctx context.Context, repoDir, askpass, base, head string) error {
	if hasMergeBase(ctx, repoDir, askpass, base, head) {
		return nil
	}
	refspec := "+refs/heads/" + base + ":refs/remotes/origin/" + base
	for _, n := range reviewDeepenSteps {
		if !isShallow(ctx, repoDir, askpass) {
			break
		}
		if err := gitOp(runGit(ctx, repoDir, askpass, "fetch", "-q", "--deepen="+strconv.Itoa(n), "origin", refspec)); err != nil {
			return fmt.Errorf("fetching more history of %s: %w", base, err)
		}
		if hasMergeBase(ctx, repoDir, askpass, base, head) {
			return nil
		}
	}
	if isShallow(ctx, repoDir, askpass) {
		if err := gitOp(runGit(ctx, repoDir, askpass, "fetch", "-q", "--unshallow", "origin", refspec)); err != nil {
			return fmt.Errorf("fetching the whole history of %s: %w", base, err)
		}
	}
	if hasMergeBase(ctx, repoDir, askpass, base, head) {
		return nil
	}
	return fmt.Errorf("origin/%s and %s have no common history", base, shortSHA(head))
}

func hasMergeBase(ctx context.Context, repoDir, askpass, base, head string) bool {
	_, err := runGit(ctx, repoDir, askpass, "merge-base", "origin/"+base, head)
	return err == nil
}

func isShallow(ctx context.Context, repoDir, askpass string) bool {
	out, err := runGit(ctx, repoDir, askpass, "rev-parse", "--is-shallow-repository")
	return err == nil && out == "true"
}
