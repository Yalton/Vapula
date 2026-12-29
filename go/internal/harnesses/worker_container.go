package harnesses

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"
)

// A job runs in one long-lived worker container: started once with an idle
// PID 1, then the agent, the verify command and any repair turns run inside
// it with `docker exec`. Everything the agent installs (outside /workspace
// too) is still there when its tests run, and the container outlives a single
// agent process.

// agentPIDFile records the process group of the running agent exec.
const agentPIDFile = "/tmp/.vapula-agent.pid"

// verifyPIDFile records the process group of the running verify exec.
const verifyPIDFile = "/tmp/.vapula-verify.pid"

// verifyExitFile holds the exit status of the last verify exec, written
// inside the container when the command ends. The docker exec client's own
// exit status is not trusted: a client stopped by SIGTERM (vapulad's service
// being stopped) exits 0 although the command never finished.
const verifyExitFile = "/tmp/.vapula-verify.exit"

// AgyAuthEnv names the RunSpec.Env entry holding the host's Antigravity
// sign-in directory (AgyAuthDir); it is mounted, never passed as a variable.
const AgyAuthEnv = "VAPULA_AGY_AUTH_DIR"

// agyAuthMount is where agy (HOME=/tmp) finds its sign-in in a worker.
const agyAuthMount = "/tmp/.gemini"

// WorkerContainerArgs builds the hardened `docker run` arguments for a job's
// worker container. Its command only idles; work arrives through docker exec.
// --init reaps orphaned processes, which would otherwise pile up as zombies
// against --pids-limit.
func WorkerContainerArgs(spec RunSpec) []string {
	image := spec.Image
	if image == "" {
		image = "fleet-worker:latest"
	}
	args := []string{
		"run", "--detach", "--init",
		"--name", spec.WorkerName,
		"--add-host=host.docker.internal:host-gateway",
		"--user", fmt.Sprintf("%d:%d", os.Getuid(), os.Getgid()),
		"--cap-drop=ALL",
		"--security-opt=no-new-privileges",
		"--memory=" + WorkerMemoryLimit,
		"--cpus=2",
		"--pids-limit=512",
		"--ulimit", "core=0", // a crash leaves no core file in the checkout
		"--workdir", "/workspace",
		"--env", "HOME=/tmp",
		"--mount", fmt.Sprintf("type=bind,src=%s,dst=/workspace", spec.WorkspaceDir),
	}
	if spec.ControlDir != "" {
		args = append(args, "--mount", fmt.Sprintf("type=bind,src=%s,dst=%s", spec.ControlDir, ControlMount))
	}
	if spec.Runtime == "opencode" || spec.Runtime == "" {
		args = append(args,
			"--env", "OPENCODE_DISABLE_PROJECT_CONFIG=1",
			"--env", "OPENCODE_DISABLE_DEFAULT_PLUGINS=1",
			"--env", "OPENCODE_DISABLE_AUTOUPDATE=1",
		)
	}
	// The Antigravity sign-in is mounted whenever the job may run agy, not
	// only when its first runtime is agy: a review that moves to Gemini runs
	// in the author's container (vap-tbsm).
	if authSrc := spec.Env[AgyAuthEnv]; authSrc != "" {
		args = append(args, "--mount", fmt.Sprintf("type=bind,src=%s,dst=%s", authSrc, agyAuthMount))
	}
	for k, v := range spec.Env {
		if k != "" && k != AgyAuthEnv && !strings.Contains(k, "=") {
			args = append(args, "--env", k+"="+v)
		}
	}
	return append(args, image, "sleep", "infinity")
}

// StartWorkerContainer removes any container left under the job's name (it
// would mount a deleted workspace) and starts a fresh one.
func StartWorkerContainer(ctx context.Context, dockerBin string, spec RunSpec) error {
	dockerBin = dockerOrDefault(dockerBin)
	if err := removeLeftoverWorker(ctx, dockerBin, spec.WorkerName); err != nil {
		return err
	}
	if spec.ControlDir != "" {
		if err := PrepareControlDir(spec.ControlDir); err != nil {
			return err
		}
	}
	out, err := exec.CommandContext(ctx, dockerBin, WorkerContainerArgs(spec)...).CombinedOutput()
	if err != nil {
		return fmt.Errorf("%w: docker run: %v: %s", ErrStartupEnv, err, strings.TrimSpace(string(out)))
	}
	return nil
}

