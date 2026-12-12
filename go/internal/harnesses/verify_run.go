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

// A job's main verify run survives a vapulad restart, like its agent does
// (vap-yvf0). It is started detached (docker exec -d) and writes to the
// job's control directory:
//
//	verify.pid   the wrapper's pid, also its process group
//	verify.out   the command's stdout and stderr
//	verify.oom0  the container's oom_kill count when the run started
//	verify.exit  "<run id> <exit code>", written when the command ends
//
// vapulad follows verify.out and waits for verify.exit. When vapulad stops
// (ErrShutdown), the run carries on, and the next vapulad follows it again
// by its run id. Any other end of the context (the owner's stop, the idle
// limit) kills it.

// ErrShutdown is the cancel cause of vapulad's own context when the service
// stops. A verify run that sees it is left running for the next vapulad.
var ErrShutdown = errors.New("vapulad is stopping")

// ShuttingDown reports whether ctx ended because vapulad is stopping.
func ShuttingDown(ctx context.Context) bool {
	return ctx.Err() != nil && errors.Is(context.Cause(ctx), ErrShutdown)
}

// VerifyRunName is the file name prefix of a verify run in the control
// directory.
const VerifyRunName = "verify"

// VerifyRunArgv wraps argv so it records its pid, output and exit status
// under prefix (a control-directory path inside the container).
func VerifyRunArgv(prefix, id string, argv []string) []string {
	return append([]string{"sh", "-c",
		`p=$0; id=$1; shift 2; echo $$ > "$p.pid"; "$@" > "$p.out" 2>&1; echo "$id $?" > "$p.exit.tmp" && mv "$p.exit.tmp" "$p.exit"`,
		prefix, id, "--"}, argv...)
}

// ClearVerifyRun removes what an earlier verify run left in ctlDir.
func ClearVerifyRun(ctlDir string) error {
	for _, ext := range []string{"pid", "out", "oom0", "exit", "exit.tmp"} {
		if err := os.Remove(filepath.Join(ctlDir, VerifyRunName+"."+ext)); err != nil && !os.IsNotExist(err) {
			return err
		}
	}
	return nil
}

// StartVerifyRun starts argv detached in the job's container as run id.
func StartVerifyRun(ctx context.Context, dockerBin, name, ctlDir, id string, argv []string) error {
	dockerBin = dockerOrDefault(dockerBin)
	if err := ClearVerifyRun(ctlDir); err != nil {
		return err
	}
	_ = os.WriteFile(filepath.Join(ctlDir, VerifyRunName+".oom0"), []byte(strconv.Itoa(oomKillCount(dockerBin, name))+"\n"), 0o644)
	args := append([]string{"exec", "-d", "-w", "/workspace", name}, VerifyRunArgv(ControlMount+"/"+VerifyRunName, id, argv)...)
	if out, err := exec.CommandContext(ctx, dockerBin, args...).CombinedOutput(); err != nil {
		return fmt.Errorf("docker exec: %v: %s", err, strings.TrimSpace(string(out)))
	}
	return nil
}

// FollowVerifyRun waits for run id in the job's container and returns its
// result, streaming its output to emit.
func FollowVerifyRun(ctx context.Context, dockerBin, name, ctlDir, id string, emit func(Event)) (ExecResult, error) {
	dockerBin = dockerOrDefault(dockerBin)
	pidFile := ControlMount + "/" + VerifyRunName + ".pid"
	alive := func() bool {
		c, cancel := context.WithTimeout(context.Background(), 15*time.Second)
		defer cancel()
		return exec.CommandContext(c, dockerBin, "exec", name, "sh", "-c", `kill -0 "$(cat "$0")" 2>/dev/null`, pidFile).Run() == nil
	}
	kill := func() { killWorkerExec(dockerBin, name, pidFile) }
	res, err := FollowVerifyFiles(ctx, ctlDir, id, alive, kill, emit)
	if raw, rerr := os.ReadFile(filepath.Join(ctlDir, VerifyRunName+".oom0")); rerr == nil {
		if before, aerr := strconv.Atoi(strings.TrimSpace(string(raw))); aerr == nil {
			res.OOM = oomKillCount(dockerBin, name) > before
		}
	}
	return res, err
}

