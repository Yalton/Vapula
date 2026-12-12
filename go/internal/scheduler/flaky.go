package scheduler

import (
	"regexp"
	"strings"
)

// The flaky guard (vap-ygek.5.2, Python fleet/flaky.py). A loaded host can
// make a correct change's timing-sensitive test fail: Allstotle-042.3.1 lost
// its bead to one client timeout while four agents ran, and the same test
// passed 3/3 alone. When a failed verify names the tests that failed and
// they can be rerun on their own, they are rerun once; a pass means the
// failure was the host's, not the change's.
//
// Only two shapes are understood, and only when the test run is the
// command's last step, so a rerun never skips a later step:
//   - Go: `... && go test <args>`. Top-level `--- FAIL: TestX` lines and
//     `FAIL\t<package>` lines give `go test -count=1 -run '^(TestX|...)$'
//     <packages>`. A build or setup failure is never rerun.
//   - pytest: `... && pytest ...` or `python3 -m pytest ...`. `FAILED <id>`
//     lines give `pytest -q <ids>`. Errors (collection, fixtures) are never
//     rerun.
//
// The rerun keeps the command's `cd` steps and drops the others (vet, lint),
// which passed. It drops the test step's own arguments too, so a rerun that
// fails because of that counts as the failure it was.

const flakyMaxTests = 20

var (
	flakyGoTest       = regexp.MustCompile(`^--- FAIL: ((?:Test|Example|Fuzz)\w*) \(`)
	flakyGoPackage    = regexp.MustCompile(`^FAIL\t([\w.\-/]+)\t`)
	flakyGoBroken     = regexp.MustCompile(`(?m)^FAIL\t\S+ \[(build|setup) failed\]|^# \S+`)
	flakyPytestFailed = regexp.MustCompile(`^FAILED ([\w./\-]+\.py::\S+)`)
	flakyPytestError  = regexp.MustCompile(`(?m)^ERROR `)
	flakyPytestCall   = regexp.MustCompile(`^((?:python3? -m )?pytest)(\s|$)`)
	flakyShellJoin    = regexp.MustCompile("\\|\\||[;|&`$()<>\n]")
)

// flakyRerun returns the command that reruns only the tests a failed verify
// named, and those tests, or "" when the failure cannot be rerun that way.
func flakyRerun(command, output string) (string, []string) {
	var steps []string
	for _, s := range strings.Split(command, "&&") {
		s = strings.TrimSpace(s)
		if s == "" || flakyShellJoin.MatchString(s) {
			return "", nil
		}
		steps = append(steps, s)
	}
	before, step := steps[:len(steps)-1], steps[len(steps)-1]
	for _, s := range before {
		if strings.Contains(s, "go test") || flakyPytestCall.MatchString(s) {
			return "", nil
		}
	}
	var rerun string
	var tests []string
	switch {
	case strings.HasPrefix(step, "go test"):
		rerun, tests = flakyGo(output)
	case flakyPytestCall.MatchString(step):
		rerun, tests = flakyPytest(flakyPytestCall.FindStringSubmatch(step)[1], output)
	}
	if rerun == "" {
		return "", nil
	}
	parts := []string{}
	for _, s := range before {
		if strings.HasPrefix(s, "cd ") {
			parts = append(parts, s)
		}
	}
	return strings.Join(append(parts, rerun), " && "), tests
}

func appendNew(list []string, s string) []string {
	for _, x := range list {
		if x == s {
			return list
		}
	}
	return append(list, s)
}

func flakyGo(output string) (string, []string) {
	if flakyGoBroken.MatchString(output) {
		return "", nil
	}
	// Each failed package must name a failed test since the previous
	// package line: a package that failed with none (a timeout, log.Fatal,
	// os.Exit in TestMain) would match no test on the rerun and pass.
	var tests, packages []string
	named := false
	for _, line := range strings.Split(output, "\n") {
		if m := flakyGoTest.FindStringSubmatch(line); m != nil {
			tests = appendNew(tests, m[1])
			named = true
		} else if m := flakyGoPackage.FindStringSubmatch(line); m != nil {
			if !named {
				return "", nil
			}
			packages = appendNew(packages, m[1])
			named = false
		} else if strings.HasPrefix(line, "ok  \t") || strings.HasPrefix(line, "?   \t") {
			named = false
		}
	}
	if len(tests) == 0 || len(packages) == 0 || len(tests) > flakyMaxTests {
		return "", nil
	}
	args := []string{"go", "test", "-count=1", "-run", shellQuote("^(" + strings.Join(tests, "|") + ")$")}
	for _, p := range packages {
		args = append(args, shellQuote(p))
	}
	return strings.Join(args, " "), tests
}

func flakyPytest(call, output string) (string, []string) {
	if flakyPytestError.MatchString(output) {
		return "", nil
	}
	var tests []string
	for _, line := range strings.Split(output, "\n") {
		if m := flakyPytestFailed.FindStringSubmatch(line); m != nil {
			tests = appendNew(tests, m[1])
		}
	}
	if len(tests) == 0 || len(tests) > flakyMaxTests {
		return "", nil
	}
	// Only the invocation: the step's own paths would rerun the whole suite.
	args := []string{call, "-q"}
	for _, t := range tests {
		args = append(args, shellQuote(t))
	}
	return strings.Join(args, " "), tests
}
