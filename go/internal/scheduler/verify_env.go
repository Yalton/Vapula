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
