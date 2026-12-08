package verify

import (
	"regexp"
	"strings"
)

// Outcome strictly separates environment/infra faults from candidate code failures.
type Outcome string

const (
	OutcomePass     Outcome = "pass"
	OutcomeCodeFail Outcome = "code_fail"
	OutcomeEnvError Outcome = "env_error"
	OutcomeTimeout  Outcome = "timeout"
)

var (
	reMissingModule = regexp.MustCompile(`(?i)No module named ['"]?[A-Za-z0-9_.-]+`)
	reNetworkFault  = regexp.MustCompile(`(?i)EAI_AGAIN|ENOTFOUND|ECONNREFUSED|Could not resolve host|Temporary failure in name resolution|Network is unreachable|Name or service not known|Unable to load the service index`)
	reMissingTool   = regexp.MustCompile(`(?i)(command not found|executable file not found|No such file or directory.*(dotnet|pytest|npm|go|cargo))`)
	reContainerFS   = regexp.MustCompile(`(?i)(mkdir: cannot create directory.*Permission denied|Read-only file system)`)
	reMissingSysLib = regexp.MustCompile(`(?i)(The system library .* was not found|pkg-config.*not found|cannot find -l[A-Za-z0-9_+-]+|fatal error: [A-Za-z0-9_/.-]+\.h: No such file or directory)`)
)

// ClassifyFailure inspects exit code and output so missing dependencies, toolchains,
// or network errors are NEVER misclassified as candidate code bugs.
func ClassifyFailure(exitCode int, execOutcome, output string, setupFailed bool) (Outcome, string) {
	if execOutcome == "timeout" || exitCode == 124 {
		return OutcomeTimeout, "verification command timed out"
	}
	if setupFailed || execOutcome == "infra_error" {
		return OutcomeEnvError, firstLine(output, "verify environment setup failed")
	}
	if exitCode == 0 {
		return OutcomePass, ""
	}
	if exitCode == 127 || reMissingTool.MatchString(output) {
		return OutcomeEnvError, "missing toolchain or binary in verify image: " + firstLine(output, "exit 127")
	}
	if reMissingModule.MatchString(output) {
		return OutcomeEnvError, "missing dependency in verify environment: " + reMissingModule.FindString(output)
	}
	if reNetworkFault.MatchString(output) {
		return OutcomeEnvError, "offline verify attempted network access: " + reNetworkFault.FindString(output)
	}
	if reContainerFS.MatchString(output) {
		return OutcomeEnvError, "verify container filesystem/permission fault: " + firstLine(output, "permission denied")
	}
	if reMissingSysLib.MatchString(output) {
		return OutcomeEnvError, "missing system library or header in verify image: " + reMissingSysLib.FindString(output)
	}
	return OutcomeCodeFail, firstLine(output, "verify command failed")
}

// IsStaticArcOnlyDiff reports whether every changed file is an arc registry/doc file.
func IsStaticArcOnlyDiff(changedFiles []string) bool {
	if len(changedFiles) == 0 {
		return false
	}
	for _, f := range changedFiles {
		clean := strings.TrimPrefix(strings.TrimSpace(f), "./")
		isC4 := strings.HasPrefix(clean, "architecture/") && strings.HasSuffix(clean, ".c4")
		if clean != ".arch/registry.yaml" && clean != "ARCHITECTURE.md" && !isC4 {
			return false
		}
	}
	return true
}

func firstLine(s, fallback string) string {
	for _, line := range strings.Split(s, "\n") {
		if t := strings.TrimSpace(line); t != "" {
			if len(t) > 200 {
				return t[:200]
			}
			return t
		}
	}
	return fallback
}
