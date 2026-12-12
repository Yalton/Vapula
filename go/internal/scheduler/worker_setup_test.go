package scheduler

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/harnesses"
)

func writeFiles(t *testing.T, dir string, files map[string]string) {
	t.Helper()
	for name, body := range files {
		p := filepath.Join(dir, name)
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, []byte(body), 0o644); err != nil {
			t.Fatal(err)
		}
	}
}

// vap-1a3s: hermes-ancilla declares its test dependencies as a dev extra;
// the worker never installed them, so 12 test modules failed to import
// fastapi and the agent had to pip install it by hand.
func TestReadPythonDepsFindsExtrasGroupsAndRequirements(t *testing.T) {
	dir := t.TempDir()
	writeFiles(t, dir, map[string]string{
		"pyproject.toml": `[project]
name = "hermes-ancilla"
dependencies = ["PyYAML>=6"]
[project.optional-dependencies]
dev = ["pytest", "httpx", "fastapi", "cryptography"]
gpu = ["torch; sys_platform == 'linux'"]
[dependency-groups]
test = ["pytest-xdist"]
lint = [{include-group = "test"}, "ruff"]
`,
		"requirements-dev.txt":  "coverage\n",
		"requirements/docs.txt": "mkdocs\n",
	})
	d := readPythonDeps(dir)
	if strings.Join(d.Base, ",") != "PyYAML>=6" || len(d.Extras["dev"]) != 4 || strings.Join(d.Groups, ",") != "lint,test" ||
		strings.Join(d.Requirements, ",") != "requirements-dev.txt,requirements/docs.txt" {
		t.Fatalf("deps = %+v", d)
	}
	s := d.script()
	for _, want := range []string{"'fastapi'", `'torch; sys_platform == '\''linux'\'''`, "--group 'pyproject.toml:lint'", "-r 'requirements/docs.txt'", "--user"} {
		if !strings.Contains(s, want) {
			t.Fatalf("script lacks %s:\n%s", want, s)
		}
	}
	if !readPythonDeps(t.TempDir()).empty() {
		t.Fatal("a repository with no dependency files has dependencies")
	}
}

// The script tries everything in one pip run; when that fails it installs
// each part alone, so one bad extra does not cost the others.
func TestSetupScriptFallsBackToEachPart(t *testing.T) {
	bin := t.TempDir()
	log := filepath.Join(bin, "log")
	// A fake python3: records each pip call, fails one naming "broken".
	writeFiles(t, bin, map[string]string{"python3": "#!/bin/sh\necho \"$*\" >> " + log + "\ncase \"$*\" in *broken*) exit 1;; esac\n"})
	if err := os.Chmod(filepath.Join(bin, "python3"), 0o755); err != nil {
		t.Fatal(err)
	}
	d := pythonDeps{Base: []string{"good"}, Extras: map[string][]string{"x": {"broken"}}}
	script := strings.Replace(d.script(), "cd /workspace || exit 1", "cd "+t.TempDir(), 1)
	cmd := exec.Command("sh", "-c", script)
	cmd.Env = append(os.Environ(), "PATH="+bin+":"+os.Getenv("PATH"))
	err := cmd.Run()
	raw, _ := os.ReadFile(log)
	calls := strings.Split(strings.TrimSpace(string(raw)), "\n")
	if len(calls) != 3 || !strings.HasSuffix(calls[0], " good broken") || !strings.HasSuffix(calls[1], " good") || !strings.HasSuffix(calls[2], " broken") {
		t.Fatalf("pip calls = %q", calls)
	}
	if err == nil {
		t.Fatal("a part that failed to install still exited 0")
	}
}

// recordingContainers records what runs in the worker without running it.
type recordingContainers struct {
	hostContainers
	exit int
}

func (r *recordingContainers) Run(_ context.Context, name string, argv []string, emit func(harnesses.Event)) (harnesses.ExecResult, error) {
	r.mu.Lock()
	r.runs = append(r.runs, argv)
	r.mu.Unlock()
	return harnesses.ExecResult{ExitCode: r.exit}, nil
}

func TestSetupWorkerInstallsOnlyWhenTheRepoDeclaresDependencies(t *testing.T) {
	for _, tc := range []struct {
		name  string
		files map[string]string
		runs  int
	}{
		{"no dependency files", map[string]string{"README.md": "x"}, 0},
		{"pyproject with a dev extra", map[string]string{"pyproject.toml": "[project.optional-dependencies]\ndev = [\"fastapi\"]\n"}, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			writeFiles(t, dir, tc.files)
			rc := &recordingContainers{hostContainers: *newHostContainers(), exit: 1}
			var events []string
			GitPipelineExecutor{Containers: rc}.setupWorker(context.Background(), dir, "w", func(ev harnesses.Event) { events = append(events, ev.Text) })
			if len(rc.runs) != tc.runs {
				t.Fatalf("runs = %d, want %d", len(rc.runs), tc.runs)
			}
			if tc.runs > 0 && (!strings.Contains(rc.runs[0][2], "'fastapi'") || !strings.Contains(strings.Join(events, ""), "exited 1")) {
				t.Fatalf("run %q events %q", rc.runs[0], events)
			}
		})
	}
}

