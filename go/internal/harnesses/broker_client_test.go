package harnesses

import (
	"bufio"
	"encoding/json"
	"net"
	"path/filepath"
	"testing"
)

// A worker's grant carries no token budget, so a job is never cut off for
// the tokens it uses (job d-faf5a45f465d was, at a fixed 500k, after 14
// turns of Claude Code).
func TestBrokerGrantHasNoTokenBudget(t *testing.T) {
	sock := filepath.Join(t.TempDir(), "admin.sock")
	ln, err := net.Listen("unix", sock)
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	got := make(chan map[string]any, 1)
	go func() {
		conn, err := ln.Accept()
		if err != nil {
			return
		}
		defer conn.Close()
		line, _ := bufio.NewReader(conn).ReadBytes('\n')
		var req map[string]any
		_ = json.Unmarshal(line, &req)
		got <- req
		_, _ = conn.Write([]byte(`{"ok":true,"token":"grant-tok"}` + "\n"))
	}()
	tok, err := BrokerAdminClient{SocketPath: sock}.Register("fleet-worker-1", "claude", 3600)
	if err != nil || tok != "grant-tok" {
		t.Fatalf("register = %q, %v", tok, err)
	}
	req := <-got
	if v, present := req["token_budget"]; !present || v != nil {
		t.Fatalf("token_budget = %v (present %v); want null", v, present)
	}
}
