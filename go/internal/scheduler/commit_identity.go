package scheduler

import (
	"cmp"
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"unicode"

	"vapula.dev/vapula/internal/store"
)

// The author and committer of vapulad's commits for a project that names none.
const (
	defaultCommitName  = "Vapula Bot"
	defaultCommitEmail = "vapula@noreply.localhost"
)

// commitAuthorKey is the .fleet.json object {"name", "email"} in which a
// project names the sender of Vapula's commits.
const commitAuthorKey = "commit_author"

// commitAuthor is the sender fleetJSON names, Vapula's own where it names
// none. A file that may name one but cannot be read that way is an error: a
// commit under the wrong address cannot be taken back from a public project.
func commitAuthor(fleetJSON string) (name, email string, err error) {
	var fj struct {
		CommitAuthor *struct{ Name, Email string } `json:"commit_author"`
	}
	if err := json.Unmarshal([]byte(fleetJSON), &fj); err != nil {
		if strings.Contains(fleetJSON, commitAuthorKey) {
			return "", "", fmt.Errorf(".fleet.json names %s but is not valid: %w", commitAuthorKey, err)
		}
		return defaultCommitName, defaultCommitEmail, nil
	}
	if fj.CommitAuthor == nil {
		return defaultCommitName, defaultCommitEmail, nil
	}
	email = strings.TrimSpace(fj.CommitAuthor.Email)
	if !strings.Contains(email, "@") || strings.ContainsAny(email, "<>") || strings.ContainsFunc(email, unicode.IsSpace) {
		return "", "", fmt.Errorf(".fleet.json %s.email is not an address: %q", commitAuthorKey, email)
	}
	return cmp.Or(strings.TrimSpace(fj.CommitAuthor.Name), defaultCommitName), email, nil
}

// setCommitIdentity sets who repoDir's commits are from, as .fleet.json at
// defaultRef says: the project's default branch, never the branch under work.
// "" takes Vapula's own sender, for a checkout that is never published.
func setCommitIdentity(ctx context.Context, repoDir, askpass, defaultRef string) error {
	fleetJSON := "{}"
	if defaultRef != "" {
		listed, err := runGit(ctx, repoDir, askpass, "ls-tree", "--name-only", defaultRef, "--", ".fleet.json")
		if err != nil {
			return fmt.Errorf("read .fleet.json of the default branch: %s", listed)
		}
		if listed != "" {
			if fleetJSON, err = runGit(ctx, repoDir, askpass, "show", defaultRef+":.fleet.json"); err != nil {
				return fmt.Errorf("read .fleet.json of the default branch: %s", fleetJSON)
			}
		}
	}
	name, email, err := commitAuthor(fleetJSON)
	if err != nil {
		return err
	}
	for _, kv := range [][2]string{{"user.name", name}, {"user.email", email}} {
		if out, err := runGit(ctx, repoDir, askpass, "config", kv[0], kv[1]); err != nil {
			return fmt.Errorf("git config %s: %s", kv[0], out)
		}
	}
	return nil
}

// setJobCommitIdentity is setCommitIdentity for a job's fresh checkout, which
// may be of another branch than the default one. An outcome with a state ends
// the job.
func (g GitPipelineExecutor) setJobCommitIdentity(ctx context.Context, repoDir, askpass, defaultBranch string, published bool) ExecutionOutcome {
	ref := ""
	if published {
		// No --depth: a new shallow tip would cut the job's history from its base.
		err := retryWhileForgeDown(ctx, g.startRetryWindow(), func() error {
			return gitOp(runGit(ctx, repoDir, askpass, "fetch", "-q", "origin", "refs/heads/"+defaultBranch))
		})
		if forgeDown(err) {
			return ExecutionOutcome{FinalState: store.WorkStateQueued, Phase: PhaseForgeUnavailable, ErrorKind: "forge_unavailable", ErrorDetail: "fetch the default branch: " + err.Error()}
		}
		if err != nil {
			return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "commit_author", ErrorKind: "commit_author", ErrorDetail: "fetch the default branch: " + err.Error()}
		}
		ref = "FETCH_HEAD"
	}
	if err := setCommitIdentity(ctx, repoDir, askpass, ref); err != nil {
		return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "commit_author", ErrorKind: "commit_author", ErrorDetail: err.Error()}
	}
	return ExecutionOutcome{}
}
