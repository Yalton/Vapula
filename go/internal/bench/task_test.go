package bench

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"testing/fstest"
)

// Every suite shipped with Vapula loads and validates.
func TestShippedSuitesAreValid(t *testing.T) {
	names, err := SuiteNames(Suites, ".")
	if err != nil || len(names) == 0 {
		t.Fatalf("no shipped suites (%v)", err)
	}
	for _, name := range names {
		s, tasks, err := LoadSuite(Suites, name)
		if err != nil {
			t.Errorf("suite %s: %v", name, err)
			continue
		}
		if s.Name != name || len(tasks) != len(s.Tasks) {
			t.Errorf("suite %s: name %q, %d of %d tasks", name, s.Name, len(tasks), len(s.Tasks))
		}
	}
}

func TestLoadSuiteReportsEveryProblem(t *testing.T) {
	fsys := fstest.MapFS{
		"s/suite.json": {Data: []byte(`{"name":"s","tasks":["a","a","missing"],"configurations":[{"name":"c"}]}`)},
		"s/tasks/a.json": {Data: []byte(`{"id":"a","repo":"nope","base_sha":"abc","reference_sha":"abc",
			"prompt":" ","test_files":["../x"],"test_command":"pytest","fail_to_pass":[]}`)},
	}
	_, _, err := LoadSuite(fsys, "s")
	if err == nil {
		t.Fatal("a broken suite loaded")
	}
	for _, want := range []string{"listed twice", "missing.json", "names no agent", `repo "nope"`,
		"base_sha", "prompt is empty", "fail_to_pass is empty", "inside the repository", "{tests}"} {
		if !strings.Contains(err.Error(), want) {
			t.Errorf("error does not mention %q:\n%v", want, err)
		}
	}
}

func TestLoadSuiteRefusesUnknownFields(t *testing.T) {
	fsys := fstest.MapFS{"s/suite.json": {Data: []byte(`{"name":"s","task":["a"]}`)}}
	if _, _, err := LoadSuite(fsys, "s"); err == nil || !strings.Contains(err.Error(), "unknown field") {
		t.Fatalf("err = %v, want unknown field", err)
	}
}

func TestTestRunQuotesNames(t *testing.T) {
	task := Task{TestCommand: "pytest -q {tests}"}
	if got := task.TestRun([]string{"a.py::t", "it's"}); got != `pytest -q 'a.py::t' 'it'\''s'` {
		t.Fatalf("TestRun = %s", got)
	}
}

// gitRepo makes a repository whose first commit has a failing test and
// whose second commit fixes it; it returns the repo and both SHAs.
func gitRepo(t *testing.T) (dir, base, ref string) {
	t.Helper()
	dir = t.TempDir()
	git := func(args ...string) string {
		cmd := exec.Command("git", args...)
		cmd.Dir = dir
		cmd.Env = append(os.Environ(), "GIT_AUTHOR_NAME=t", "GIT_AUTHOR_EMAIL=t@t", "GIT_COMMITTER_NAME=t", "GIT_COMMITTER_EMAIL=t@t")
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("git %v: %v %s", args, err, out)
		}
		return strings.TrimSpace(string(out))
	}
	write := func(name, body string) {
		if err := os.WriteFile(filepath.Join(dir, name), []byte(body), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	git("init", "-q")
	git("config", "uploadpack.allowAnySHA1InWant", "true")
	write("value", "1\n")
	write("test_value.sh", "#!/bin/sh\ntest \"$(cat value)\" = 1\n")
	git("add", ".")
	git("commit", "-q", "-m", "base")
	base = git("rev-parse", "HEAD")
	write("value", "2\n")
	write("test_value.sh", "#!/bin/sh\ntest \"$(cat value)\" = 2\n")
	write("test_other.sh", "#!/bin/sh\ntrue\n")
	git("add", ".")
	git("commit", "-q", "-m", "fix")
	ref = git("rev-parse", "HEAD")
	return dir, base, ref
}

func TestCheckoutPinnedLeavesNoRemoteAndNoLaterHistory(t *testing.T) {
	repo, base, ref := gitRepo(t)
	dir := filepath.Join(t.TempDir(), "w")
	if err := (Git{}).CheckoutPinned(context.Background(), repo, base, dir); err != nil {
		t.Fatal(err)
	}
	out, _ := exec.Command("git", "-C", dir, "remote").Output()
	if len(strings.TrimSpace(string(out))) != 0 {
		t.Fatalf("checkout has remotes: %s", out)
	}
	if err := exec.Command("git", "-C", dir, "cat-file", "-e", ref).Run(); err == nil {
		t.Fatal("the checkout holds the reference commit the agent must not see")
	}
	head, _ := exec.Command("git", "-C", dir, "rev-parse", "HEAD").Output()
	if strings.TrimSpace(string(head)) != base {
		t.Fatalf("HEAD = %s, want %s", head, base)
	}
}

func TestCheckTask(t *testing.T) {
	repo, base, ref := gitRepo(t)
	task := Task{ID: "t", Repo: "o/r", BaseSHA: base, ReferenceSHA: ref, Prompt: "fix",
		TestFiles: []string{"test_value.sh"}, TestCommand: "for t in {tests}; do sh $t || exit 1; done",
		FailToPass: []string{"test_value.sh"}}
	res, err := CheckTask(context.Background(), Git{}, ShellRunner, repo, task, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	if !res.OK() {
		t.Fatalf("a fair task failed its check: %+v", res)
	}

	// A test that already passes at the base is no test of the change.
	task.FailToPass = []string{"test_other.sh"}
	task.TestFiles = []string{"test_other.sh"}
	res, err = CheckTask(context.Background(), Git{}, ShellRunner, repo, task, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	if res.OK() || res.FailsAtBase || !strings.Contains(res.Output, "passed at base_sha") {
		t.Fatalf("check passed a task whose test never fails: %+v", res)
	}
}
