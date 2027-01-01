package scheduler

import (
	"context"
	"os"
	"path/filepath"
	"strings"
)

// A job's own working notes never reach a target repository. CIT-694
// (CIT-695): the hands-on job for orchestrator-370 opened yalt/orchestrator
// PR 166 whose only change was 269 files under .scratch/ — run configs, seed
// files, a copy of another PR's tree, work-item dumps. gitleaks flagged the
// branch's contents and it was push-mirrored to GitHub before the branch was
// deleted. The job's notes called .scratch "untracked", but the commit step
// staged it anyway: the repository's .gitignore said nothing about it, and
// git add -A does not ask.
//
// Two checkout directories hold a job's own notes: .scratch (the agent's
// working space) and .fleet-evidence (the try-it record, tryit.go). They are
// kept out of every commit three ways, because a repository's .gitignore
// cannot be trusted to do it — it may say nothing about them, or a negation
// pattern in it outranks the exclude file below:
//
//   - excludeJobScratch puts both roots in the checkout's info/exclude when
//     the job starts, so status and add do not see them (in vapulad's git
//     directory, which commits, and in the worker's copy);
//   - stageJobChanges stages a checkout's changes and then unstages every
//     path under either root, whatever the .gitignore says; every site that
//     stages the worker's work goes through it;
//   - the gates that decide whether the worker changed anything read status
//     with both roots out of the pathspecs, so a change that is only job
//     scratch is no change: the job fails and opens no PR.

// jobScratchRoots are the checkout directories that hold a job's own notes.
var jobScratchRoots = []string{".scratch", tryItRoot}

// excludeJobScratch keeps both scratch roots out of the checkout's status and
// commits: the pattern goes in vapulad's git directory, which commits
// (git_helpers.go), and in the worker's copy, which the in-container clean
// uses, so neither sees it (excludeFromCommits).
func excludeJobScratch(repoDir string) error {
	for _, root := range jobScratchRoots {
		if err := excludeFromCommits(repoDir, "/"+root+"/"); err != nil {
			return err
		}
	}
	return nil
}

// stageJobChanges stages every change in the checkout except the paths under
// a job scratch root. git add -A alone stages .scratch/ when the repository
// does not ignore it (CIT-694), and a negation in the repository's .gitignore
// outranks the info/exclude entry, so the roots are unstaged after the add:
// whatever an earlier attempt's commit or the .gitignore left under them
// leaves the index, while the files stay on disk for the agent.
func stageJobChanges(ctx context.Context, repoDir, askpass string) (string, error) {
	// --ignore-errors: a file git cannot read still fails the add, but the
	// others are staged.
	added, addErr := runGit(ctx, repoDir, askpass, "add", "-A", "--ignore-errors")
	if out, err := runGit(ctx, repoDir, askpass, append([]string{"reset", "-q", "--"}, jobScratchRoots...)...); err != nil {
		return out, err
	}
	return added, addErr
}

// statusExcludingJobScratch is git status --porcelain with the scratch roots
// left out of the pathspecs: what it reports is what could be published.
func statusExcludingJobScratch(ctx context.Context, repoDir, askpass string) (string, error) {
	return runGit(ctx, repoDir, askpass, append([]string{"status", "--porcelain", "--", "."}, jobScratchPathspecs...)...)
}

// jobScratchPathspecs are the pathspec exclusions of the scratch roots.
var jobScratchPathspecs = func() []string {
	specs := make([]string, 0, len(jobScratchRoots))
	for _, root := range jobScratchRoots {
		specs = append(specs, ":(exclude,literal)"+root)
	}
	return specs
}()

// scratchNote names the roots in a job record: ".scratch/, .fleet-evidence/".
func scratchNote() string {
	roots := make([]string, len(jobScratchRoots))
	for i, root := range jobScratchRoots {
		roots[i] = root + "/"
	}
	return strings.Join(roots, ", ")
}

// onlyJobScratch reports whether every path of a porcelain status is under a
// job scratch root: the worker changed nothing that could be published.
func onlyJobScratch(paths []string) bool {
	if len(paths) == 0 {
		return false
	}
	for _, p := range paths {
		p = strings.TrimSuffix(p, "/")
		under := false
		for _, root := range jobScratchRoots {
			if p == root || strings.HasPrefix(p, root+"/") {
				under = true
				break
			}
		}
		if !under {
			return false
		}
	}
	return true
}

// existingJobScratch names the scratch roots that exist in the checkout.
func existingJobScratch(repoDir string) []string {
	var present []string
	for _, root := range jobScratchRoots {
		if st, err := os.Stat(filepath.Join(repoDir, root)); err == nil && st.IsDir() {
			present = append(present, root+"/")
		}
	}
	return present
}
