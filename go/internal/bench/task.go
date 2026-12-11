// Package bench defines Vapula's benchmarks: fixed tasks taken from past
// beads, each pinned to a repository commit, replayed against fleet
// configurations (agent, model) to compare pass rate, time and tokens.
//
// A suite is a directory holding suite.json and tasks/<id>.json. The repo
// reference follows the Open Factory Spec's startingRepoRefs pin (a repo at a
// full commit SHA); the success check follows SWE-bench: named tests that
// fail before the change and pass after it, plus tests that must keep
// passing.
package bench

import (
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"path"
	"regexp"
	"sort"
	"strings"
)

// Task is one benchmark task.
type Task struct {
	// ID names the task inside its suite; the file is tasks/<ID>.json.
	ID string `json:"id"`
	// Source says where the task came from, e.g. "bead map-ri1j, PR yalt/map#159".
	Source string `json:"source,omitempty"`
	// Repo is owner/name on the forge.
	Repo string `json:"repo"`
	// BaseSHA is the commit the agent starts from.
	BaseSHA string `json:"base_sha"`
	// ReferenceSHA is the commit with the accepted fix and its tests.
	ReferenceSHA string `json:"reference_sha"`
	// Prompt is what the agent is asked to do (the bead's text).
	Prompt string   `json:"prompt"`
	Tags   []string `json:"tags,omitempty"`
	// TestFiles are copied from ReferenceSHA over the agent's result before
	// the check, so the agent is judged by the accepted tests, not its own.
	TestFiles []string `json:"test_files"`
	// TestCommand runs named tests; "{tests}" is replaced by the
	// space-separated test names.
	TestCommand string `json:"test_command"`
	// FailToPass tests fail at BaseSHA (with TestFiles applied) and must
	// pass after the change.
	FailToPass []string `json:"fail_to_pass"`
	// PassToPass tests pass at BaseSHA and must keep passing.
	PassToPass []string `json:"pass_to_pass,omitempty"`
	// TimeoutMinutes bounds one run; 0 means the fleet's normal limits.
	TimeoutMinutes int `json:"timeout_minutes,omitempty"`
}

// Configuration is one fleet setup a suite is run against.
type Configuration struct {
	Name string `json:"name"`
	// Agent is a configured fleet agent (config.json agents[].id).
	Agent string `json:"agent"`
	// Model overrides the agent's model when set.
	Model string `json:"model,omitempty"`
	// Paid marks a configuration that spends money (hosted Claude, Codex);
	// running it needs the owner's OK.
	Paid bool `json:"paid,omitempty"`
}

// Suite is a named set of tasks and the configurations to run them on.
type Suite struct {
	Name           string          `json:"name"`
	Description    string          `json:"description,omitempty"`
	Tasks          []string        `json:"tasks"`
	Configurations []Configuration `json:"configurations"`
}

var (
	idRE   = regexp.MustCompile(`^[a-z0-9][a-z0-9._-]*$`)
	shaRE  = regexp.MustCompile(`^[0-9a-f]{40}$`)
	repoRE = regexp.MustCompile(`^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$`)
)

// Validate reports every problem with the task at once.
func (t Task) Validate() error {
	var errs []error
	bad := func(format string, a ...any) { errs = append(errs, fmt.Errorf(format, a...)) }
	if !idRE.MatchString(t.ID) {
		bad("id %q: use lower-case letters, digits, '.', '_' or '-'", t.ID)
	}
	if !repoRE.MatchString(t.Repo) {
		bad("repo %q: want owner/name", t.Repo)
	}
	if !shaRE.MatchString(t.BaseSHA) {
		bad("base_sha %q: want a full 40-character commit SHA", t.BaseSHA)
	}
	if !shaRE.MatchString(t.ReferenceSHA) {
		bad("reference_sha %q: want a full 40-character commit SHA", t.ReferenceSHA)
	}
	if t.BaseSHA != "" && t.BaseSHA == t.ReferenceSHA {
		bad("base_sha and reference_sha are the same commit")
	}
	if strings.TrimSpace(t.Prompt) == "" {
		bad("prompt is empty")
	}
	if len(t.FailToPass) == 0 {
		bad("fail_to_pass is empty: a task needs at least one test the change must fix")
	}
	if len(t.TestFiles) == 0 {
		bad("test_files is empty: name the files holding the fail_to_pass tests")
	}
	for _, f := range t.TestFiles {
		if f == "" || path.IsAbs(f) || strings.HasPrefix(path.Clean(f), "..") {
			bad("test_files entry %q: want a path inside the repository", f)
		}
	}
	if !strings.Contains(t.TestCommand, "{tests}") {
		bad("test_command %q: must contain {tests}", t.TestCommand)
	}
	if t.TimeoutMinutes < 0 {
		bad("timeout_minutes is negative")
	}
	return errors.Join(errs...)
}

