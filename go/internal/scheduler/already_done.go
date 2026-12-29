package scheduler

import (
	"context"
	"fmt"
	"regexp"
	"strings"

	"vapula.dev/vapula/internal/store"
)

// A job can find that its work is already on the default branch (vap-9jlf):
// d-363238cc6592, d-d93b46be0578 and d-0e2ae66ff843 each ended "blocked: No
// change made" and waited for the owner, and their Paperclip orders stayed
// open. The worker is told to name the commit that already has the work in
// .fleet-evidence/already-done.md; Vapula checks that commit is on the
// default branch and ends the job done. A claim Vapula cannot confirm stays
// with the owner as before, saying what could not be found.

const (
	alreadyDoneNote  = tryItRoot + "/already-done.md"
	alreadyDoneChars = 2000
	// PhaseAlreadyDone is a direct job whose work Vapula found on the
	// default branch at the commit the agent named.
	PhaseAlreadyDone = "already_done"
)

var alreadyDoneLine = regexp.MustCompile(`(?im)^\s*already done:\s*([0-9a-f]{7,40})\b`)

// alreadyDoneInstruction is appended to a worker's prompt with the try-it
// step.
func alreadyDoneInstruction(baseBranch string) string {
	return "\nIf you find the work is already on " + baseBranch + " and change nothing, write `" + alreadyDoneNote +
		"` with a first line\n`Already done: <commit>`, naming the commit on " + baseBranch + " that already has it, and a\n" +
		"second line saying in plain words where it is. Vapula checks that commit and ends the job done.\n"
}

// alreadyDoneClaim is the commit and note the worker wrote, or "" when it
// wrote none.
func alreadyDoneClaim(repoDir string) (commit, note string) {
	note = strings.TrimSpace(readWorkerFile(repoDir, alreadyDoneNote, alreadyDoneChars))
	m := alreadyDoneLine.FindStringSubmatch(note)
	if m == nil {
		return "", note
	}
	return strings.ToLower(m[1]), note
}

// checkAlreadyDone returns the outcome for a direct job whose worker changed
// nothing and claimed the work is already there: done when the named commit
// is on origin/baseBranch, else blocked for the owner with the agent's answer
// and what could not be confirmed. ok is false when the worker made no
// claim.
func checkAlreadyDone(ctx context.Context, repoDir, askpass, baseBranch, answer string) (ExecutionOutcome, bool) {
	commit, note := alreadyDoneClaim(repoDir)
	if commit == "" {
		return ExecutionOutcome{}, false
	}
	why := strings.TrimSpace(alreadyDoneLine.ReplaceAllString(note, ""))
	full, err := runGit(ctx, repoDir, askpass, "rev-parse", "--verify", "--quiet", commit+"^{commit}")
	full = strings.TrimSpace(full)
	if err == nil && full != "" {
		if _, aerr := runGit(ctx, repoDir, askpass, "merge-base", "--is-ancestor", full, "origin/"+baseBranch); aerr == nil {
			detail := fmt.Sprintf("Already done on %s at %s.", baseBranch, shortSHA(full))
			if why != "" {
				detail += " " + why
			}
			return ExecutionOutcome{FinalState: store.WorkStateDone, Phase: PhaseAlreadyDone, ErrorDetail: detail}, true
		}
	}
	detail := fmt.Sprintf("No change made. The agent said the work is already on %s at %s, but Vapula could not find that commit on %s.", baseBranch, commit, baseBranch)
	if answer != "" {
		detail += " The agent said: " + answer
	}
	return ExecutionOutcome{FinalState: store.WorkStateBlocked, Phase: PhaseNoChangeNeeded, ErrorDetail: detail}, true
}
