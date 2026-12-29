package broker

import (
	"bufio"
	"context"
	"encoding/json"
	"net"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func seedCred(t *testing.T, dir, provider, apiKey string) {
	t.Helper()
	pdir := filepath.Join(dir, provider)
	if err := os.MkdirAll(pdir, 0o700); err != nil {
		t.Fatalf("mkdir %s: %v", pdir, err)
	}
	raw, _ := json.Marshal(map[string]string{"api_key": apiKey})
	if err := os.WriteFile(filepath.Join(pdir, "token.json"), raw, 0o600); err != nil {
		t.Fatalf("write token.json: %v", err)
	}
}

func TestAdminUnixSocketRegisterUsageRevoke(t *testing.T) {
	tmp := t.TempDir()
	credDir := filepath.Join(tmp, "credentials")
	seedCred(t, credDir, "codex", "codex-secret")

	grants := NewGrantTable(filepath.Join(tmp, "usage"), time.Now)
	creds := NewCredentialStore(credDir, time.Minute)
	sockPath := filepath.Join(tmp, "admin.sock")

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	if _, err := (Admin{Grants: grants, Creds: creds}).ServeAdmin(ctx, sockPath); err != nil {
		t.Fatalf("ServeAdmin: %v", err)
	}

	conn, err := net.Dial("unix", sockPath)
	if err != nil {
		t.Fatalf("dial unix: %v", err)
	}
	defer conn.Close()

	send := func(payload string) map[string]any {
		t.Helper()
		if _, err := conn.Write([]byte(payload + "\n")); err != nil {
			t.Fatalf("write: %v", err)
		}
		line, err := bufio.NewReader(conn).ReadBytes('\n')
		if err != nil {
			t.Fatalf("read: %v", err)
		}
		var out map[string]any
		if err := json.Unmarshal(line, &out); err != nil {
			t.Fatalf("unmarshal reply: %v", err)
		}
		return out
	}

	reg := send(`{"op":"register","worker":"vapula-worker-abc123","provider":"codex","deadline_seconds":600}`)
	if reg["ok"] != true || reg["token"] == "" {
		t.Fatalf("register reply = %+v", reg)
	}

	usage := send(`{"op":"usage"}`)
	if usage["ok"] != true {
		t.Fatalf("usage reply = %+v", usage)
	}

	rev := send(`{"op":"revoke","worker":"vapula-worker-abc123"}`)
	if rev["ok"] != true {
		t.Fatalf("revoke reply = %+v", rev)
	}
}
