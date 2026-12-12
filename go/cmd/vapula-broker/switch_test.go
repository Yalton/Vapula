package main

import (
	"bufio"
	"encoding/json"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"testing"
)

// The cutover from the Python fleet-broker.service to vapula-broker.service
// (controller/scripts/broker-switch.sh, vap-4tf6.4), run against stub
// systemctl, docker and curl and a fake broker admin socket.

const stubSystemctl = `#!/bin/sh
# systemctl --user VERB [--quiet] [UNIT]: units are files in $STUB_STATE.
echo "$*" >> "$STUB_STATE/calls"
shift
verb=$1; shift
[ "$1" = --quiet ] && shift
unit=$1
case $verb in
  is-active) [ -e "$STUB_STATE/active-$unit" ] ;;
  start|restart) [ -e "$STUB_STATE/fail-$unit" ] && exit 1; touch "$STUB_STATE/active-$unit" ;;
  stop) rm -f "$STUB_STATE/active-$unit" ;;
  *) exit 0 ;;
esac
`

const stubDocker = `#!/bin/sh
cat "$STUB_STATE/containers" 2>/dev/null
`

// stubCurl answers the health check when the Go broker runs, and the
// probe with probe-<unit>'s status (200 when there is none).
const stubCurl = `#!/bin/sh
echo "$*" >> "$STUB_STATE/curl"
unit=fleet-broker.service
[ -e "$STUB_STATE/active-vapula-broker.service" ] && unit=vapula-broker.service
case "$*" in
  *count_tokens*)
    code=200
    [ -e "$STUB_STATE/probe-$unit" ] && code=$(cat "$STUB_STATE/probe-$unit")
    printf %s "$code" ;;
  *) [ "$unit" = vapula-broker.service ] ;;
esac
`

type switchRig struct {
	// mu orders the test's setup before the fake socket's replies: the
	// script runs in another process, out of the race detector's sight.
	mu    sync.Mutex
	t     *testing.T
	home  string
	state string
	path  string
	// status is the status op's reply for each broker, by unit.
	status map[string]map[string]any
	grants map[string]any
	// revoked counts revoke ops: every probe grant is given back.
	revoked int
}

