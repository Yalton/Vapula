package scheduler

import (
	"context"
	"fmt"
	"regexp"
	"strings"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// A verify run can fail because the worker lacks something the command
// needs: a Docker daemon, a tool, or the network. No repair turn can fix
// that, since the command that runs is the base branch's, so the job stops
// after the first verify and says what is missing (vap-i355). Where the
// worker image lacks a tool or a Docker daemon, the checks of the
// repository's own CI judge the change instead (vap-7au5e).

// envSign is one kind of missing environment and how its output reads.
type envSign struct {
	re *regexp.Regexp
	// what names what is missing; %s is the first capture, when there is one.
	what string
	// afterRepair: the agent may install it in its turn, so the job stops
	// only when it is still missing after one repair turn.
	afterRepair bool
}

var envSigns = []envSign{
	{regexp.MustCompile(`(?i)(failed to connect to the docker API|cannot connect to the docker daemon|docker\.sock: connect:)`),
		"a Docker daemon (the worker has no Docker socket)", false},
	// bash, zsh, and dash or busybox sh ("sh: 1: foo: not found").
	{regexp.MustCompile(`(?m)(?:^|: )([A-Za-z0-9_.+-]+): command not found`), "the tool `%s`", true},
	{regexp.MustCompile(`(?m)^(?:/bin/)?sh: (?:\d+: )?([A-Za-z0-9_.+-]+): not found`), "the tool `%s`", true},
	{regexp.MustCompile(`(?i)(could not resolve host|temporary failure in name resolution|network is unreachable|name or service not known)`),
		"network access", false},
}

// missingEnv names what the worker lacks according to output, or "" when
// the output shows no such sign; afterRepair is the sign's.
func missingEnv(output string) (what string, afterRepair bool) {
	for _, s := range envSigns {
		m := s.re.FindStringSubmatch(output)
		if m == nil {
			continue
		}
		if strings.Contains(s.what, "%s") {
			return fmt.Sprintf(s.what, m[1]), s.afterRepair
		}
		return s.what, s.afterRepair
	}
	return "", false
}

// envBlocker is what the worker lacks when both the job's verify run and the
// base branch's run of the same command fail for it, or "". The base run is
// the proof: a sign only in the job's own output may come from its change,
// which a repair turn can undo. Without a base command the agent's tree
// picks the command, so it can fix it itself.
func (v *verifySession) envBlocker() string {
	if len(v.baseCommand) == 0 || v.basePasses || v.baseOutput == "" {
		return ""
	}
	what, afterRepair := missingEnv(v.lastOutput)
	if base, _ := missingEnv(v.baseOutput); what == "" || base != what || (afterRepair && v.repairs == 0) {
		return ""
	}
	return what
}

// envFailureSummary says in plain words why the verify run cannot pass in
// the worker and where to fix it. It is kept short: a fault bead keeps only
// the start and end of a long detail.
func (v *verifySession) envFailureSummary() string {
	return fmt.Sprintf("The verify command needs %s, which the worker lacks; it fails that way on `%s` too, so Vapula stopped repairing. "+
		"Fix the repository's verify command (verify_command in .fleet.json on `%s`) so it runs without it, or give the workers it",
		v.envMissing, v.baseBranch, v.baseBranch)
}

// ciJudges reports whether a program the worker image lacks is all that is
// wrong with the verify run: it ends as the base branch's run does. A Docker
// daemon counts (vap-v7mf: a test fell back to Docker for a missing groovy),
// the network does not.
func (v *verifySession) ciJudges() bool {
	return v.envMissing != "" && v.envMissing != "network access" && strings.HasPrefix(v.baseOutput, fmt.Sprintf("exit %d\n", v.lastExit))
}

// judgedByCI is ciJudges for a repository that has CI of its own. The forge is
// asked once a run: a second answer that differs would leave a normal title on
// a PR this job calls unmergeable.
func (g GitPipelineExecutor) judgedByCI(ctx context.Context, vs *verifySession, owner, repoName, baseBranch string) bool {
	if !vs.ciJudges() {
		return false
	}
	if vs.repoHasCI == nil {
		has := g.hasCIWorkflows(ctx, owner, repoName, baseBranch)
		vs.repoHasCI = &has
	}
	return *vs.repoHasCI
}

// unrunNote says on a PR that CI judges which command did not run.
func (v *verifySession) unrunNote() string {
	return fmt.Sprintf("The verify command `%s` could not run in the worker, which lacks %s, on `%s` too. "+
		"The repository's own checks judge this change: what the command does after that point did not run, and a real failure "+
		"that ends with the same exit code looks the same here, so only those checks would catch it.",
		shortCommand(v.commandText()), v.envMissing, v.baseBranch)
}

// envStopped ends a job whose verify run cannot pass in the worker, with its
// PR open. Short, with no output: the PR body has it (vap-i355).
func (v *verifySession) envStopped(pr adapters.PullRequest) ExecutionOutcome {
	return ExecutionOutcome{
		FinalState: store.WorkStateNeedsOwner, Phase: "verify_failed_pr_open", ErrorKind: "code_fail",
		ErrorDetail: fmt.Sprintf("%s. PR #%d is open and will not be merged.", v.failureSummary(), pr.Number),
		PRNumber:    pr.Number, PRURL: pr.URL,
	}
}

// notJudged ends a job that CI was to judge but no check passed or failed on
// its commit: it ends as without CI, and the PR is marked WIP, so no one takes
// it for a checked one.
func (g GitPipelineExecutor) notJudged(ctx context.Context, vs *verifySession, repoDir, askpass, owner, repoName, branch, baseBranch string,
	pr adapters.PullRequest, ciErr error) ExecutionOutcome {
	subjects, _ := runGit(ctx, repoDir, askpass, "log", "--reverse", "--format=%s", "origin/"+baseBranch+"..HEAD")
	title, _, _ := strings.Cut(subjects, "\n")
	err := retryWhileForgeDown(ctx, g.publishRetryWindow(), func() (e error) {
		_, e = g.Forge.OpenOrUpdatePR(ctx, owner, repoName, branch, baseBranch, "WIP: "+title, prBody(vs, false))
		return e
	})
	out := vs.envStopped(pr)
	if ciErr != nil {
		out.ErrorDetail += " The checks gave no result: " + ciErr.Error()
	}
	if err != nil {
		out.ErrorDetail += " Vapula could not mark it WIP: " + err.Error()
	}
	return out
}
