package main

import (
	"bufio"
	"encoding/json"
	"errors"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"

	"vapula.dev/vapula/internal/providercheck"
)

var testBin string

func TestMain(m *testing.M) {
	dir, err := os.MkdirTemp("", "vapula-providercheck-test-")
	if err != nil {
		panic(err)
	}
	testBin = filepath.Join(dir, "vapula-providercheck")
	if out, err := exec.Command("go", "build", "-o", testBin, ".").CombinedOutput(); err != nil {
		_ = os.RemoveAll(dir)
		panic("go build vapula-providercheck: " + err.Error() + "\n" + string(out))
	}
	code := m.Run()
	_ = os.RemoveAll(dir)
	os.Exit(code)
}

// fakeDockerScript emulates docker for /credits, worker containers, docker exec,
// and docker rm -f without launching real containers or provider turns.
const fakeDockerScript = `#!/usr/bin/env bash
set -euo pipefail
echo "docker $*" >> "$FAKE_LOG"
case "${1:-}" in
  rm)
    echo "$*" >> "$FAKE_REMOVED"
    exit 0 ;;
  inspect)
    name="${@: -1}"
    [ -f "$FAKE_DIR/$name.ws" ] && { echo true; exit 0; }
    exit 1 ;;
  run)
    if [[ "$*" == *"/credits"* ]]; then
      case "${FAKE_CREDITS:-zero}" in
        zero) echo '{"command":{"data":{"remaining_credits":0}}}'; exit 0 ;;
        paid) echo '{"command":{"data":{"remaining_credits":5}}}'; exit 0 ;;
        unreadable) echo 'boom' >&2; exit 1 ;;
        signed_out) echo 'Error: Please sign in' >&2; exit 1 ;;
      esac
    fi
    name=""; ws=""; ctl=""
    for ((i=1; i<=$#; i++)); do
      arg="${!i}"
      if [ "$arg" = "--name" ]; then
        j=$((i+1)); name="${!j}"
      elif [[ "$arg" == type=bind,src=*,dst=/workspace* ]]; then
        ws="${arg#type=bind,src=}"; ws="${ws%%,dst=*}"
      elif [[ "$arg" == type=bind,src=*,dst=/*ctl* ]]; then
        ctl="${arg#type=bind,src=}"; ctl="${ctl%%,dst=*}"
      fi
    done
    [ -n "$name" ] && printf '%s' "$ws" > "$FAKE_DIR/$name.ws"
    [ -n "$name" ] && printf '%s' "$ctl" > "$FAKE_DIR/$name.ctl"
    exit 0 ;;
  exec)
    name=""
    for arg in "$@"; do
      if [[ "$arg" == vapula-worker-providercheck-* ]]; then name="$arg"; break; fi
    done
    [ -n "$name" ] || exit 0
    # agentAlive (kill -0) stays alive; stopAgent / reap exits cleanly.
    if [[ "$*" == *"kill -0"* ]]; then
      [ -f "$FAKE_DIR/$name.alive" ] && exit 0
      exit 1
    fi
    if [[ "$*" == *"kill "* ]] || [ -f "$FAKE_DIR/$name.ran" ]; then
      exit 0
    fi
    touch "$FAKE_DIR/$name.ran"
    ws="$(cat "$FAKE_DIR/$name.ws")"
    ctl="$(cat "$FAKE_DIR/$name.ctl")"
    case "${FAKE_TURN:-pass}" in
      pass)
        id="${name##*-}"
        printf 'ok-%s\n' "$id" > "$ws/provider-check.txt"
        printf '1\n' > "$ctl/turn-0.pid"
        printf '{"type":"result","subtype":"success","result":"done"}\n' > "$ctl/turn-0.out"
        printf '0\n' > "$ctl/turn-0.exit"
        exit 0 ;;
      usage_limit)
        printf '1\n' > "$ctl/turn-0.pid"
        printf '' > "$ctl/turn-0.out"
        printf 'usage limit reached\n' > "$ctl/turn-0.err"
        printf '1\n' > "$ctl/turn-0.exit"
        exit 0 ;;
      hang)
        touch "$FAKE_DIR/$name.alive"
        printf '' > "$ctl/turn-0.out"
        printf '1\n' > "$ctl/turn-0.pid"
        printf '%s\n' "$name" >> "$FAKE_STARTED"
        exit 0 ;;
    esac ;;
esac
exit 0
`

type harnessEnv struct {
	root    string
	home    string
	state   string
	agyHome string
	binDir  string
	fakeDir string
	log     string
	removed string
	started string
}

