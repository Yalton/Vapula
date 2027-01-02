package main

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/intake"
	"vapula.dev/vapula/internal/scheduler"
	"vapula.dev/vapula/internal/store"
)

// A background watch that panics is filed as an agent fault and leaves
// vapulad and its other watches running, with the server built as main builds
// it and the fault filed through bd (vap-p7g43).
func TestAPanickingWatchLeavesVapuladRunning(t *testing.T) {
	home, state, faults, bin := t.TempDir(), t.TempDir(), t.TempDir(), t.TempDir()
	calls := filepath.Join(home, "bd.log")
	write := func(path, body string, mode os.FileMode) {
		t.Helper()
		if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte(body), mode); err != nil {
			t.Fatal(err)
		}
	}
	write(filepath.Join(home, ".config", "vapula", "config.json"), `{"canary": {"fault_database": "`+faults+`"}}`, 0o600)
	// A bd with no open beads that records what it is asked to create.
	write(filepath.Join(bin, "bd"), "#!/bin/sh\ncase \" $* \" in\n*' create '*) printf '%s\\n' \"$@\" >>'"+calls+"'; echo x-1 ;;\n*) echo '[]' ;;\nesac\n", 0o755)
	t.Setenv("HOME", home)
	t.Setenv("PATH", bin+string(os.PathListSeparator)+os.Getenv("PATH"))

	env := map[string]string{"VAPULA_STATE_DIR": state}
	cfg, err := config.Load(func(k string) (string, bool) { v, ok := env[k]; return v, ok })
	if err != nil {
		t.Fatal(err)
	}
	st, err := store.Open(cfg.DBPath)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { st.Close() })
	client, token, ghToken := buildForges(cfg)
	srv := newServer(cfg, st, config.LoadedLimits{Limits: config.DefaultLimits()}, harnesses.NewSessionRegistry(),
		scheduler.NewJobStops(), client, token, ghToken)
	api := httptest.NewServer(srv.Handler())
	t.Cleanup(api.Close)
	health := func() (int, string) {
		res, err := http.Get(api.URL + "/healthz")
		if err != nil {
			t.Fatal(err)
		}
		defer res.Body.Close()
		body, _ := io.ReadAll(res.Body)
		return res.StatusCode, string(body)
	}

	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	startMaintenance(ctx, cfg, st, srv, token, nil)
	beats := make(chan struct{})
	srv.Watch(ctx, "other", func(ctx context.Context) {
		for {
			select {
			case <-ctx.Done():
				return
			case beats <- struct{}{}:
				time.Sleep(time.Millisecond)
			}
		}
	})
	if code, body := health(); code != http.StatusOK {
		t.Fatalf("healthz before any panic = %d %s", code, body)
	}
	// The intake loop itself panics: it is given no server to read from.
	srv.Watch(ctx, "intake", func(ctx context.Context) { runIntakeLoop(ctx, nil, intake.Watcher{}) })

	deadline := time.Now().Add(10 * time.Second)
	var filed string
	for {
		raw, _ := os.ReadFile(calls)
		filed = string(raw)
		if code, _ := health(); code == http.StatusServiceUnavailable && strings.Contains(filed, "agent-fault") {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("no fault filed and healthz 503; bd was asked: %s", filed)
		}
		time.Sleep(20 * time.Millisecond)
	}
	for _, want := range []string{"--title=Vapula's intake watch crashed", "agent-fault:watch_panicked", "EnrolledProjectRepos"} {
		if !strings.Contains(filed, want) {
			t.Errorf("filed fault lacks %q:\n%s", want, filed)
		}
	}
	if n := strings.Count(filed, "watch crashed"); n != 1 {
		t.Errorf("faults filed = %d, want 1:\n%s", n, filed)
	}
	if code, body := health(); code != http.StatusServiceUnavailable || !strings.Contains(body, "background watch stopped: intake") {
		t.Errorf("healthz = %d %s; want 503 naming intake only", code, body)
	}
	select {
	case <-beats:
	case <-time.After(5 * time.Second):
		t.Fatal("the other watch stopped")
	}
}
