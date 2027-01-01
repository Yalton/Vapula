package scheduler

import (
	"context"
	"fmt"
	"strings"
)

// A repository the worker makes inside its checkout (git init or git clone
// into sub/) is staged by git add -A as a bare gitlink: mode 160000, no
// .gitmodules entry, none of its files. Publishing that gives the PR an
// entry nobody can check out (vap-xl72). Such repositories are left out
// of the commit and named on the PR instead. A submodule the base branch
// already tracks is not touched: only new gitlinks are dropped.

// dropNestedRepos unstages gitlinks the worker added against HEAD in
// repoDir, keeps them out of later commits, and returns their paths.
func dropNestedRepos(ctx context.Context, repoDir, askpass string) []string {
	// Stages every change except the job's scratch roots (job_scratch.go).
	_, _ = stageJobChanges(ctx, repoDir, askpass) // its failure is the caller's to report
	// Plumbing: the host's diff.ignoreSubmodules=all (git_helpers.go) hides
	// gitlinks from git diff, and --cached never reads the nested worktree.
	out, err := runGit(ctx, repoDir, askpass, "diff-index", "--cached", "--no-renames", "-z", "HEAD")
	if err != nil {
		return nil
	}
	var paths []string
	fields := strings.Split(out, "\x00")
	for i := 0; i+1 < len(fields); i += 2 {
		meta := strings.Fields(strings.TrimPrefix(fields[i], ":"))
		if len(meta) < 5 || meta[1] != "160000" || meta[0] == "160000" {
			continue
		}
		path := fields[i+1]
		// Not in HEAD, so a reset unstages it; git rm --cached refuses a
		// gitlink whose staged commit differs from HEAD and the worktree.
		if _, err := runGit(ctx, repoDir, askpass, "reset", "-q", "--", path); err != nil {
			continue
		}
		_ = excludeFromCommits(repoDir, "/"+path+"/")
		paths = append(paths, path)
	}
	return paths
}

// nestedReposNote says which repositories were left out, and why.
func nestedReposNote(paths []string) string {
	return fmt.Sprintf("a separate git repository the agent created inside the checkout (`%s`); its files are not part of this change",
		strings.Join(paths, "`, `"))
}
