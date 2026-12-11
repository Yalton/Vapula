package harnesses

import (
	"bufio"
	"context"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func readLines(t *testing.T, sc *bufio.Scanner, n int) []string {
	t.Helper()
	var got []string
	for len(got) < n && sc.Scan() {
		got = append(got, sc.Text())
	}
	if len(got) < n {
		t.Fatalf("read %q, want %d lines (err %v)", got, n, sc.Err())
	}
	return got
}

// An agent started detached keeps running when its reader goes away (as
// when vapulad restarts); a new reader sees everything from the start and
// the agent's exit code is recorded.
func TestDetachedAgentOutlivesItsReader(t *testing.T) {
	image := dockerTestImage(t)
	ctl := t.TempDir()
	name := fmt.Sprintf("fleet-worker-test-%d", time.Now().UnixNano())
	spec := RunSpec{WorkerName: name, Image: image, WorkspaceDir: t.TempDir(), ControlDir: ctl, Runtime: "cli"}
	if err := StartWorkerContainer(context.Background(), "docker", spec); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { RemoveWorkerContainer("docker", name) })

	run := agentRun{hostDir: ctl, name: "agent"}
	agent := []string{"sh", "-c", `while read l; do [ "$l" = quit ] && exit 3; echo "got $l"; done`}
	if err := startAgent(context.Background(), "docker", name, run, os.Environ(), nil, true, agent); err != nil {
		t.Fatal(err)
	}
	w := appendWriter{path: run.host("in")}
	_, _ = w.Write([]byte("a\n"))

	ctx1, stop1 := context.WithCancel(context.Background())
	r1, err := newOutFollower(ctx1, run, nil)
	if err != nil {
		t.Fatal(err)
	}
	if got := readLines(t, bufio.NewScanner(r1), 1); got[0] != "got a" {
		t.Fatalf("first reader got %q", got)
	}
	stop1()
	_ = r1.Close()

	_, _ = w.Write([]byte("b\n"))
	r2, err := newOutFollower(context.Background(), run, func() bool { return agentAlive("docker", name, run) })
	if err != nil {
		t.Fatal(err)
	}
	defer r2.Close()
	sc := bufio.NewScanner(r2)
	if got := readLines(t, sc, 2); got[0] != "got a" || got[1] != "got b" {
		t.Fatalf("second reader got %q", got)
	}
	_, _ = w.Write([]byte("quit\n"))
	for sc.Scan() {
	}
	if code, ok := run.exitCode(); !ok || code != 3 {
		t.Fatalf("exit = %d, %v; want 3", code, ok)
	}
	stopAgent("docker", name, run)
	out, _ := exec.Command("docker", "exec", name, "ps", "-o", "args").Output()
	if strings.Contains(string(out), "tail") || !strings.Contains(string(out), "sleep infinity") {
		t.Fatalf("processes after stop:\n%s", out)
	}
}

// A session attaching to an agent mid-turn sends nothing already in the
// request log, answers only the agent requests not yet answered, and waits
// for the answer to the prompt in flight.
func TestACPSessionResumesFromLogs(t *testing.T) {
	ctl := t.TempDir()
	run := agentRun{hostDir: ctl, name: "agent"}
	in := strings.Join([]string{
		`{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}`,
		`{"jsonrpc":"2.0","id":2,"method":"session/new","params":{}}`,
		`{"jsonrpc":"2.0","id":3,"method":"session/prompt","params":{}}`,
		`{"jsonrpc":"2.0","id":"p1","result":{"outcome":{"outcome":"selected","optionId":"allow_once"}}}`,
	}, "\n") + "\n"
	out := strings.Join([]string{
		`{"jsonrpc":"2.0","id":1,"result":{}}`,
		`{"jsonrpc":"2.0","id":2,"result":{"sessionId":"ses-1"}}`,
		`{"jsonrpc":"2.0","id":"p1","method":"session/request_permission","params":{}}`,
		`{"jsonrpc":"2.0","method":"session/update","params":{"update":{"sessionUpdate":"tool_call","toolCallId":"c1","kind":"bash","status":"in_progress"}}}`,
	}, "\n") + "\n"
	if err := os.WriteFile(run.host("in"), []byte(in), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(run.host("out"), []byte(out), 0o644); err != nil {
		t.Fatal(err)
	}
	f, err := newOutFollower(context.Background(), run, nil)
	if err != nil {
		t.Fatal(err)
	}
	f.poll = 10 * time.Millisecond
	defer f.Close()
	sess := NewACPSession(f, appendWriter{path: run.host("in")}, nil)
	sess.sent = readSentRequests(run.host("in"))

	go func() {
		time.Sleep(200 * time.Millisecond)
		more := `{"jsonrpc":"2.0","id":"p2","method":"session/request_permission","params":{}}` + "\n" +
			`{"jsonrpc":"2.0","method":"session/update","params":{"update":{"sessionUpdate":"agent_message_chunk","content":{"text":"done"}}}}` + "\n" +
			`{"jsonrpc":"2.0","id":3,"result":{"stopReason":"end_turn"}}` + "\n"
		f, _ := os.OpenFile(run.host("out"), os.O_WRONLY|os.O_APPEND, 0)
		_, _ = f.WriteString(more)
		_ = f.Close()
	}()

	var ids []string
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	last, err := sess.RunPromptLoop(ctx, "/workspace", "unused", func(ev Event) { ids = append(ids, ev.ID) })
	if err != nil || last != "done" {
		t.Fatalf("RunPromptLoop = %q, %v", last, err)
	}
	if sess.sessionID != "ses-1" {
		t.Fatalf("session id = %q", sess.sessionID)
	}
	raw, _ := os.ReadFile(run.host("in"))
	added := strings.TrimPrefix(string(raw), in)
	if strings.Count(added, "\n") != 1 || !strings.Contains(added, `"p2"`) {
		t.Fatalf("requests written on resume:\n%s", added)
	}
	if fmt.Sprint(ids) != "[tc-c1-in_progress msg-o"+fmt.Sprint(len(out)+len(`{"jsonrpc":"2.0","id":"p2","method":"session/request_permission","params":{}}`)+1+len(`{"jsonrpc":"2.0","method":"session/update","params":{"update":{"sessionUpdate":"agent_message_chunk","content":{"text":"done"}}}}`)+1)+"]" {
		t.Fatalf("event ids = %v", ids)
	}
}

// A control directory written by another layout is refused, not reused.
func TestControlDirLayoutMismatchIsRefused(t *testing.T) {
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, layoutFile), []byte("0\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := PrepareControlDir(dir); err == nil || !strings.Contains(err.Error(), "layout") {
		t.Fatalf("PrepareControlDir = %v", err)
	}
}
