package scheduler

import (
	"strings"
	"testing"

	"vapula.dev/vapula/internal/store"
)

func TestMissingEnvNamesWhatTheWorkerLacks(t *testing.T) {
	cases := map[string]string{
		"ERROR: failed to connect to the docker API at unix:///var/run/docker.sock; check if the path is correct": "a Docker daemon (the worker has no Docker socket)",
		"Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?":       "a Docker daemon (the worker has no Docker socket)",
		"scripts/check.sh: line 4: shellcheck: command not found":                                                 "the tool `shellcheck`",
		"sh: 1: terraform: not found":                    "the tool `terraform`",
		"curl: (6) Could not resolve host: example.com":  "network access",
		"--- FAIL: TestThing (0.00s)\n    want 2, got 3": "",
	}
	for out, want := range cases {
		if got := missingEnv(out); got != want {
			t.Errorf("missingEnv(%q) = %q, want %q", out, got, want)
		}
	}
}

// A base verify command that needs a Docker daemon the worker lacks stops
// the job after the first verify, with no repair turns, and the result names
// the daemon and the repository's verify command as the place to fix
// (vap-i355).
func TestVerifyNeedingDockerSkipsRepairs(t *testing.T) {
	d := &turnDriver{turns: []map[string]string{{"work.txt": "x\n"}}}
	out, forge, _ := runVerifyPipeline(t,
		"echo 'ERROR: failed to connect to the docker API at unix:///var/run/docker.sock'; exit 1", d)
	if out.FinalState != store.WorkStateNeedsOwner || out.Phase != "verify_failed_pr_open" {
		t.Fatalf("outcome = %+v, want needs_owner/verify_failed_pr_open", out)
	}
	if len(d.prompts) != 1 {
		t.Fatalf("turns = %d, want only the first turn: %q", len(d.prompts), d.prompts)
	}
	for _, want := range []string{"needs a Docker daemon", "No repair turns were run", "verify_command in .fleet.json on `main`"} {
		if !strings.Contains(out.ErrorDetail, want) {
			t.Fatalf("error detail = %q, want %q", out.ErrorDetail, want)
		}
	}
	if len(forge.prBodies) != 1 || !strings.Contains(forge.prBodies[0], "needs a Docker daemon") {
		t.Fatalf("PR body = %q", forge.prBodies)
	}
}

// When only the job's change brings in the Docker need, the base branch
// passes and the agent gets its repair turn as usual.
func TestDockerNeedFromTheChangeIsRepaired(t *testing.T) {
	d := &turnDriver{turns: []map[string]string{{"d.txt": "x\n"}, {"d.txt": ""}}}
	out, _, _ := runVerifyPipeline(t,
		"test ! -s d.txt || { echo 'Cannot connect to the Docker daemon at unix:///var/run/docker.sock'; exit 1; }", d)
	if out.Phase != "pr_opened" || len(d.prompts) != 2 {
		t.Fatalf("outcome = %+v after %d turns, want pr_opened after a repair", out, len(d.prompts))
	}
	if !strings.Contains(d.prompts[1], "changing verify_command on your branch does not change the command that runs") {
		t.Fatalf("repair prompt = %q", d.prompts[1])
	}
}
