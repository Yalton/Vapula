package cli

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/runner"
)

type stubExec struct{ code int }

func (s stubExec) Execute(_ context.Context, _ runner.ExecSpec, stdout, _ io.Writer) runner.ExecResult {
	_, _ = io.WriteString(stdout, "ran-ok\n")
	return runner.ExecResult{ExitCode: s.code, Outcome: "exited"}
}

func TestRunOffloadEndToEndAndExitCodes(t *testing.T) {
	const secret = "0123456789abcdef0123456789abcdef"
	runnerSrv := httptest.NewServer(runner.NewServer(secret, stubExec{code: 0}).Handler())
	defer runnerSrv.Close()

	ctrlSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			RequestB64 string `json:"request_b64"`
			Repo       string `json:"repo"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		raw, _ := base64.RawURLEncoding.DecodeString(body.RequestB64)
		tok, _ := runner.SignTicket(secret, "run-cli-1", "cli", time.Now().Unix()+120, raw, body.Repo)
		_ = json.NewEncoder(w).Encode(ticketLeaseResponse{
			RunID:     "run-cli-1",
			RunnerURL: runnerSrv.URL,
			Ticket:    tok,
			Host:      "pool-1",
		})
	}))
	defer ctrlSrv.Close()

	wd := t.TempDir()
	_ = os.WriteFile(filepath.Join(wd, "hello.txt"), []byte("hi"), 0o644)

	var out, errBuf bytes.Buffer
	code := RunOffload(context.Background(), RunOptions{
		ControllerURL: ctrlSrv.URL,
		WorkDir:       wd,
		Repo:          "org/app",
		Requires:      "go",
		Command:       []string{"go", "test", "./..."},
		Stdout:        &out,
		Stderr:        &errBuf,
	})
	if code != 0 || !strings.Contains(out.String(), "ran-ok") {
		t.Fatalf("code=%d out=%q err=%q", code, out.String(), errBuf.String())
	}

	// Pool busy with wait=0 returns exit 75 with vapula run: prefix.
	busyCtrl := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusServiceUnavailable)
		_ = json.NewEncoder(w).Encode(map[string]any{"reason": "all hosts busy"})
	}))
	defer busyCtrl.Close()

	errBuf.Reset()
	code = RunOffload(context.Background(), RunOptions{
		ControllerURL: busyCtrl.URL,
		WorkDir:       wd,
		Command:       []string{"go", "test"},
		Stdout:        &out,
		Stderr:        &errBuf,
	})
	if code != ExitWaitTimeout || !strings.Contains(errBuf.String(), "vapula run:") {
		t.Fatalf("busy code=%d err=%q, want 75 with vapula run: prefix", code, errBuf.String())
	}
}
