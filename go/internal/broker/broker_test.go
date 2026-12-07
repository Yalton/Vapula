package broker

import (
	"bufio"
	"context"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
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

func TestProxyInjectsAuthMetersJSONAndSSEAndEnforcesBudget(t *testing.T) {
	tmp := t.TempDir()
	credDir := filepath.Join(tmp, "credentials")
	usageDir := filepath.Join(tmp, "usage")
	seedCred(t, credDir, "claude", "real-upstream-secret")

	var seenAPIKey, seenAuth string
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seenAPIKey = r.Header.Get("x-api-key")
		seenAuth = r.Header.Get("Authorization")
		if r.URL.Path == "/sse" {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = w.Write([]byte("data: {\"type\":\"message_start\",\"message\":{\"usage\":{\"input_tokens\":30}}}\n\n"))
			_, _ = w.Write([]byte("data: {\"type\":\"message_delta\",\"usage\":{\"output_tokens\":25}}\n\n"))
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"msg_1","usage":{"input_tokens":40,"output_tokens":15}}`))
	}))
	defer upstream.Close()

	now := time.Unix(1700000000, 0)
	grants := NewGrantTable(usageDir, func() time.Time { return now })
	creds := NewCredentialStore(credDir, nil, time.Minute)
	handler, err := NewProxyHandler(grants, creds, upstream.URL)
	if err != nil {
		t.Fatalf("NewProxyHandler: %v", err)
	}
	proxySrv := httptest.NewServer(handler)
	defer proxySrv.Close()

	budget := int64(100)
	worker := "fleet-worker-0123456789abcdef"
	token, err := grants.Register(worker, "claude", &budget, 300)
	if err != nil {
		t.Fatalf("Register: %v", err)
	}

	// 1. JSON response charges 40 + 15 = 55 tokens and strips worker token.
	req, _ := http.NewRequest(http.MethodPost, proxySrv.URL+"/v1/messages", strings.NewReader(`{}`))
	req.Header.Set("Authorization", "Bearer "+token)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("proxy json call: %v", err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("json status = %d, want 200", resp.StatusCode)
	}
	if seenAPIKey != "real-upstream-secret" || seenAuth != "" {
		t.Fatalf("upstream saw x-api-key=%q Authorization=%q", seenAPIKey, seenAuth)
	}

	// 2. SSE response charges 30 + 25 = 55 tokens (total 110 > budget 100).
	req2, _ := http.NewRequest(http.MethodPost, proxySrv.URL+"/sse", strings.NewReader(`{}`))
	req2.Header.Set("x-api-key", token)
	resp2, err := http.DefaultClient.Do(req2)
	if err != nil {
		t.Fatalf("proxy sse call: %v", err)
	}
	_, _ = io.ReadAll(resp2.Body)
	resp2.Body.Close()
	if resp2.StatusCode != http.StatusOK {
		t.Fatalf("sse status = %d, want 200", resp2.StatusCode)
	}

	// 3. Third request refused 429 budget exhausted.
	req3, _ := http.NewRequest(http.MethodPost, proxySrv.URL+"/v1/messages", strings.NewReader(`{}`))
	req3.Header.Set("Authorization", "Bearer "+token)
	resp3, err := http.DefaultClient.Do(req3)
	if err != nil {
		t.Fatalf("proxy over-budget call: %v", err)
	}
	resp3.Body.Close()
	if resp3.StatusCode != http.StatusTooManyRequests {
		t.Fatalf("over-budget status = %d, want 429", resp3.StatusCode)
	}

	// 4. Usage persisted on disk.
	rawUsage, err := os.ReadFile(filepath.Join(usageDir, worker+".json"))
	if err != nil {
		t.Fatalf("read persisted usage: %v", err)
	}
	var rec UsageRecord
	if err := json.Unmarshal(rawUsage, &rec); err != nil {
		t.Fatalf("unmarshal usage: %v", err)
	}
	if rec.InputTokens != 70 || rec.OutputTokens != 40 || rec.Requests != 2 {
		t.Fatalf("unexpected persisted usage: %+v", rec)
	}
}

func TestAdminUnixSocketRegisterUsageRevoke(t *testing.T) {
	tmp := t.TempDir()
	credDir := filepath.Join(tmp, "credentials")
	seedCred(t, credDir, "codex", "codex-secret")

	grants := NewGrantTable(filepath.Join(tmp, "usage"), time.Now)
	creds := NewCredentialStore(credDir, nil, time.Minute)
	sockPath := filepath.Join(tmp, "admin.sock")

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	if _, err := ServeAdmin(ctx, sockPath, grants, creds); err != nil {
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