func newHarnessEnv(t *testing.T, withAgy bool) harnessEnv {
	t.Helper()
	// Short temp dir keeps Unix socket paths well under Linux's 108-byte limit.
	root, err := os.MkdirTemp("", "pc-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.RemoveAll(root) })
	h := harnessEnv{
		root:    root,
		home:    filepath.Join(root, "h"),
		state:   filepath.Join(root, "s"),
		agyHome: filepath.Join(root, "a"),
		binDir:  filepath.Join(root, "b"),
		fakeDir: filepath.Join(root, "f"),
		log:     filepath.Join(root, "docker.log"),
		removed: filepath.Join(root, "removed.log"),
		started: filepath.Join(root, "started"),
	}
	for _, d := range []string{h.home, h.state, h.binDir, h.fakeDir} {
		if err := os.MkdirAll(d, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(h.binDir, "docker"), []byte(fakeDockerScript), 0o755); err != nil {
		t.Fatal(err)
	}
	if withAgy {
		tok := filepath.Join(h.agyHome, ".gemini", "antigravity-cli", "antigravity-oauth-token")
		if err := os.MkdirAll(filepath.Dir(tok), 0o700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(tok, []byte("fake-token"), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	return h
}

func (h harnessEnv) env(extra ...string) []string {
	base := []string{
		"PATH=" + h.binDir + ":" + os.Getenv("PATH"),
		"HOME=" + h.home,
		"VAPULA_STATE_DIR=" + h.state,
		"FLEET_ANTIGRAVITY_HOME=" + h.agyHome,
		"FAKE_DIR=" + h.fakeDir,
		"FAKE_LOG=" + h.log,
		"FAKE_REMOVED=" + h.removed,
		"FAKE_STARTED=" + h.started,
	}
	return append(base, extra...)
}

func exitCode(t *testing.T, err error) int {
	t.Helper()
	if err == nil {
		return 0
	}
	var ee *exec.ExitError
	if errors.As(err, &ee) {
		return ee.ExitCode()
	}
	t.Fatalf("unexpected exec error: %v", err)
	return -1
}

func startFakeBroker(t *testing.T, home string, providers map[string]any) {
	t.Helper()
	sock := filepath.Join(home, "agent-fleet", "broker", "admin.sock")
	if err := os.MkdirAll(filepath.Dir(sock), 0o700); err != nil {
		t.Fatal(err)
	}
	ln, err := net.Listen("unix", sock)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = ln.Close() })
	go func() {
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			line, _ := bufio.NewReader(conn).ReadString('\n')
			var req map[string]any
			_ = json.Unmarshal([]byte(line), &req)
			switch req["op"] {
			case "status":
				_ = json.NewEncoder(conn).Encode(map[string]any{"ok": true, "providers": providers})
			case "register":
				_ = json.NewEncoder(conn).Encode(map[string]any{"ok": true, "token": "grant-tok"})
			default:
				_ = json.NewEncoder(conn).Encode(map[string]any{"ok": true})
			}
			_ = conn.Close()
		}
	}()
}

// Point 1: exit 11 whenever a provider was not really tried or gave no clear answer.
func TestExit11WhenNotReallyChecked(t *testing.T) {
	for name, tc := range map[string]struct {
		credits string
		turn    string
		overCap bool
		wantOut string
	}{
		"non-zero credits":   {credits: "paid", turn: "pass", wantOut: "paid AI credits"},
		"unreadable credits": {credits: "unreadable", turn: "pass", wantOut: "could not be read"},
		"out of usage":       {credits: "zero", turn: "usage_limit", wantOut: `"out_of_usage"`},
		"daily cap":          {credits: "zero", turn: "pass", overCap: true, wantOut: "last 24 hours"},
	} {
		t.Run(name, func(t *testing.T) {
			h := newHarnessEnv(t, true)
			if tc.overCap {
				now := time.Now()
				s := providercheck.State{Checks: []time.Time{now, now, now, now}}
				if err := s.Save(filepath.Join(h.state, "provider-check.json")); err != nil {
					t.Fatal(err)
				}
			}
			cmd := exec.Command(testBin, "-changed", "go/internal/harnesses/agy_credits.go")
			cmd.Env = h.env("FAKE_CREDITS="+tc.credits, "FAKE_TURN="+tc.turn)
			out, err := cmd.CombinedOutput()
			if code := exitCode(t, err); code != 11 {
				t.Fatalf("exit code = %d, want 11\noutput:\n%s", code, out)
			}
			if !strings.Contains(string(out), tc.wantOut) {
				t.Fatalf("output missing %q:\n%s", tc.wantOut, out)
			}
		})
	}
}

// Point 2: a provider with no sign-in on this installation is left out quietly
// and does not hold the checked mark back (exit 0).
func TestUnsignedInProvidersLeftOutQuietly(t *testing.T) {
	t.Run("no broker and no agy leaves only local and exits 0", func(t *testing.T) {
		h := newHarnessEnv(t, false)
		cmd := exec.Command(testBin, "-changed", "go/internal/harnesses/routing.go")
		cmd.Env = h.env("FAKE_TURN=pass")
		out, err := cmd.CombinedOutput()
		if code := exitCode(t, err); code != 0 {
			t.Fatalf("exit code = %d, want 0\noutput:\n%s", code, out)
		}
		log, _ := os.ReadFile(h.log)
		for _, paid := range []string{"claude", "codex", "antigravity"} {
			if strings.Contains(string(log), paid) {
				t.Fatalf("unsigned-in %s should not have run:\n%s", paid, log)
			}
		}
		st, _ := providercheck.LoadState(filepath.Join(h.state, "provider-check.json"))
		if len(st.Checks) != 0 {
			t.Fatalf("local-only run should not consume daily cap: %v", st.Checks)
		}
	})

	t.Run("codex needs-login and agy signed out leave claude and local to pass with exit 0", func(t *testing.T) {
		h := newHarnessEnv(t, true)
		startFakeBroker(t, h.home, map[string]any{
			"claude": map[string]any{"state": "ok"},
			"codex":  map[string]any{"state": "needs-login"},
		})
		cmd := exec.Command(testBin, "-changed", "go/internal/harnesses/routing.go")
		cmd.Env = h.env("FAKE_CREDITS=signed_out", "FAKE_TURN=pass")
		out, err := cmd.CombinedOutput()
		if code := exitCode(t, err); code != 0 {
			t.Fatalf("exit code = %d, want 0\noutput:\n%s", code, out)
		}
		log, _ := os.ReadFile(h.log)
		if strings.Contains(string(log), "codex") {
			t.Fatalf("unsigned-in codex should not have run:\n%s", log)
		}
		if !strings.Contains(string(log), "vapula-worker-providercheck-claude-") {
			t.Fatalf("signed-in claude should have run:\n%s", log)
		}
	})
}

// Point 4: SIGTERM (from RuntimeMaxSec) removes the worker container and the
// copied Gemini sign-in directory instead of leaving both behind.
func TestSIGTERMRemovesContainerAndSignInCopy(t *testing.T) {
	h := newHarnessEnv(t, true)
	cmd := exec.Command(testBin, "-changed", "go/internal/harnesses/agy_credits.go")
	cmd.Env = h.env("FAKE_CREDITS=zero", "FAKE_TURN=hang")
	var out strings.Builder
	cmd.Stdout, cmd.Stderr = &out, &out
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}

	// Wait until the antigravity worker has started and copied the Gemini sign-in.
	var workerName string
	deadline := time.Now().Add(10 * time.Second)
	for time.Now().Before(deadline) {
		if raw, err := os.ReadFile(h.started); err == nil {
			for _, line := range strings.Split(strings.TrimSpace(string(raw)), "\n") {
				if strings.HasPrefix(line, "vapula-worker-providercheck-antigravity-") {
					workerName = line
					break
				}
			}
			if workerName != "" {
				break
			}
		}
		time.Sleep(25 * time.Millisecond)
	}
	if workerName == "" {
		_ = cmd.Process.Kill()
		log, _ := os.ReadFile(h.log)
		t.Fatalf("antigravity worker never started:\n%s\ndocker log:\n%s", out.String(), log)
	}
	workDir := filepath.Join(h.state, "provider-check", workerName)
	if _, err := os.Stat(filepath.Join(workDir, "gemini", "antigravity-cli", "antigravity-oauth-token")); err != nil {
		_ = cmd.Process.Kill()
		t.Fatalf("expected copied Gemini sign-in before SIGTERM: %v", err)
	}

	if err := cmd.Process.Signal(syscall.SIGTERM); err != nil {
		t.Fatal(err)
	}
	err := cmd.Wait()
	if code := exitCode(t, err); code != 11 {
		t.Fatalf("after SIGTERM: exit code = %d, want 11\noutput:\n%s", code, out.String())
	}
	if _, err := os.Stat(workDir); !os.IsNotExist(err) {
		t.Fatalf("SIGTERM left the work folder and Gemini sign-in copy behind: %s", workDir)
	}
	removed, _ := os.ReadFile(h.removed)
	if !strings.Contains(string(removed), workerName) {
		t.Fatalf("SIGTERM did not remove container %s; docker rm log:\n%s", workerName, removed)
	}
}