func newSwitchRig(t *testing.T) *switchRig {
	t.Helper()
	// A short path: a Unix socket path is limited to about 100 bytes.
	home, err := os.MkdirTemp("", "bsw")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(home) })
	r := &switchRig{t: t, home: home, state: filepath.Join(home, "state"), path: filepath.Join(home, "stubs"),
		grants: map[string]any{}}
	ok := map[string]any{"claude": map[string]any{"state": "ok"}, "codex": map[string]any{"state": "ok"}}
	r.status = map[string]map[string]any{"fleet-broker.service": ok, "vapula-broker.service": ok}
	for _, d := range []string{r.state, r.path, filepath.Join(home, "agent-fleet/broker"), filepath.Join(home, "agent-fleet/current/bin")} {
		if err := os.MkdirAll(d, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	for name, body := range map[string]string{"systemctl": stubSystemctl, "docker": stubDocker, "curl": stubCurl} {
		if err := os.WriteFile(filepath.Join(r.path, name), []byte(body), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(home, "agent-fleet/current/bin/vapula-broker"), []byte("#!/bin/sh\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	_ = os.WriteFile(filepath.Join(r.state, "containers"), nil, 0o600)
	if err := os.MkdirAll(filepath.Join(home, ".config/agent-fleet"), 0o700); err != nil {
		t.Fatal(err)
	}
	_ = os.WriteFile(filepath.Join(home, ".config/agent-fleet/install.env"), []byte("FLEET_BROKER_LISTEN=localhost:8790\n"), 0o600)
	r.serve()
	return r
}

// serve answers the admin socket as whichever broker is active.
func (r *switchRig) serve() {
	ln, err := net.Listen("unix", filepath.Join(r.home, "agent-fleet/broker/admin.sock"))
	if err != nil {
		r.t.Fatal(err)
	}
	r.t.Cleanup(func() { ln.Close() })
	go func() {
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			go func() {
				defer conn.Close()
				line, _ := bufio.NewReader(conn).ReadBytes('\n')
				var req map[string]any
				_ = json.Unmarshal(line, &req)
				reply := map[string]any{"ok": true}
				r.mu.Lock()
				defer r.mu.Unlock()
				switch req["op"] {
				case "usage":
					reply["grants"] = r.grants
				case "models":
					reply["models"] = []map[string]any{{"id": "claude-opus-x", "name": "Opus"}, {"id": "claude-haiku-x", "name": "Haiku"}}
				case "register":
					reply["token"] = "probe-token"
				case "revoke":
					r.revoked++
				case "status":
					unit := "fleet-broker.service"
					if r.active("vapula-broker.service") {
						unit = "vapula-broker.service"
					}
					reply["providers"] = r.status[unit]
				}
				raw, _ := json.Marshal(reply)
				_, _ = conn.Write(append(raw, '\n'))
			}()
		}
	}()
}

func (r *switchRig) set(name string, on bool) {
	p := filepath.Join(r.state, name)
	if on {
		_ = os.WriteFile(p, nil, 0o600)
	} else {
		_ = os.Remove(p)
	}
}

func (r *switchRig) active(unit string) bool {
	_, err := os.Stat(filepath.Join(r.state, "active-"+unit))
	return err == nil
}

func (r *switchRig) run() (int, string) {
	r.t.Helper()
	r.mu.Lock()
	r.mu.Unlock() //nolint:staticcheck // a barrier: setup happens before the script runs
	cmd := exec.Command("bash", "../../../controller/scripts/broker-switch.sh")
	cmd.Env = append(os.Environ(), "HOME="+r.home, "STUB_STATE="+r.state, "PATH="+r.path+":"+os.Getenv("PATH"))
	out, err := cmd.CombinedOutput()
	if ee, ok := err.(*exec.ExitError); ok {
		return ee.ExitCode(), string(out)
	} else if err != nil {
		r.t.Fatal(err)
	}
	return 0, string(out)
}

func TestSwitchHappensWhenNoRunningWorkerHoldsAnOldGrant(t *testing.T) {
	r := newSwitchRig(t)
	r.set("active-fleet-broker.service", true)
	r.set("active-vapula.service", true)
	r.grants["fleet-worker-00000000000000aa"] = map[string]any{} // leaked: no container
	_ = os.WriteFile(filepath.Join(r.state, "containers"), []byte("fleet-search-mcp-1\nfleet-worker-00000000000000bb\n"), 0o600)
	code, out := r.run()
	if code != 0 || !r.active("vapula-broker.service") || r.active("fleet-broker.service") || !r.active("vapula.service") {
		t.Fatalf("exit %d, units %v/%v/%v:\n%s", code, r.active("vapula-broker.service"), r.active("fleet-broker.service"), r.active("vapula.service"), out)
	}
	calls, _ := os.ReadFile(filepath.Join(r.state, "calls"))
	if probe, _ := os.ReadFile(filepath.Join(r.state, "curl")); !strings.Contains(string(probe), "http://localhost:8790/healthz") ||
		!strings.Contains(string(probe), `"model":"claude-haiku-x"`) {
		t.Fatalf("health probe %q", probe)
	}
	if !strings.Contains(string(calls), "disable --quiet fleet-broker.service") || !strings.Contains(string(calls), "stop vapula.service") {
		t.Fatalf("calls:\n%s", calls)
	}
}

func TestSwitchWaitsWhileARunningWorkerHoldsAnOldGrant(t *testing.T) {
	r := newSwitchRig(t)
	r.set("active-fleet-broker.service", true)
	r.set("active-vapula.service", true)
	r.grants["fleet-worker-00000000000000aa"] = map[string]any{}
	_ = os.WriteFile(filepath.Join(r.state, "containers"), []byte("fleet-worker-00000000000000aa\n"), 0o600)
	code, out := r.run()
	if code != 3 || r.active("vapula-broker.service") || !r.active("fleet-broker.service") || !r.active("vapula.service") {
		t.Fatalf("exit %d:\n%s", code, out)
	}
}

func TestSwitchHandsBackWhenTheGoBrokerCannotUseALogin(t *testing.T) {
	r := newSwitchRig(t)
	r.set("active-fleet-broker.service", true)
	r.set("active-vapula.service", true)
	r.status["vapula-broker.service"] = map[string]any{"claude": map[string]any{"state": "needs-login", "detail": "no login file"}, "codex": map[string]any{"state": "ok"}}
	code, out := r.run()
	if code != 1 || r.active("vapula-broker.service") || !r.active("fleet-broker.service") || !r.active("vapula.service") {
		t.Fatalf("exit %d:\n%s", code, out)
	}
	if !strings.Contains(out, "claude needs-login no login file") {
		t.Fatalf("output does not say why:\n%s", out)
	}
}

func TestSwitchIsNotHeldUpByALoginTheOldBrokerCouldNotUseEither(t *testing.T) {
	r := newSwitchRig(t)
	r.set("active-fleet-broker.service", true)
	bad := map[string]any{"claude": map[string]any{"state": "ok"}, "codex": map[string]any{"state": "needs-login"}}
	r.status["fleet-broker.service"], r.status["vapula-broker.service"] = bad, bad
	if code, out := r.run(); code != 0 || !r.active("vapula-broker.service") {
		t.Fatalf("exit %d:\n%s", code, out)
	}
}

func TestGoBrokerIsRestartedOnceItRuns(t *testing.T) {
	r := newSwitchRig(t)
	r.set("active-vapula-broker.service", true)
	r.set("active-vapula.service", true)
	r.grants["fleet-worker-00000000000000aa"] = map[string]any{}
	_ = os.WriteFile(filepath.Join(r.state, "containers"), []byte("fleet-worker-00000000000000aa\n"), 0o600)
	code, out := r.run()
	calls, _ := os.ReadFile(filepath.Join(r.state, "calls"))
	if code != 0 || !strings.Contains(string(calls), "restart vapula-broker.service") || strings.Contains(string(calls), "stop vapula.service") {
		t.Fatalf("exit %d:\n%s\n%s", code, out, calls)
	}
}

func TestSwitchRefusesWhenDockerCannotBeAsked(t *testing.T) {
	r := newSwitchRig(t)
	r.set("active-fleet-broker.service", true)
	_ = os.Remove(filepath.Join(r.state, "containers")) // the stub docker fails
	if code, out := r.run(); code != 3 || r.active("vapula-broker.service") || !r.active("fleet-broker.service") {
		t.Fatalf("exit %d:\n%s", code, out)
	}
}

func TestSwitchHandsBackWhenTheGoBrokerFailsTheProbe(t *testing.T) {
	r := newSwitchRig(t)
	r.set("active-fleet-broker.service", true)
	_ = os.WriteFile(filepath.Join(r.state, "probe-vapula-broker.service"), []byte("502"), 0o600)
	code, out := r.run()
	if code != 1 || r.active("vapula-broker.service") || !r.active("fleet-broker.service") || !strings.Contains(out, ": 502") {
		t.Fatalf("exit %d:\n%s", code, out)
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.revoked != 2 {
		t.Fatalf("%d probe grants revoked, want 2", r.revoked)
	}
}

func TestSwitchWaitsWhenTheProbeFailsOnTheOldBrokerToo(t *testing.T) {
	r := newSwitchRig(t)
	r.set("active-fleet-broker.service", true)
	r.set("active-vapula.service", true)
	_ = os.WriteFile(filepath.Join(r.state, "probe-fleet-broker.service"), []byte("503"), 0o600)
	code, out := r.run()
	if code != 3 || r.active("vapula-broker.service") || !r.active("fleet-broker.service") || !r.active("vapula.service") {
		t.Fatalf("exit %d:\n%s", code, out)
	}
}

// A vendor error on the usage endpoint says nothing about the broker.
func TestSwitchIsNotUndoneByAVendorError(t *testing.T) {
	r := newSwitchRig(t)
	r.set("active-fleet-broker.service", true)
	r.status["vapula-broker.service"] = map[string]any{"claude": map[string]any{"state": "error", "detail": "usage endpoint returned 529"}, "codex": map[string]any{"state": "ok"}}
	if code, out := r.run(); code != 0 || !r.active("vapula-broker.service") {
		t.Fatalf("exit %d:\n%s", code, out)
	}
}

func TestRestartedGoBrokerMustPassTheProbe(t *testing.T) {
	r := newSwitchRig(t)
	r.set("active-vapula-broker.service", true)
	_ = os.WriteFile(filepath.Join(r.state, "probe-vapula-broker.service"), []byte("403"), 0o600)
	if code, out := r.run(); code != 1 {
		t.Fatalf("exit %d:\n%s", code, out)
	}
}
