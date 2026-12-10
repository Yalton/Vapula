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
	reMissingTool   = regexp.MustCompile(`(?i)(command not found|executable file not found|No such file or directory.*\b(dotnet|pytest|npm|go|cargo)\b)`)
	reContainerFS   = regexp.MustCompile(`(?i)(mkdir: cannot create directory.*Permission denied|Read-only file system)`)
	reMissingSysLib = regexp.MustCompile(`(?i)(The system library .* was not found|pkg-config.*not found|cannot find -l[A-Za-z0-9_+-]+|fatal error: [A-Za-z0-9_/.-]+\.h: No such file or directory)`)
	// reWarningLine marks lines that only warn (pytest's PytestCacheWarning
	// about the read-only workspace, Python warnings, npm WARN): they never
	// decide the classification.
	reWarningLine = regexp.MustCompile(`(?i)(Warning:|\bWARN\b|PytestCacheWarning|warnings\.warn\(|^\s*warnings? summary)`)
	// reTestSummaryFailed matches a test runner's summary reporting failed tests.
	reTestSummaryFailed = regexp.MustCompile(`(?im)(` +
		`^=*\s*(\d+ \w+, )*\d+ failed\b.*$` + // pytest: "3 failed, 251 passed in 4.2s" / "==== 3 failed ===="
		`|^FAIL\s+\S+.*$` + // go test package line: "FAIL	vapula.dev/x	0.1s"
		`|^--- FAIL: .*$` + // go test case
		`|^Tests?:?\s+.*\d+ failed.*$` + // jest "Tests: 2 failed, 10 passed" / vitest "Tests  2 failed | 8 passed"
		`|^\s*Test Files\s+\d+ failed.*$` + // vitest
		`|^\s*Failed!\s+-\s+Failed:\s+\d+.*$` + // dotnet test
		`|^test result: FAILED\..*$` + // cargo test
		`)`)
	// reFailedTestLine matches one failing test in runner output.
	reFailedTestLine = regexp.MustCompile(`(?m)^(FAILED \S+.*|ERROR \S+::\S+.*|--- FAIL: .*|\s*Failed \S+ \[.*|\s*(×|✗|✕) .*| FAIL  .*)$`)
)

// ClassifyFailure inspects exit code and output so missing dependencies, toolchains,
// or network errors are NEVER misclassified as candidate code bugs, and real
// test failures are never filed as environment faults. The detail names the
// line that decided the classification.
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
	decisive := withoutWarnings(output)
	if exitCode == 127 {
		return OutcomeEnvError, "missing toolchain or binary in verify image: " + matchingLine(reMissingTool, decisive, lastLine(decisive, "exit 127"))
	}
	if reMissingModule.MatchString(decisive) {
		return OutcomeEnvError, "missing dependency in verify environment: " + reMissingModule.FindString(decisive)
	}
	if reNetworkFault.MatchString(decisive) {
		return OutcomeEnvError, "offline verify attempted network access: " + matchingLine(reNetworkFault, decisive, "")
	}
	// A runner that got as far as reporting failed tests ran the candidate's
	// code: whatever else it printed, that is a code failure.
	if summary := reTestSummaryFailed.FindString(decisive); summary != "" {
		return OutcomeCodeFail, testFailureDetail(decisive, strings.TrimSpace(summary))
	}
	if reMissingTool.MatchString(decisive) {
		return OutcomeEnvError, "missing toolchain or binary in verify image: " + matchingLine(reMissingTool, decisive, "")
	}
	if reContainerFS.MatchString(decisive) {
		return OutcomeEnvError, "verify container filesystem/permission fault: " + matchingLine(reContainerFS, decisive, "permission denied")
	}
	if reMissingSysLib.MatchString(decisive) {
		return OutcomeEnvError, "missing system library or header in verify image: " + reMissingSysLib.FindString(decisive)
	}
	if lines := FailedTests(decisive); len(lines) > 0 {
		return OutcomeCodeFail, testFailureDetail(decisive, "")
	}
	return OutcomeCodeFail, lastLine(decisive, "verify command failed")
}

// FailedTests returns the failing-test lines in runner output (pytest FAILED
// and ERROR lines, go --- FAIL, dotnet Failed, vitest/jest FAIL markers).
func FailedTests(output string) []string {
	var out []string
	seen := map[string]bool{}
	for _, m := range reFailedTestLine.FindAllString(output, -1) {
		t := strings.TrimSpace(m)
		if t != "" && !seen[t] {
			seen[t] = true
			out = append(out, t)
		}
	}
	return out
}

func testFailureDetail(output, summary string) string {
	failed := FailedTests(output)
	if summary == "" && len(failed) > 0 {
		summary = "tests failed"
	}
	if len(failed) > 5 {
		failed = append(failed[:5], "…")
	}
	detail := "tests failed: " + summary
	if len(failed) > 0 {
		detail += " (" + strings.Join(failed, "; ") + ")"
	}
	if len(detail) > 600 {
		detail = detail[:600] + "…"
	}
	return detail
}

func withoutWarnings(output string) string {
	lines := strings.Split(output, "\n")
	kept := lines[:0:0]
	for _, line := range lines {
		if !reWarningLine.MatchString(line) {
			kept = append(kept, line)
		}
	}
	return strings.Join(kept, "\n")
}

// matchingLine returns the trimmed line containing the first match of re.
func matchingLine(re *regexp.Regexp, output, fallback string) string {
	for _, line := range strings.Split(output, "\n") {
		if re.MatchString(line) {
			return clip(strings.TrimSpace(line))
		}
	}
	if m := re.FindString(output); m != "" {
		return clip(m)
	}
	return fallback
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
			return clip(t)
		}
	}
	return fallback
}

func lastLine(s, fallback string) string {
	lines := strings.Split(s, "\n")
	for i := len(lines) - 1; i >= 0; i-- {
		if t := strings.TrimSpace(lines[i]); t != "" {
			return clip(t)
		}
	}
	return fallback
}

func clip(s string) string {
	if len(s) > 200 {
		return s[:200]
	}
	return s
}
