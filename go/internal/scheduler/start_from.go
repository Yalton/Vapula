package scheduler

import (
	"context"
	"fmt"
	"strings"

	"vapula.dev/vapula/internal/store"
)

// startFromBranch puts the job's branch on the head of from, a branch of the
// job's repository named by the operator or the submitter (vap-oedy).
// vapulad fetches it with its forge access, because the worker has none. The
// job branch is pushed at once and the commit recorded as saved work, so a
// later attempt continues from it as from any saved work. problem says what
// went wrong.
func (g GitPipelineExecutor) startFromBranch(ctx context.Context, item *store.WorkItem, repoDir, askpass, branch, from string) (problem string) {
	if strings.HasPrefix(from, "-") || strings.Contains(from, "..") {
		return fmt.Sprintf("start_from %q is not a valid branch name", from)
	}
	if out, err := g.gitToForge(ctx, repoDir, askpass, "fetch", "-q", "origin", "+refs/heads/"+from+":refs/remotes/origin/"+from); err != nil {
		return fmt.Sprintf("could not fetch the start_from branch %s: %s", from, strings.TrimSpace(out))
	}
	if out, err := runGit(ctx, repoDir, askpass, "checkout", "-q", "-B", branch, "refs/remotes/origin/"+from); err != nil {
		return fmt.Sprintf("could not start %s from %s: %s", branch, from, strings.TrimSpace(out))
	}
	if out, err := g.gitToForge(ctx, repoDir, askpass, "push", "-q", "--force", "origin", "HEAD:refs/heads/"+branch); err != nil {
		return fmt.Sprintf("could not push %s at the head of %s: %s", branch, from, strings.TrimSpace(out))
	}
	sha, err := runGit(ctx, repoDir, askpass, "rev-parse", "HEAD")
	if err != nil {
		return "could not read the start_from commit: " + strings.TrimSpace(sha)
	}
	sha = strings.TrimSpace(sha)
	if g.Store != nil {
		if err := g.Store.StartedFrom(ctx, item.ID, sha); err != nil {
			return "could not record the start_from commit: " + err.Error()
		}
		item.PayloadJSON = store.WithSavedWork(item.PayloadJSON, sha) // this attempt's copy too
	}
	return ""
}
