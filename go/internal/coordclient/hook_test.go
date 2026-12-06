package coordclient

import (
	"context"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func TestHandleHookFastExitWhenUnreachableAndSyncsWhenUp(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
	}))
	defer srv.Close()

	c := NewClient(srv.URL, "tok")
	res := HandleHook(context.Background(), c, HookInput{SessionID: "s1", Event: "SessionStart", Runtime: "claude"})
	if res["continue"] != true || res["synced"] != true {
		t.Fatalf("unexpected hook result when up: %+v", res)
	}

	// Unreachable port returns continue=true rapidly without blocking.
	start := time.Now()
	down := NewClient("http://127.0.0.1:1", "tok")
	res2 := HandleHook(context.Background(), down, HookInput{SessionID: "s1", Event: "PostToolUse", Runtime: "antigravity"})
	if res2["continue"] != true || res2["synced"] != false || time.Since(start) > 2*time.Second {
		t.Fatalf("unexpected unreachable hook result: %+v elapsed=%s", res2, time.Since(start))
	}
}