// removeLeftoverWorker removes the container under name and waits until the
// name is free. A retry reuses its first attempt's worker name, and the
// daemon may still be removing that container when the docker rm client
// gives up, so a run straight after it failed with "the container name is
// already in use" (vap-4xtt).
func removeLeftoverWorker(ctx context.Context, dockerBin, name string) error {
	if name == "" || !containerExists(ctx, dockerBin, name) {
		return nil
	}
	deadline := time.Now().Add(removeWait)
	for {
		forceRemoveContainer(dockerBin, name)
		if !containerExists(ctx, dockerBin, name) {
			return nil
		}
		if time.Now().After(deadline) {
			return fmt.Errorf("%w: the leftover container %s from an earlier attempt could not be removed within %s", ErrStartupEnv, name, removeWait)
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(250 * time.Millisecond):
		}
	}
}

// containerExists reports whether docker knows a container called name.
func containerExists(ctx context.Context, dockerBin, name string) bool {
	ictx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	return exec.CommandContext(ictx, dockerBin, "inspect", "--type", "container", "--format", "{{.Id}}", name).Run() == nil
}

// EnsureWorkerContainer starts the job's container unless it is already
// running. The pipeline normally starts it; a backend used alone starts it here.
//
// A running container that lacks the Antigravity sign-in an agy run needs is
// started again with it: a review that moves to Gemini runs in a container
// started for Claude or Codex (vap-tbsm). The checkout and the control
// directory are bind mounts, so nothing of the job is lost. Only an agy run
// restarts it: any other run may be a turn reattached after vapulad
// restarted, which a new container would kill, and it does not need the
// sign-in.
func EnsureWorkerContainer(ctx context.Context, dockerBin string, spec RunSpec) error {
	dockerBin = dockerOrDefault(dockerBin)
	out, err := exec.CommandContext(ctx, dockerBin, "inspect", "-f",
		"{{.State.Running}} {{range .Mounts}}{{.Destination}},{{end}}", spec.WorkerName).Output()
	if err == nil {
		running, mounts, _ := strings.Cut(strings.TrimSpace(string(out)), " ")
		needsAgy := spec.Runtime == "antigravity" && spec.Env[AgyAuthEnv] != ""
		if running == "true" && (!needsAgy || slices.Contains(strings.Split(mounts, ","), agyAuthMount)) {
			return nil
		}
	}
	return StartWorkerContainer(ctx, dockerBin, spec)
}

// RemoveWorkerContainer deletes the job's container.
func RemoveWorkerContainer(dockerBin, name string) {
	forceRemoveContainer(dockerOrDefault(dockerBin), name)
}

// workerExecArgs runs argv inside the container, recording its process id in
// pidFile. docker exec starts each command as a process-group leader, so the
// id is also the group id, and killWorkerExec stops the whole group: killing
// the docker exec client alone leaves the process running. (setsid is not
// used: on a group leader it forks and exits 0 at once.)
// envNames are passed with -e NAME, taking values from the client's
// environment, so secrets never appear on a command line.
func workerExecArgs(name string, interactive bool, envNames []string, pidFile string, argv ...string) []string {
	args := []string{"exec"}
	if interactive {
		args = append(args, "-i")
	}
	for _, k := range envNames {
		args = append(args, "-e", k)
	}
	args = append(args, "-w", "/workspace", name,
		"sh", "-c", `echo $$ > "$0"; shift; exec "$@"`, pidFile, "--")
	return append(args, argv...)
}

// killWorkerExec kills the process group recorded in pidFile and waits until
// it is gone, so nothing in the container still edits the workspace when the
// caller goes on (for example to commit).
func killWorkerExec(dockerBin, name, pidFile string) {
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	script := `p=$(cat "$1" 2>/dev/null) || exit 0
kill -9 "-$p" 2>/dev/null
i=0
while kill -0 "-$p" 2>/dev/null && [ $i -lt 50 ]; do sleep 0.1; i=$((i+1)); done
rm -f "$1"`
	_ = exec.CommandContext(ctx, dockerOrDefault(dockerBin), "exec", name, "sh", "-c", script, "sh", pidFile).Run()
}