// TestRun returns the shell command that runs the named tests.
func (t Task) TestRun(tests []string) string {
	quoted := make([]string, len(tests))
	for i, name := range tests {
		quoted[i] = shellQuote(name)
	}
	return strings.ReplaceAll(t.TestCommand, "{tests}", strings.Join(quoted, " "))
}

func shellQuote(s string) string {
	return "'" + strings.ReplaceAll(s, "'", `'\''`) + "'"
}

// LoadSuite reads dir/suite.json and each listed task from dir/tasks, and
// validates all of it. Every problem is reported, not only the first.
func LoadSuite(fsys fs.FS, dir string) (Suite, []Task, error) {
	var s Suite
	if err := readJSON(fsys, path.Join(dir, "suite.json"), &s); err != nil {
		return s, nil, err
	}
	var errs []error
	if !idRE.MatchString(s.Name) {
		errs = append(errs, fmt.Errorf("suite name %q: use lower-case letters, digits, '.', '_' or '-'", s.Name))
	}
	if len(s.Tasks) == 0 {
		errs = append(errs, errors.New("suite lists no tasks"))
	}
	if len(s.Configurations) == 0 {
		errs = append(errs, errors.New("suite lists no configurations"))
	}
	seenCfg := map[string]bool{}
	for _, c := range s.Configurations {
		switch {
		case !idRE.MatchString(c.Name):
			errs = append(errs, fmt.Errorf("configuration name %q is not a valid name", c.Name))
		case seenCfg[c.Name]:
			errs = append(errs, fmt.Errorf("configuration %q is listed twice", c.Name))
		case c.Agent == "":
			errs = append(errs, fmt.Errorf("configuration %q names no agent", c.Name))
		}
		seenCfg[c.Name] = true
	}
	tasks := make([]Task, 0, len(s.Tasks))
	seen := map[string]bool{}
	for _, id := range s.Tasks {
		if seen[id] {
			errs = append(errs, fmt.Errorf("task %q is listed twice", id))
			continue
		}
		seen[id] = true
		var t Task
		if err := readJSON(fsys, path.Join(dir, "tasks", id+".json"), &t); err != nil {
			errs = append(errs, err)
			continue
		}
		if t.ID != id {
			errs = append(errs, fmt.Errorf("tasks/%s.json has id %q", id, t.ID))
		}
		if err := t.Validate(); err != nil {
			errs = append(errs, fmt.Errorf("task %s: %w", id, err))
		}
		tasks = append(tasks, t)
	}
	return s, tasks, errors.Join(errs...)
}

// SuiteNames lists the suites under root (directories holding suite.json).
func SuiteNames(fsys fs.FS, root string) ([]string, error) {
	entries, err := fs.ReadDir(fsys, root)
	if err != nil {
		return nil, err
	}
	var names []string
	for _, e := range entries {
		if _, err := fs.Stat(fsys, path.Join(root, e.Name(), "suite.json")); e.IsDir() && err == nil {
			names = append(names, e.Name())
		}
	}
	sort.Strings(names)
	return names, nil
}

func readJSON(fsys fs.FS, name string, v any) error {
	data, err := fs.ReadFile(fsys, name)
	if err != nil {
		return err
	}
	dec := json.NewDecoder(strings.NewReader(string(data)))
	dec.DisallowUnknownFields()
	if err := dec.Decode(v); err != nil {
		return fmt.Errorf("%s: %w", name, err)
	}
	return nil
}
