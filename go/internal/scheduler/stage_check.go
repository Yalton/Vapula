package scheduler

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"strings"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/intake"
	"vapula.dev/vapula/internal/store"
)

// checkAndPublish collects what the agent's run left, checks it once more if
// needed, and publishes it.
func (g GitPipelineExecutor) checkAndPublish(ctx context.Context, item *store.WorkItem, js *jobState, vs *verifySession,
	repoDir, askpass string, hRes harnesses.RunResult) ExecutionOutcome {
	if stopped(ctx) {
		return stoppedOutcome(ExecutionOutcome{})
	}
	// An idle stop still has the worker's changes on disk: collect and
	// verify them like a completed run.
	stoppedByLimit := hRes.Outcome == harnesses.OutcomeIdleTimeout
	if hRes.Outcome != harnesses.OutcomeCompleted && !stoppedByLimit {
		return workerFailureOutcome(hRes)
	}

	hasDirty, hasCommits, _, gerr := collectChangedFiles(ctx, repoDir, askpass, js.BaseBranch)
	if gerr != nil {
		return ExecutionOutcome{FinalState: store.WorkStateFailed, Phase: "no_changes", ErrorKind: "git", ErrorDetail: gerr.Error()}
	}
	if !hasDirty && !hasCommits {
		if stoppedByLimit {
			return workerFailureOutcome(hRes)
		}
		return noChangesOutcome(repoDir, js.Prompt, item.Repo)
	}
	if stoppedByLimit || vs.state == verifyNotRun {
		vs.finalCheck(ctx, js.IdleTimeout)
	}
	if vs.state == verifyOOM {
		return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "worker_oom", ErrorKind: string(harnesses.OutcomeOOM),
			ErrorDetail: "the verify command was killed at the worker container's " + harnesses.WorkerMemoryLimit + " memory limit"}
	}
	vs.setStage(stagePublish)
	return g.publishWork(ctx, item, vs, repoDir, askpass, js.ForgeOwner, js.RepoName, js.Branch, js.BaseBranch, js.Title, js.ThreadID)
}

func collectChangedFiles(ctx context.Context, repoDir, askpass, baseBranch string) (hasDirty, hasCommits bool, changed []string, err error) {
	statusOut, serr := runGit(ctx, repoDir, askpass, "status", "--porcelain")
	if serr != nil {
		return false, false, nil, fmt.Errorf("%s", statusOut)
	}
	hasDirty = strings.TrimSpace(statusOut) != ""
	aheadOut, _ := runGit(ctx, repoDir, askpass, "rev-list", "--count", "origin/"+baseBranch+"..HEAD")
	hasCommits = strings.TrimSpace(aheadOut) != "" && strings.TrimSpace(aheadOut) != "0"
	changed = parsePorcelainPaths(statusOut)
	if !hasDirty && hasCommits {
		if diffOut, derr := runGit(ctx, repoDir, askpass, "diff", "--name-only", "origin/"+baseBranch+"..HEAD"); derr == nil {
			for _, line := range strings.Split(diffOut, "\n") {
				if f := strings.TrimSpace(line); f != "" {
					changed = append(changed, f)
				}
			}
		}
	}
	return hasDirty, hasCommits, changed, nil
}

func parsePorcelainPaths(statusOut string) []string {
	var paths []string
	for _, line := range strings.Split(statusOut, "\n") {
		trimmed := strings.TrimSpace(line)
		if trimmed == "" {
			continue
		}
		fields := strings.Fields(trimmed)
		if len(fields) < 2 {
			continue
		}
		p := strings.Trim(fields[len(fields)-1], `"`)
		if p != "" {
			paths = append(paths, p)
		}
	}
	return paths
}

// noChangesOutcome reports a worker that changed nothing; when none of the
// files the bead names exist, it says the bead may be in the wrong repository.
func noChangesOutcome(repoDir, prompt, repo string) ExecutionOutcome {
	missing := missingNamedFiles(repoDir, prompt)
	if len(missing) == 0 {
		return ExecutionOutcome{FinalState: store.WorkStateFailed, Phase: "no_changes", ErrorKind: "no_changes", ErrorDetail: "worker exited without modifying any files"}
	}
	verb := "do"
	if len(missing) == 1 {
		verb = "does"
	}
	return ExecutionOutcome{FinalState: store.WorkStateFailed, Phase: "no_changes", ErrorKind: "files_missing",
		ErrorDetail: fmt.Sprintf("no changes: the bead names %s, which %s not exist in %s; it may belong to another repository", strings.Join(missing, ", "), verb, repo)}
}

// missingNamedFiles returns the files a bead names that are absent from the
// checkout, when every named file is absent (a bead sent to the wrong repo).
// Files the bead may have meant to create are mixed with existing ones in a
// right-repo bead, so any present file means nothing is reported.
func missingNamedFiles(repoDir, text string) []string {
	var missing []string
	for _, key := range intake.ExtractFileLockKeys("", text) {
		p := strings.TrimPrefix(key, "repo:path::")
		if _, err := os.Stat(filepath.Join(repoDir, p)); err == nil {
			return nil
		}
		missing = append(missing, p)
	}
	return missing
}
