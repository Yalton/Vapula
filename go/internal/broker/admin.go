package broker

import (
	"bufio"
	"context"
	"encoding/json"
	"net"
	"os"
)

// AdminRequest is one line-delimited JSON control command over admin.sock.
type AdminRequest struct {
	Op              string `json:"op"`
	Worker          string `json:"worker"`
	Provider        string `json:"provider"`
	TokenBudget     *int64 `json:"token_budget"`
	DeadlineSeconds int64  `json:"deadline_seconds"`
}

// HandleAdmin executes one control operation and returns the JSON reply map.
// upstream is the proxy's upstream, which claude's model list comes through.
func HandleAdmin(ctx context.Context, req AdminRequest, grants *GrantTable, creds *CredentialStore, upstream string) map[string]any {
	switch req.Op {
	case "register":
		if creds.State(req.Provider) == "needs-login" {
			return map[string]any{"ok": false, "error": req.Provider + " needs login"}
		}
		tok, err := grants.Register(req.Worker, req.Provider, req.TokenBudget, req.DeadlineSeconds)
		if err != nil {
			return map[string]any{"ok": false, "error": err.Error()}
		}
		return map[string]any{"ok": true, "token": tok}
	case "revoke":
		return map[string]any{"ok": true, "usage": grants.Revoke(req.Worker)}
	case "usage":
		return map[string]any{"ok": true, "grants": grants.Live()}
	case "status":
		return map[string]any{"ok": true, "providers": creds.Status()}
	case "models":
		models, err := ListModels(creds, req.Provider, upstream)
		if err != nil {
			return map[string]any{"ok": false, "error": err.Error()}
		}
		return map[string]any{"ok": true, "models": models}
	case "forget-usage":
		creds.ForgetUsage(req.Provider)
		return map[string]any{"ok": true}
	default:
		return map[string]any{"ok": false, "error": "unknown op"}
	}
}

// ServeAdmin listens on a mode-0600 Unix stream socket until ctx is cancelled.
func ServeAdmin(ctx context.Context, sockPath string, grants *GrantTable, creds *CredentialStore, upstream string) (net.Listener, error) {
	_ = os.Remove(sockPath)
	ln, err := net.Listen("unix", sockPath)
	if err != nil {
		return nil, err
	}
	if err := os.Chmod(sockPath, 0o600); err != nil {
		_ = ln.Close()
		return nil, err
	}
	go func() {
		<-ctx.Done()
		_ = ln.Close()
	}()
	go func() {
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			go serveAdminConn(ctx, conn, grants, creds, upstream)
		}
	}()
	return ln, nil
}

func serveAdminConn(ctx context.Context, conn net.Conn, grants *GrantTable, creds *CredentialStore, upstream string) {
	defer conn.Close()
	sc := bufio.NewScanner(conn)
	sc.Buffer(make([]byte, 0, 8192), 256*1024)
	enc := json.NewEncoder(conn)
	for sc.Scan() {
		var req AdminRequest
		if err := json.Unmarshal(sc.Bytes(), &req); err != nil {
			_ = enc.Encode(map[string]any{"ok": false, "error": "invalid JSON"})
			continue
		}
		_ = enc.Encode(HandleAdmin(ctx, req, grants, creds, upstream))
	}
}
