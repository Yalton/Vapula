package scheduler

import (
	"fmt"
	"regexp"
	"strings"
)

// A verify run can fail because the worker lacks something the command
// needs: a Docker daemon, a tool, or the network. No repair turn can fix
// that, since the command that runs is the base branch's, so the job stops
// after the first verify and says what is missing (vap-i355).

// envSign is one kind of missing environment and how its output reads.
type envSign struct {
	re *regexp.Regexp
	// what names what is missing; %s is the first capture, when there is one.
	what string
}

var envSigns = []envSign{
	{regexp.MustCompile(`(?i)(failed to connect to the docker API|cannot connect to the docker daemon|docker\.sock: connect:)`),
		"a Docker daemon (the worker has no Docker socket)"},
	// bash, zsh, and dash or busybox sh ("sh: 1: foo: not found").
	{regexp.MustCompile(`(?m)(?:^|: )([A-Za-z0-9_.+-]+): command not found`), "the tool `%s`"},
	{regexp.MustCompile(`(?m)^(?:/bin/)?sh: (?:\d+: )?([A-Za-z0-9_.+-]+): not found`), "the tool `%s`"},
	{regexp.MustCompile(`(?i)(could not resolve host|temporary failure in name resolution|network is unreachable|name or service not known)`),
		"network access"},
}

// missingEnv names what the worker lacks according to output, or "" when
// the output shows no such sign.
func missingEnv(output string) string {
	for _, s := range envSigns {
		m := s.re.FindStringSubmatch(output)
		if m == nil {
			continue
		}
		if strings.Contains(s.what, "%s") {
			return fmt.Sprintf(s.what, m[1])
		}
		return s.what
	}
	return ""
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
	what := missingEnv(v.lastOutput)
	if what == "" || missingEnv(v.baseOutput) != what {
		return ""
	}
	return what
}

// envFailureSummary says in plain words why the verify run cannot pass in
// the worker and where to fix it.
func (v *verifySession) envFailureSummary() string {
	return fmt.Sprintf("The verify command `%s` cannot pass in the worker: it needs %s, which the worker does not have, "+
		"and it fails the same way on the base branch `%s`. No repair turns were run. "+
		"Fix the repository's verify command (verify_command in .fleet.json on `%s`) so it does not need that, "+
		"or give the workers what it needs",
		shortCommand(v.commandText()), v.envMissing, v.baseBranch, v.baseBranch)
}
