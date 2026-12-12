package scheduler

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"github.com/BurntSushi/toml"

	"vapula.dev/vapula/internal/harnesses"
)

// workerSetupTimeout bounds installing a repository's dependencies.
const workerSetupTimeout = 15 * time.Minute

// pythonDeps is what a repository declares for Python, read from its files:
// Vapula infers the environment itself, with no per-repository setup keys.
type pythonDeps struct {
	Base         []string            // [project] dependencies
	Extras       map[string][]string // [project.optional-dependencies]
	Groups       []string            // [dependency-groups] names
	Requirements []string            // requirements files, relative to the repository
	// UVWorkspace is a uv workspace with a lock file: its members depend on each other by
	// name, which pip cannot resolve, so the lock is exported and installed (vap-oho0).
	UVWorkspace bool
}

func (d pythonDeps) empty() bool {
	return !d.UVWorkspace && len(d.Base) == 0 && len(d.Extras) == 0 && len(d.Groups) == 0 && len(d.Requirements) == 0
}

// readPythonDeps reads pyproject.toml and requirements*.txt files (at the top
// level and in requirements/). A pyproject.toml that does not parse is
// skipped; requirements files still count.
func readPythonDeps(repoDir string) pythonDeps {
	var d pythonDeps
	var py struct {
		Project struct {
			Dependencies         []string            `toml:"dependencies"`
			OptionalDependencies map[string][]string `toml:"optional-dependencies"`
		} `toml:"project"`
		DependencyGroups map[string]any `toml:"dependency-groups"`
		Tool             struct {
			UV struct {
				Workspace struct {
					Members []string `toml:"members"`
				} `toml:"workspace"`
			} `toml:"uv"`
		} `toml:"tool"`
	}
	if _, err := toml.DecodeFile(filepath.Join(repoDir, "pyproject.toml"), &py); err == nil {
		d.Base = py.Project.Dependencies
		d.Extras = py.Project.OptionalDependencies
		for name := range py.DependencyGroups {
			d.Groups = append(d.Groups, name)
		}
		sort.Strings(d.Groups)
		if len(py.Tool.UV.Workspace.Members) > 0 {
			if _, err := os.Stat(filepath.Join(repoDir, "uv.lock")); err == nil {
				d.UVWorkspace = true
			}
		}
	}
	for _, pat := range []string{"requirements*.txt", "requirements/*.txt"} {
		matches, _ := filepath.Glob(filepath.Join(repoDir, pat))
		for _, m := range matches {
			if rel, err := filepath.Rel(repoDir, m); err == nil {
				d.Requirements = append(d.Requirements, rel)
			}
		}
	}
	sort.Strings(d.Requirements)
	return d
}

// script installs the dependencies with pip into the worker's user site (the
// image's site-packages belongs to root). The project itself is not
// installed: tests run from the checkout. Everything goes in one resolve; if
// that fails (two extras that conflict, say), each part is tried alone so one
// bad part does not cost the rest.
func (d pythonDeps) script() string {
	pip := "python3 -m pip install --user --quiet --disable-pip-version-check --no-input --no-warn-script-location"
	var parts []string
	if len(d.Base) > 0 {
		parts = append(parts, shellWords(d.Base))
	}
	names := make([]string, 0, len(d.Extras))
	for name := range d.Extras {
		names = append(names, name)
	}
	sort.Strings(names)
	for _, name := range names {
		if len(d.Extras[name]) > 0 {
			parts = append(parts, shellWords(d.Extras[name]))
		}
	}
	for _, g := range d.Groups {
		parts = append(parts, "--group "+shellQuote("pyproject.toml:"+g))
	}
	for _, r := range d.Requirements {
		parts = append(parts, "-r "+shellQuote(r))
	}
	var b strings.Builder
	b.WriteString("cd /workspace || exit 1\n")
	if d.UVWorkspace {
		// Every member of the workspace, editable, with all extras and groups, at the locked
		// versions; then the user site holds it all, as for any other repository.
		fmt.Fprintf(&b, "req=\"$HOME/.vapula-uv-requirements.txt\"\n"+
			"uv export --frozen --all-packages --all-extras --all-groups --no-hashes --no-header --quiet -o \"$req\" && %s -r \"$req\" && exit 0\n"+
			"echo 'vapula: installing the uv workspace from uv.lock failed; installing the declared dependencies with pip'\n", pip)
		if len(parts) == 0 {
			b.WriteString("exit 1\n")
			return b.String()
		}
	}
	fmt.Fprintf(&b, "%s %s && exit 0\n", pip, strings.Join(parts, " "))
	if len(parts) == 1 {
		b.WriteString("exit 1\n")
		return b.String()
	}
	b.WriteString("echo 'vapula: installing everything at once failed; installing each part on its own'\nrc=0\n")
	for _, p := range parts {
		fmt.Fprintf(&b, "%s %s || rc=1\n", pip, p)
	}
	b.WriteString("exit $rc\n")
	return b.String()
}

func shellWords(ws []string) string {
	q := make([]string, len(ws))
	for i, w := range ws {
		q[i] = shellQuote(w)
	}
	return strings.Join(q, " ")
}

func shellQuote(s string) string { return "'" + strings.ReplaceAll(s, "'", `'\''`) + "'" }

// setupWorker installs the repository's declared dependencies in the job's
// container before the agent starts, so the agent and the verify command both
// have them (vap-1a3s: hermes-ancilla's dev extras, fastapi among them, were
// never installed). A failed install does not stop the job: it is recorded,
// and the agent can still install what it needs.
func (g GitPipelineExecutor) setupWorker(ctx context.Context, repoDir, worker string, emit func(harnesses.Event)) {
	d := readPythonDeps(repoDir)
	if d.empty() {
		return
	}
	note := func(text string) {
		if emit != nil {
			emit(harnesses.Event{ID: fmt.Sprintf("setup-%d", time.Now().UnixNano()), Kind: "verify_output", Text: text, Timestamp: time.Now()})
		}
	}
	note("vapula: installing the repository's declared Python dependencies (pyproject.toml, requirements files)\n")
	sctx, cancel := context.WithTimeout(ctx, workerSetupTimeout)
	defer cancel()
	res, err := g.containers().Run(sctx, worker, []string{"sh", "-c", d.script()}, emit)
	switch {
	case err != nil:
		note("vapula: dependency install did not finish: " + err.Error() + "\n")
	case res.ExitCode != 0:
		note(fmt.Sprintf("vapula: dependency install exited %d; the agent may need to install what is missing\n", res.ExitCode))
	default:
		note("vapula: dependencies installed\n")
	}
}

// ensureDeps installs the repository's dependencies once per job, on a fresh
// start and on a restart that came before the install finished. The job
// state is saved first, so the install sits after it rather than in the
// start stage (vap-1a3s).
func (g GitPipelineExecutor) ensureDeps(ctx context.Context, js *jobState, dir, repoDir string) {
	if js.DepsSetUp {
		return
	}
	g.setupWorker(ctx, repoDir, js.WorkerName, func(ev harnesses.Event) { g.recordWorkerEvent(ctx, js.ThreadID, js.RunTag, ev) })
	if ctx.Err() != nil {
		return // stopped mid-install: the next start installs again
	}
	js.DepsSetUp = true
	_ = js.save(dir)
}
