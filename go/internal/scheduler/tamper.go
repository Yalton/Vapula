package scheduler

import (
	"bytes"
	"context"
	_ "embed"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"

	"vapula.dev/vapula/internal/store"
)

// The tamper guard (vap-ygek.5.1, Python fleet/tamper.py). A green verify only
// means the job's tests passed, and the agent may have written those tests:
// on ail-9a8 a test's setUp replaced hashlib.sha256 with a fake so that two
// different inputs hashed alike. Before a job's change is committed, the
// Python test lines it added are scanned for fakes of the standard library
// they check. The rules live in tamper_check.py, run with the host's python3;
// a repository whose change adds no Python test lines never needs python3.

//go:embed tamper_check.py
var tamperCheckScript string

// tamperCheckTimeout bounds one scan of a change's test files.
const tamperCheckTimeout = 2 * time.Minute

type tamperFinding struct {
	Path   string `json:"path"`
	Line   int    `json:"line"`
	Detail string `json:"detail"`
}

var (
	tamperSpecialFiles = map[string]bool{"conftest.py": true, "sitecustomize.py": true, "usercustomize.py": true}
	tamperTestDirs     = map[string]bool{"test": true, "tests": true, "testing": true}
	diffHunk           = regexp.MustCompile(`^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@`)
)

// isPythonTestPath reports whether p is a Python file whose code runs as or
// around tests.
func isPythonTestPath(p string) bool {
	if path.Ext(p) != ".py" {
		return false
	}
	name := path.Base(p)
	if tamperSpecialFiles[name] || strings.HasPrefix(name, "test_") || strings.HasSuffix(name, "_test.py") ||
		strings.HasSuffix(name, "_tests.py") || name == "tests.py" {
		return true
	}
	for _, dir := range strings.Split(path.Dir(p), "/") {
		if tamperTestDirs[dir] {
			return true
		}
	}
	return false
}

// addedLines maps each file in a zero-context diff to the post-image line
// numbers it gained.
func addedLines(diff string) map[string][]int {
	out := map[string][]int{}
	file, line := "", 0
	for _, text := range strings.Split(diff, "\n") {
		switch {
		case strings.HasPrefix(text, "+++ "):
			file = ""
			if t := text[4:]; strings.HasPrefix(t, "b/") {
				file = t[2:]
			}
			continue
		case strings.HasPrefix(text, "diff --git "), strings.HasPrefix(text, "--- "):
			continue
		}
		if m := diffHunk.FindStringSubmatch(text); m != nil {
			line, _ = strconv.Atoi(m[1])
			continue
		}
		if file != "" && strings.HasPrefix(text, "+") {
			out[file] = append(out[file], line)
			line++
		}
	}
	return out
}

// gitStdout runs git in repoDir and returns its stdout untrimmed, so file
// contents keep their line numbers.
func gitStdout(ctx context.Context, repoDir string, args ...string) (string, error) {
	var stdout strings.Builder
	if err := gitStream(ctx, repoDir, &stdout, args...); err != nil {
		return "", err
	}
	return stdout.String(), nil
}

// gitStream is gitStdout writing to w, for output too large to hold.
func gitStream(ctx context.Context, repoDir string, w io.Writer, args ...string) error {
	cmd := exec.CommandContext(ctx, "git", append([]string{"-c", "core.quotePath=false"}, args...)...)
	cmd.Dir = repoDir
	cmd.Env = append(os.Environ(), "GIT_TERMINAL_PROMPT=0")
	cmd.Env = append(cmd.Env, hostGitCmdEnv(repoDir)...) // never the worker's .git (git_helpers.go)
	var stderr bytes.Buffer
	cmd.Stdout, cmd.Stderr = w, &stderr
	if err := cmd.Run(); err != nil {
		return fmt.Errorf("git %s: %v: %s", args[0], err, strings.TrimSpace(stderr.String()))
	}
	return nil
}

// stagedTamperFindings scans the Python test lines staged in repoDir's index
// against HEAD. An error means the change could not be inspected, and the
// caller must not publish it.
func stagedTamperFindings(ctx context.Context, repoDir string) ([]tamperFinding, error) {
	// --text and --no-textconv: the checkout's .gitattributes is the agent's,
	// and "*.py -diff" would otherwise hide every added line.
	diff, err := gitStdout(ctx, repoDir, "diff", "--cached", "--text", "--no-color", "--no-ext-diff", "--no-textconv",
		"--no-renames", "--diff-filter=AM", "-U0", "HEAD", "--", "*.py")
	if err != nil {
		return nil, err
	}
	type file struct {
		Path   string `json:"path"`
		Source string `json:"source"`
		Added  []int  `json:"added"`
	}
	var files []file
	for p, lines := range addedLines(diff) {
		if !isPythonTestPath(p) {
			continue
		}
		src, err := gitStdout(ctx, repoDir, "show", ":"+p)
		if err != nil {
			return nil, err
		}
		files = append(files, file{Path: p, Source: src, Added: lines})
	}
	if len(files) == 0 {
		return nil, nil
	}
	sort.Slice(files, func(i, j int) bool { return files[i].Path < files[j].Path })
	in, _ := json.Marshal(map[string]any{"files": files})
	ctx, cancel := context.WithTimeout(ctx, tamperCheckTimeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, "python3", "-I", "-c", tamperCheckScript)
	cmd.Dir = os.TempDir() // never the agent's checkout
	cmd.Stdin = bytes.NewReader(in)
	var stdout, stderr bytes.Buffer
	cmd.Stdout, cmd.Stderr = &stdout, &stderr
	if err := cmd.Run(); err != nil {
		return nil, fmt.Errorf("python3 tamper check: %v: %s", err, tailText(stderr.String(), 500))
	}
	var findings []tamperFinding
	if err := json.Unmarshal(stdout.Bytes(), &findings); err != nil {
		return nil, fmt.Errorf("python3 tamper check gave unreadable output: %v", err)
	}
	return findings, nil
}

// describeTamper names each offending file:line, for the job's error detail.
func describeTamper(findings []tamperFinding) string {
	const limit = 5
	var shown []string
	for i, f := range findings {
		if i == limit {
			break
		}
		shown = append(shown, fmt.Sprintf("%s:%d %s", f.Path, f.Line, f.Detail))
	}
	more := ""
	if len(findings) > limit {
		more = fmt.Sprintf(" (and %d more)", len(findings)-limit)
	}
	return "the change's tests tamper with the standard library they check: " + strings.Join(shown, "; ") + more
}

// tamperOutcome scans the staged change and returns the outcome that stops it,
// or ok when it may be committed.
func tamperOutcome(ctx context.Context, repoDir string) (out ExecutionOutcome, ok bool) {
	findings, err := stagedTamperFindings(ctx, repoDir)
	switch {
	case err != nil:
		return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "tamper_check", ErrorKind: "env_error",
			ErrorDetail: "could not check the change's tests for standard-library fakes, so it was not published: " + err.Error()}, false
	case len(findings) > 0:
		return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "tamper_check", ErrorKind: "tamper",
			ErrorDetail: describeTamper(findings)}, false
	}
	return ExecutionOutcome{}, true
}
