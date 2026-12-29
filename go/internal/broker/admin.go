package broker

import (
	"bufio"
	"context"
	"encoding/json"
	"net"
	"os"
	"strings"
)

// AdminRequest is one line-delimited JSON control command over admin.sock.
type AdminRequest struct {
	Op              string `json:"op"`
	Worker          string `json:"worker"`
	Provider        string `json:"provider"`
	TokenBudget     *int64 `json:"token_budget"`
	DeadlineSeconds int64  `json:"deadline_seconds"`
	// ID and Code are a page sign-in's attempt and the code the owner
	// pasted (the signin-* ops).
	ID   string `json:"id,omitempty"`
	Code string `json:"code,omitempty"`
}

// Admin is what the admin socket serves.
type Admin struct {
	Grants   *GrantTable
	Creds    *CredentialStore
	SignIns  *SignIns
	Upstream string
}

// HandleAdmin executes one control operation and returns the JSON reply map.
// Upstream is the proxy's upstream, which claude's model list comes through.
func (ad Admin) HandleAdmin(ctx context.Context, req AdminRequest) map[string]any {
	grants, creds, upstream := ad.Grants, ad.Creds, ad.Upstream
	if strings.HasPrefix(req.Op, "signin-") {
		return ad.handleSignIn(req)
	}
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

// handleSignIn runs the page sign-in ops. A reply carries the attempt's
// view only: never CLI output or a credential.
func (ad Admin) handleSignIn(req AdminRequest) map[string]any {
	if ad.SignIns == nil {
		return map[string]any{"ok": false, "error": "sign-in from the page is not set up"}
	}
	var view SignInView
	var err error
	switch req.Op {
	case "signin-providers":
		return map[string]any{"ok": true, "providers": ad.SignIns.Providers()}
	case "signin-start":
		view, err = ad.SignIns.Start(req.Provider)
	case "signin-code":
		view, err = ad.SignIns.Code(req.ID, req.Code)
	case "signin-status":
		view, err = ad.SignIns.Status(req.ID)
	case "signin-cancel":
		view, err = ad.SignIns.Cancel(req.ID)
	default:
		return map[string]any{"ok": false, "error": "unknown op"}
	}
	if err != nil {
		return map[string]any{"ok": false, "error": err.Error()}
	}
	return map[string]any{"ok": true, "signin": view}
}

// ServeAdmin listens on a mode-0600 Unix stream socket until ctx is cancelled.
func (ad Admin) ServeAdmin(ctx context.Context, sockPath string) (net.Listener, error) {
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
			go ad.serveAdminConn(ctx, conn)
		}
	}()
	return ln, nil
}

func (ad Admin) serveAdminConn(ctx context.Context, conn net.Conn) {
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
		_ = enc.Encode(ad.HandleAdmin(ctx, req))
	}
}