// verifyPoll is how often FollowVerifyFiles reads the run's files.
var verifyPoll = 500 * time.Millisecond

// FollowVerifyFiles follows the verify run id whose files are in ctlDir.
// alive reports whether its process still runs; kill stops it. The run is
// killed when ctx ends, unless vapulad is stopping (ErrShutdown).
func FollowVerifyFiles(ctx context.Context, ctlDir, id string, alive func() bool, kill func(), emit func(Event)) (ExecResult, error) {
	outPath := filepath.Join(ctlDir, VerifyRunName+".out")
	var (
		out       []byte
		offset    int64
		batch     []byte
		lastFlush = time.Now()
		started   = time.Now()
		lastAlive = time.Now()
		dead      int
	)
	flush := func() {
		if len(batch) > 0 && emit != nil {
			emit(Event{ID: fmt.Sprintf("verify-%d", time.Now().UnixNano()), Kind: "verify_output", Text: string(batch), Timestamp: time.Now()})
		}
		batch, lastFlush = nil, time.Now()
	}
	read := func() {
		f, err := os.Open(outPath)
		if err != nil {
			return
		}
		defer f.Close()
		if _, err := f.Seek(offset, io.SeekStart); err != nil {
			return
		}
		buf, _ := io.ReadAll(f)
		offset += int64(len(buf))
		out = append(out, buf...)
		if len(out) > 2*maxExecOutput {
			out = append([]byte(nil), out[len(out)-maxExecOutput:]...)
		}
		batch = append(batch, buf...)
		if len(batch) >= 8*1024 || (len(batch) > 0 && time.Since(lastFlush) > 2*time.Second) {
			flush()
		}
	}
	result := func() ExecResult {
		flush()
		text := string(out)
		if len(text) > maxExecOutput {
			text = text[len(text)-maxExecOutput:]
		}
		return ExecResult{Output: text}
	}
	tick := time.NewTicker(verifyPoll)
	defer tick.Stop()
	for {
		read()
		if code, ok := readVerifyRunExit(ctlDir, id); ok {
			read()
			res := result()
			res.ExitCode = code
			return res, nil
		}
		if time.Since(lastAlive) > 5*time.Second {
			lastAlive = time.Now()
			_, pidErr := os.Stat(filepath.Join(ctlDir, VerifyRunName+".pid"))
			switch {
			case pidErr != nil && time.Since(started) > time.Minute:
				return result(), errors.New("the verify command never started in the worker")
			case pidErr == nil && !alive():
				// Twice in a row, so a run that just wrote its exit file
				// is not taken for a dead one.
				if dead++; dead >= 2 {
					if code, ok := readVerifyRunExit(ctlDir, id); ok {
						res := result()
						res.ExitCode = code
						return res, nil
					}
					return result(), errors.New("the verify command ended without recording its exit status; it did not finish")
				}
			default:
				dead = 0
			}
		}
		select {
		case <-ctx.Done():
			if !ShuttingDown(ctx) {
				kill()
			}
			return result(), ctx.Err()
		case <-tick.C:
		}
	}
}

// readVerifyRunExit reads the exit status run id recorded, if it ended.
func readVerifyRunExit(ctlDir, id string) (int, bool) {
	raw, err := os.ReadFile(filepath.Join(ctlDir, VerifyRunName+".exit"))
	if err != nil {
		return 0, false
	}
	got, code, ok := strings.Cut(strings.TrimSpace(string(raw)), " ")
	if !ok || got != id {
		return 0, false
	}
	n, err := strconv.Atoi(code)
	return n, err == nil
}
