package harnesses

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

// Agents run detached inside their worker container (docker exec -d) and
// talk to vapulad through files in a per-job control directory, mounted at
// ControlMount. No pipe connects vapulad to an agent, so vapulad can stop
// and start again while the agent keeps working: it reopens the files and
// carries on where the logs say the conversation is.
//
// For each agent process (a run) the directory holds:
//
//	<run>.in    requests vapulad appended (the agent's stdin, followed)
//	<run>.out   the agent's stdout, read by vapulad from offset 0
//	<run>.err   the agent's stderr
//	<run>.pid   the wrapper's pid, also its process group
//	<run>.oom0  the container's oom_kill count when the run started
//	<run>.exit  the agent's exit code, written when it exits
const (
	ControlMount  = "/vapula-ctl"
	controlLayout = "1"
	layoutFile    = "layout"
)

// ErrControlLayout means a control directory was written by a Vapula with a
// different file layout, so its agent cannot be reattached.
var ErrControlLayout = errors.New("control directory has another layout")

// errAgentVanished means the agent's process is gone without an exit code,
// or its container stopped.
var errAgentVanished = errors.New("the agent process is gone and left no exit code")

// PrepareControlDir creates a job's control directory, or checks that an
// existing one has this Vapula's layout.
func PrepareControlDir(dir string) error {
	if dir == "" {
		return fmt.Errorf("%w: no control directory", ErrStartupEnv)
	}
	if raw, err := os.ReadFile(filepath.Join(dir, layoutFile)); err == nil {
		if strings.TrimSpace(string(raw)) != controlLayout {
			return fmt.Errorf("%w: %s has layout %q, want %q", ErrControlLayout, dir, strings.TrimSpace(string(raw)), controlLayout)
		}
		return nil
	}
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return fmt.Errorf("%w: control directory: %v", ErrStartupEnv, err)
	}
	return os.WriteFile(filepath.Join(dir, layoutFile), []byte(controlLayout+"\n"), 0o644)
}

// agentRun names one agent process's files in the control directory.
type agentRun struct {
	hostDir string
	name    string
}

func (a agentRun) host(ext string) string   { return filepath.Join(a.hostDir, a.name+"."+ext) }
func (a agentRun) inside(ext string) string { return ControlMount + "/" + a.name + "." + ext }

// started reports whether the run's process was launched.
func (a agentRun) started() bool {
	_, err := os.Stat(a.host("pid"))
	return err == nil
}

// exitCode returns the agent's exit code once it has exited.
func (a agentRun) exitCode() (int, bool) {
	raw, err := os.ReadFile(a.host("exit"))
	if err != nil {
		return 0, false
	}
	code, err := strconv.Atoi(strings.TrimSpace(string(raw)))
	if err != nil {
		return -1, true
	}
	return code, true
}

func (a agentRun) oomBaseline() int {
	raw, _ := os.ReadFile(a.host("oom0"))
	n, _ := strconv.Atoi(strings.TrimSpace(string(raw)))
	return n
}

// errTail returns the end of the agent's stderr.
func (a agentRun) errTail(max int) string {
	raw, _ := os.ReadFile(a.host("err"))
	s := strings.TrimSpace(string(raw))
	if len(s) > max {
		s = s[len(s)-max:]
	}
	return s
}

// The wrapper records its pid (its process group, as a docker exec process
// leads one), runs the agent and records its exit code. With stdin, the
// agent reads every line appended to <run>.in; kill 0 then ends the tail.
const (
	agentWrapperStdin = `p="$0"; echo $$ > "$p.pid"; tail -n +1 -f "$p.in" | { "$@" > "$p.out" 2> "$p.err"; echo $? > "$p.exit.tmp"; mv "$p.exit.tmp" "$p.exit"; kill 0; }`
	agentWrapperNoIn  = `p="$0"; echo $$ > "$p.pid"; "$@" < /dev/null > "$p.out" 2> "$p.err"; echo $? > "$p.exit.tmp"; mv "$p.exit.tmp" "$p.exit"`
)

// startAgentArgs builds the docker exec -d command for a run. Secrets travel
// as -e NAME, valued from vapulad's environment, never on a command line.
func startAgentArgs(worker string, a agentRun, envNames []string, stdin bool, argv []string) []string {
	args := []string{"exec", "-d"}
	for _, n := range envNames {
		args = append(args, "-e", n)
	}
	script := agentWrapperNoIn
	if stdin {
		script = agentWrapperStdin
	}
	args = append(args, "-w", "/workspace", worker, "sh", "-c", script, ControlMount+"/"+a.name)
	return append(args, argv...)
}

