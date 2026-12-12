package harnesses

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"testing"
	"time"
)

// A verify run is killed when its job is stopped or goes idle, but left
// running when vapulad itself stops; only its own run id's exit status
// counts (vap-yvf0).
func TestFollowVerifyFilesKillsOnlyWhenVapuladIsNotStopping(t *testing.T) {
	old := verifyPoll
	verifyPoll = 10 * time.Millisecond
	defer func() { verifyPoll = old }()
	dir := t.TempDir()
	_ = os.WriteFile(filepath.Join(dir, "verify.pid"), []byte("1\n"), 0o644)
	_ = os.WriteFile(filepath.Join(dir, "verify.out"), []byte("running\n"), 0o644)
	alive := func() bool { return true }

	for name, cause := range map[string]error{"owner stop": errors.New("stopped"), "shutdown": ErrShutdown} {
		killed := false
		ctx, cancel := context.WithCancelCause(context.Background())
		go func() { time.Sleep(50 * time.Millisecond); cancel(cause) }()
		_, err := FollowVerifyFiles(ctx, dir, "run-1", alive, func() { killed = true }, nil)
		if err == nil {
			t.Fatalf("%s: no error", name)
		}
		if want := cause != ErrShutdown; killed != want {
			t.Fatalf("%s: killed = %v, want %v", name, killed, want)
		}
	}

	// An exit file from another run is not this run's result.
	_ = os.WriteFile(filepath.Join(dir, "verify.exit"), []byte("run-0 0\n"), 0o644)
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	if _, err := FollowVerifyFiles(ctx, dir, "run-1", alive, func() {}, nil); err == nil {
		t.Fatal("took another run's exit status")
	}
	_ = os.WriteFile(filepath.Join(dir, "verify.exit"), []byte("run-1 3\n"), 0o644)
	res, err := FollowVerifyFiles(context.Background(), dir, "run-1", alive, func() {}, nil)
	if err != nil || res.ExitCode != 3 || res.Output != "running\n" {
		t.Fatalf("result = %+v %v, want exit 3 with the output", res, err)
	}
}