// reapWorkerProcesses kills every process in the container except init and
// its idle sleep. An agent's tools can run in process groups of their own
// (OpenCode starts each shell command under its own pty daemon), so killing
// the agent's group alone may leave them running; when an agent run ends,
// nothing else in the container should be.
func reapWorkerProcesses(dockerBin, name string) {
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	script := `self=$$
for d in /proc/[0-9]*; do
  p=${d#/proc/}
  [ "$p" = 1 ] && continue
  [ "$p" = "$self" ] && continue
  comm=; ppid=
  read -r comm < "$d/comm" 2>/dev/null || continue
  while read -r k v; do [ "$k" = PPid: ] && ppid=$v; done < "$d/status" 2>/dev/null
  [ "$ppid" = 1 ] && [ "$comm" = sleep ] && continue
  [ "$ppid" = "$self" ] && continue
  kill -9 "$p" 2>/dev/null
done
exit 0`
	_ = exec.CommandContext(ctx, dockerOrDefault(dockerBin), "exec", name, "sh", "-c", script).Run()
}

// oomKillCount reads the container's cumulative memory-cgroup OOM kill count.
func oomKillCount(dockerBin, name string) int {
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	// The host's view of the container's cgroup needs nothing from the
	// container, which right after an OOM kill may be too starved to run
	// even cat.
	if id, err := exec.CommandContext(ctx, dockerOrDefault(dockerBin), "inspect", "-f", "{{.Id}}", name).Output(); err == nil {
		path := "/sys/fs/cgroup/system.slice/docker-" + strings.TrimSpace(string(id)) + ".scope/memory.events"
		if raw, err := os.ReadFile(path); err == nil {
			return parseOOMKills(string(raw))
		}
	}
	for try := 0; try < 3; try++ {
		out, err := exec.CommandContext(ctx, dockerOrDefault(dockerBin), "exec", name, "cat", "/sys/fs/cgroup/memory.events").Output()
		if err == nil {
			return parseOOMKills(string(out))
		}
		time.Sleep(200 * time.Millisecond)
	}
	return 0
}

// ExecResult is the outcome of a command run inside a worker container.
type ExecResult struct {
	ExitCode int
	// Output is the combined stdout and stderr, trimmed to its last
	// maxExecOutput bytes.
	Output string
	// OOM is true when the memory cgroup killed a process during the run.
	OOM bool
}

const maxExecOutput = 64 * 1024

