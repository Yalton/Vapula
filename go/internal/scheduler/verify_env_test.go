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
		if got, _ := missingEnv(out); got != want {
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
	// The fault bead keeps the detail as CleanDetailText cuts it to 1200
	// characters (server maxFaultDetail): the fix must survive the cut.
	onBead := store.CleanDetailText(out.ErrorDetail, 1200)
	for _, want := range []string{"needs a Docker daemon", "stopped repairing", "verify_command in .fleet.json on `main`", "PR #7"} {
		if !strings.Contains(onBead, want) {
			t.Fatalf("fault detail = %q, want %q", onBead, want)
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

// A missing tool may be one the agent installs in its turn, so it gets one
// repair turn; still missing on the branch and the base, the job stops.
func TestMissingToolGetsOneRepairThenStops(t *testing.T) {
	d := &turnDriver{turns: []map[string]string{{"work.txt": "x\n"}, {"more.txt": "y\n"}}}
	out, _, _ := runVerifyPipeline(t, "echo 'sh: 1: shellcheck: not found'; exit 127", d)
	if out.Phase != "verify_failed_pr_open" || len(d.prompts) != 2 {
		t.Fatalf("outcome = %+v after %d turns, want verify_failed_pr_open after one repair", out, len(d.prompts))
	}
	if !strings.Contains(out.ErrorDetail, "needs the tool `shellcheck`") {
		t.Fatalf("error detail = %q", out.ErrorDetail)
	}
}
