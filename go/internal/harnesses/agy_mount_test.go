package harnesses

import (
	"context"
	"os"
	"strings"
	"testing"
)

// The Antigravity sign-in is mounted in a job's container whenever the job
// carries it, whatever runtime starts the container: a review that moves to
// Gemini runs in a container started for Claude (vap-tbsm).
func TestWorkerContainerMountsTheAgySignInForAnyRuntime(t *testing.T) {
	for _, rt := range []string{"claude-code", "codex", "antigravity"} {
		args := strings.Join(WorkerContainerArgs(RunSpec{WorkerName: "w", Runtime: rt, WorkspaceDir: "/tmp/ws",
			Env: map[string]string{AgyAuthEnv: "/srv/agy/.gemini"}}), " ")
		if !strings.Contains(args, "type=bind,src=/srv/agy/.gemini,dst=/tmp/.gemini") {
			t.Errorf("%s: no sign-in mount: %s", rt, args)
		}
		if strings.Contains(args, AgyAuthEnv+"=") {
			t.Errorf("%s: the sign-in path is passed as a variable: %s", rt, args)
		}
	}
}

// fakeInspectDocker answers inspect with the given running state and mounts and
// records every other call.
func fakeInspectDocker(t *testing.T, inspect string) (bin, calls string) {
	dir := t.TempDir()
	bin, calls = dir+"/docker", dir+"/calls"
	script := "#!/bin/sh\necho \"$*\" >> " + calls + "\ncase \"$1\" in inspect) " +
		"case \"$*\" in *Mounts*) echo '" + inspect + "';; *) exit 1;; esac;; esac\nexit 0\n"
	if err := os.WriteFile(bin, []byte(script), 0o755); err != nil {
		t.Fatal(err)
	}
	return bin, calls
}

// A running container is kept unless the run needs the sign-in and the
// container was started without it; then it is started again with it.
func TestEnsureWorkerContainerAddsAMissingAgySignIn(t *testing.T) {
	needs := map[string]string{AgyAuthEnv: "/srv/agy/.gemini"}
	for name, tc := range map[string]struct {
		inspect string
		runtime string
		env     map[string]string
		restart bool
	}{
		"no sign-in needed":     {inspect: "true /workspace,/vapula-ctl,", runtime: "antigravity", restart: false},
		"sign-in already there": {inspect: "true /workspace,/tmp/.gemini,", runtime: "antigravity", env: needs, restart: false},
		"sign-in missing":       {inspect: "true /workspace,/vapula-ctl,", runtime: "antigravity", env: needs, restart: true},
		"container not running": {inspect: "false /workspace,", runtime: "claude-code", restart: true},
		// A reattached Claude or local turn is never killed by a restart,
		// although its job carries the sign-in for a later Gemini review.
		"other runtime keeps its container": {inspect: "true /workspace,/vapula-ctl,", runtime: "opencode", env: needs, restart: false},
	} {
		bin, calls := fakeInspectDocker(t, tc.inspect)
		err := EnsureWorkerContainer(context.Background(), bin, RunSpec{WorkerName: "fleet-worker-t", Runtime: tc.runtime, WorkspaceDir: t.TempDir(), Env: tc.env})
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		raw, _ := os.ReadFile(calls)
		ran := strings.Contains(string(raw), "run --detach")
		if ran != tc.restart {
			t.Errorf("%s: started a container %v, want %v (calls %q)", name, ran, tc.restart, raw)
		}
		if tc.restart && tc.env != nil && !strings.Contains(string(raw), "dst=/tmp/.gemini") {
			t.Errorf("%s: restarted without the sign-in: %q", name, raw)
		}
	}
}