// RunInWorker runs argv in the job's container (in /workspace) and streams its
// output as "verify_output" events in batches, so the idle timer sees a test
// run that prints and stops one that hangs silently. When ctx ends, the whole
// process group is killed.
func RunInWorker(ctx context.Context, dockerBin, name string, argv []string, emit func(Event)) (ExecResult, error) {
	dockerBin = dockerOrDefault(dockerBin)
	oomBefore := oomKillCount(dockerBin, name)
	cmd := exec.Command(dockerBin, verifyExecArgs(name, argv...)...)
	pr, pw, err := os.Pipe()
	if err != nil {
		return ExecResult{}, err
	}
	cmd.Stdout, cmd.Stderr = pw, pw
	if err := cmd.Start(); err != nil {
		pr.Close()
		pw.Close()
		return ExecResult{}, fmt.Errorf("docker exec: %w", err)
	}
	pw.Close()

	var (
		mu    sync.Mutex
		out   []byte
		batch []byte
		last  = time.Now()
	)
	flush := func() {
		if len(batch) > 0 && emit != nil {
			emit(Event{ID: fmt.Sprintf("verify-%d", time.Now().UnixNano()), Kind: "verify_output", Text: string(batch), Timestamp: time.Now()})
		}
		batch, last = nil, time.Now()
	}
	readDone := make(chan struct{})
	go func() {
		// Read in chunks, not lines: a test printing progress dots, or one
		// very long line, is still activity and must never stall the pipe.
		defer close(readDone)
		buf := make([]byte, 32*1024)
		for {
			n, rerr := pr.Read(buf)
			if n > 0 {
				mu.Lock()
				out = append(out, buf[:n]...)
				if len(out) > 2*maxExecOutput {
					out = append([]byte(nil), out[len(out)-maxExecOutput:]...)
				}
				batch = append(batch, buf[:n]...)
				if len(batch) >= 8*1024 || time.Since(last) > 2*time.Second {
					flush()
				}
				mu.Unlock()
			}
			if rerr != nil {
				return
			}
		}
	}()
	waitDone := make(chan error, 1)
	go func() { waitDone <- cmd.Wait() }()

	var waitErr error
	select {
	case waitErr = <-waitDone:
	case <-ctx.Done():
		killWorkerExec(dockerBin, name, verifyPIDFile)
		_ = cmd.Process.Kill()
		<-waitDone
		waitErr = ctx.Err()
	}
	<-readDone
	pr.Close()
	mu.Lock()
	flush()
	text := string(out)
	mu.Unlock()
	if len(text) > maxExecOutput {
		text = text[len(text)-maxExecOutput:]
	}
	res := ExecResult{Output: text, OOM: oomKillCount(dockerBin, name) > oomBefore}
	if ctx.Err() != nil {
		return res, ctx.Err()
	}
	var exitErr *exec.ExitError
	if waitErr != nil && !errors.As(waitErr, &exitErr) {
		return res, waitErr
	}
	code, ok := readVerifyExit(dockerBin, name)
	if !ok {
		return res, fmt.Errorf("the verify command ended without recording its exit status (docker exec client: %v); it did not finish", clientExit(waitErr))
	}
	res.ExitCode = code
	return res, nil
}

// verifyExecArgs runs argv like workerExecArgs, but the shell stays the
// group leader and records argv's exit status in verifyExitFile. A run that
// is killed records nothing.
func verifyExecArgs(name string, argv ...string) []string {
	return append([]string{"exec", "-w", "/workspace", name,
		"sh", "-c", `x=$1; echo $$ > "$0"; rm -f "$x"; shift 2; "$@"; echo $? > "$x.tmp" && mv "$x.tmp" "$x"`,
		verifyPIDFile, verifyExitFile, "--"}, argv...)
}

// readVerifyExit reads the exit status the last verify exec recorded.
func readVerifyExit(dockerBin, name string) (int, bool) {
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	out, err := exec.CommandContext(ctx, dockerBin, "exec", name, "cat", verifyExitFile).Output()
	if err != nil {
		return 0, false
	}
	code, err := strconv.Atoi(strings.TrimSpace(string(out)))
	if err != nil {
		return 0, false
	}
	return code, true
}

func clientExit(err error) string {
	if err == nil {
		return "exit 0"
	}
	return err.Error()
}

// execExitReason explains a docker exec client's exit code in words.
func execExitReason(code int) string {
	switch code {
	case 0:
		return "the agent process exited normally before finishing its turn"
	case 126, 127:
		return fmt.Sprintf("the agent command could not be started in the container (exit %d)", code)
	case 137:
		return "the agent was killed with SIGKILL (exit 137: out of memory or killed from outside)"
	case 139:
		return "the agent crashed with a segmentation fault (exit 139)"
	case 143:
		return "the agent was stopped with SIGTERM (exit 143)"
	case -1:
		return "the docker exec client was killed before the agent exited"
	}
	return fmt.Sprintf("the agent exited with status %d", code)
}

func dockerOrDefault(bin string) string {
	if bin == "" {
		return "docker"
	}
	return bin
}

// WorkerRunning reports whether a job's worker container is running.
func WorkerRunning(ctx context.Context, dockerBin, name string) bool {
	out, err := exec.CommandContext(ctx, dockerOrDefault(dockerBin), "inspect", "-f", "{{.State.Running}}", name).Output()
	return err == nil && strings.TrimSpace(string(out)) == "true"
}

// StopWorkerRun stops a verify run left behind in the container, as when
// vapulad stopped while it ran (its docker exec client died, not the run).
func StopWorkerRun(dockerBin, name string) {
	killWorkerExec(dockerOrDefault(dockerBin), name, verifyPIDFile)
}