// startAgent launches a run detached in the worker container.
func startAgent(ctx context.Context, dockerBin, worker string, a agentRun, env, envNames []string, stdin bool, argv []string) error {
	for _, ext := range []string{"in", "out", "err"} {
		if err := os.WriteFile(a.host(ext), nil, 0o644); err != nil {
			return fmt.Errorf("%w: control file: %v", ErrStartupEnv, err)
		}
	}
	_ = os.Remove(a.host("exit"))
	_ = os.WriteFile(a.host("oom0"), []byte(strconv.Itoa(oomKillCount(dockerBin, worker))+"\n"), 0o644)
	cmd := exec.CommandContext(ctx, dockerOrDefault(dockerBin), startAgentArgs(worker, a, envNames, stdin, argv)...)
	cmd.Env = env
	if out, err := cmd.CombinedOutput(); err != nil {
		return fmt.Errorf("%w: docker exec: %v %s", ErrStartupEnv, err, strings.TrimSpace(string(out)))
	}
	// The pid file marks the run as started; wait for it so that stopping
	// the run right away finds its process group.
	for deadline := time.Now().Add(15 * time.Second); !a.started(); {
		if time.Now().After(deadline) {
			return fmt.Errorf("%w: the agent wrapper did not start", ErrStartupEnv)
		}
		time.Sleep(50 * time.Millisecond)
	}
	return nil
}

// stopAgent kills a run's process group and anything else it left in the
// container.
func stopAgent(dockerBin, worker string, a agentRun) {
	killWorkerExec(dockerBin, worker, a.inside("pid"))
	reapWorkerProcesses(dockerBin, worker)
}

// agentAlive reports whether the run's wrapper still runs in a running
// container.
func agentAlive(dockerBin, worker string, a agentRun) bool {
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	err := exec.CommandContext(ctx, dockerOrDefault(dockerBin), "exec", worker, "sh", "-c", `kill -0 "$(cat "$0")"`, a.inside("pid")).Run()
	if ctx.Err() != nil {
		return true // docker is slow, not proof the agent is gone
	}
	return err == nil
}

// appendWriter appends each Write to a file in one write(2), so a request
// is never interleaved with another or left half written by vapulad.
type appendWriter struct{ path string }

func (w appendWriter) Write(p []byte) (int, error) {
	f, err := os.OpenFile(w.path, os.O_WRONLY|os.O_APPEND, 0)
	if err != nil {
		return 0, err
	}
	n, err := f.Write(p)
	if cerr := f.Close(); err == nil {
		err = cerr
	}
	return n, err
}

// outFollower reads a run's stdout file like a pipe: it waits for more data
// and ends with io.EOF once the agent has exited and all of it is read.
type outFollower struct {
	ctx   context.Context
	f     *os.File
	run   agentRun
	alive func() bool
	poll  time.Duration
	check time.Duration
}

func newOutFollower(ctx context.Context, a agentRun, alive func() bool) (*outFollower, error) {
	f, err := os.Open(a.host("out"))
	if err != nil {
		return nil, fmt.Errorf("%w: agent output: %v", ErrStartupEnv, err)
	}
	return &outFollower{ctx: ctx, f: f, run: a, alive: alive, poll: 200 * time.Millisecond, check: 10 * time.Second}, nil
}

func (r *outFollower) Close() error { return r.f.Close() }

func (r *outFollower) Read(p []byte) (int, error) {
	lastCheck := time.Now()
	for {
		n, err := r.f.Read(p)
		if n > 0 {
			return n, nil
		}
		if err != nil && err != io.EOF {
			return 0, err
		}
		if _, done := r.run.exitCode(); done {
			// Output written just before the exit file.
			if n, _ := r.f.Read(p); n > 0 {
				return n, nil
			}
			return 0, io.EOF
		}
		if r.ctx.Err() != nil {
			return 0, r.ctx.Err()
		}
		if r.alive != nil && time.Since(lastCheck) >= r.check {
			lastCheck = time.Now()
			if !r.alive() {
				if _, done := r.run.exitCode(); !done {
					return 0, errAgentVanished
				}
			}
		}
		select {
		case <-r.ctx.Done():
			return 0, r.ctx.Err()
		case <-time.After(r.poll):
		}
	}
}

// waitForExit waits up to d for the run's exit code.
func waitForExit(a agentRun, d time.Duration) (int, bool) {
	for deadline := time.Now().Add(d); ; {
		if code, ok := a.exitCode(); ok {
			return code, true
		}
		if time.Now().After(deadline) {
			return 0, false
		}
		time.Sleep(100 * time.Millisecond)
	}
}