// The install runs once per job: again after a restart that came before it
// finished, never after one that came after (vap-1a3s).
func TestEnsureDepsRunsOncePerJobAcrossRestarts(t *testing.T) {
	dir := t.TempDir()
	repoDir := filepath.Join(dir, "repo")
	writeFiles(t, repoDir, map[string]string{"requirements.txt": "fastapi\n"})
	rc := &recordingContainers{hostContainers: *newHostContainers()}
	g := GitPipelineExecutor{Containers: rc}
	js := &jobState{WorkerName: "w"}
	g.ensureDeps(context.Background(), js, dir, repoDir)
	if len(rc.runs) != 1 || !js.DepsSetUp {
		t.Fatalf("first start: runs=%d set up=%v", len(rc.runs), js.DepsSetUp)
	}
	saved, err := loadJobState(dir)
	if err != nil || !saved.DepsSetUp {
		t.Fatalf("saved state = %+v, %v; want deps_set_up", saved, err)
	}
	g.ensureDeps(context.Background(), saved, dir, repoDir)
	if len(rc.runs) != 1 {
		t.Fatalf("a restart after the install ran it again: runs=%d", len(rc.runs))
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	fresh := &jobState{WorkerName: "w"}
	g.ensureDeps(ctx, fresh, dir, repoDir)
	if fresh.DepsSetUp {
		t.Fatal("an install cut short by a stop was recorded as done")
	}
}

// vap-oho0: SlopSuite is a uv workspace whose root depends on its members by name. pip
// cannot resolve those names, so the worker had no workspace packages and every test that
// imports one failed. The lock is exported, members editable, and installed with pip.
func TestAUVWorkspaceIsInstalledFromItsLock(t *testing.T) {
	dir := t.TempDir()
	writeFiles(t, dir, map[string]string{
		"pyproject.toml": `[project]
name = "suite"
dependencies = ["slop-contracts"]
[tool.uv.workspace]
members = ["contracts"]
[tool.uv.sources]
slop-contracts = { workspace = true }
`,
		"uv.lock": "version = 1\n",
	})
	d := readPythonDeps(dir)
	if !d.UVWorkspace {
		t.Fatalf("a uv workspace with a lock is not seen as one: %+v", d)
	}
	if noLock := t.TempDir(); true {
		writeFiles(t, noLock, map[string]string{"pyproject.toml": "[tool.uv.workspace]\nmembers = [\"a\"]\n"})
		if readPythonDeps(noLock).UVWorkspace {
			t.Fatal("a workspace without uv.lock is installed from a lock")
		}
	}

	run := func(uvFails bool) []string {
		bin, home := t.TempDir(), t.TempDir()
		log := filepath.Join(bin, "log")
		uv := "#!/bin/sh\necho \"uv $*\" >> " + log + "\n"
		if uvFails {
			uv += "exit 2\n"
		} else {
			uv += "for a; do [ \"$prev\" = -o ] && printf -- '-e ./contracts\\n' > \"$a\"; prev=$a; done\n"
		}
		writeFiles(t, bin, map[string]string{
			"uv":      uv,
			"python3": "#!/bin/sh\necho \"pip $*\" >> " + log + "\ncase \"$*\" in *slop-contracts*) exit 1;; esac\n",
		})
		for _, f := range []string{"uv", "python3"} {
			if err := os.Chmod(filepath.Join(bin, f), 0o755); err != nil {
				t.Fatal(err)
			}
		}
		script := strings.Replace(d.script(), "cd /workspace || exit 1", "cd "+dir, 1)
		cmd := exec.Command("sh", "-c", script)
		cmd.Env = append(os.Environ(), "PATH="+bin+":"+os.Getenv("PATH"), "HOME="+home)
		_ = cmd.Run()
		raw, _ := os.ReadFile(log)
		return strings.Split(strings.TrimSpace(string(raw)), "\n")
	}
	calls := run(false)
	if len(calls) != 2 || !strings.Contains(calls[0], "uv export --frozen --all-packages --all-extras --all-groups") ||
		!strings.Contains(calls[1], "--user") || !strings.Contains(calls[1], "-r "+"") || strings.Contains(calls[1], "slop-contracts") {
		t.Fatalf("calls with a good lock = %q", calls)
	}
	if calls := run(true); len(calls) < 2 || !strings.HasPrefix(calls[0], "uv export") || !strings.Contains(calls[1], "slop-contracts") {
		t.Fatalf("calls when the export fails = %q, want a pip fallback", calls)
	}
}
