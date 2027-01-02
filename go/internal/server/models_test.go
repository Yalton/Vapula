package server

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

func getModels(t *testing.T, url, provider string) map[string]any {
	t.Helper()
	resp, err := http.Get(url + "/api/models?provider=" + provider)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var reply map[string]any
	if resp.StatusCode != http.StatusOK || json.NewDecoder(resp.Body).Decode(&reply) != nil {
		t.Fatalf("GET models %s = %d", provider, resp.StatusCode)
	}
	return reply
}

func ids(reply map[string]any) string {
	var out []string
	list, _ := reply["models"].([]any)
	for _, m := range list {
		mm, _ := m.(map[string]any)
		out = append(out, mm["id"].(string)+"="+mm["name"].(string))
	}
	return strings.Join(out, ",")
}

// Settings offers the local model server's models (vap-ygek.22).
func TestModelsListsTheLocalModelServer(t *testing.T) {
	model := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/models" || r.Header.Get("Authorization") != "Bearer k" {
			http.Error(w, "no", http.StatusUnauthorized)
			return
		}
		_, _ = w.Write([]byte(`{"data":[{"id":"deep"},{"id":"fast","name":"Fast one"}]}`))
	}))
	defer model.Close()
	srv, ts, _ := newTestServer(t)
	srv.cfg.ModelBaseURL, srv.cfg.ModelAPIKey = model.URL+"/v1", "k"
	if got := ids(getModels(t, ts.URL, "local")); got != "deep=deep,fast=Fast one" {
		t.Fatalf("local models = %q", got)
	}
	model.Close()
	if reply := getModels(t, ts.URL, "local"); ids(reply) != "" || reply["error"] == "" {
		t.Fatalf("model server down: %+v; want an empty list and the reason", reply)
	}
}

// Claude's and Codex's models come from the credential broker's models op.
func TestModelsAsksTheBrokerForTheVendorsModels(t *testing.T) {
	sock := fakeBroker(t, func(req map[string]any) map[string]any {
		if req["op"] == "models" && req["provider"] == "codex" {
			return map[string]any{"ok": true, "models": []map[string]string{{"id": "gpt-x", "name": "GPT X"}}}
		}
		return map[string]any{"ok": false, "error": "claude needs login"}
	})
	srv, ts, _ := newTestServer(t)
	srv.broker = harnesses.BrokerAdminClient{SocketPath: sock}
	if got := ids(getModels(t, ts.URL, "codex")); got != "gpt-x=GPT X" {
		t.Fatalf("codex models = %q", got)
	}
	if reply := getModels(t, ts.URL, "claude"); ids(reply) != "" || reply["error"] != "claude needs login" {
		t.Fatalf("claude = %+v; want the broker's reason", reply)
	}
	if reply := getModels(t, ts.URL, "someother"); ids(reply) != "" || reply["error"] != "Vapula has no model list for someother, so type the model name." {
		t.Fatalf("someother = %+v; want an empty list and why it cannot be listed", reply)
	}
}

// vap-xkla, vap-n4x3d: Antigravity's models are agy's Gemini models, cached,
// and nothing else, since agy refuses a model its list lacks. When agy cannot
// be read no model is offered, and the reason says a name can be typed.
func TestModelsListsOnlyAgysGeminiModels(t *testing.T) {
	srv, ts, _ := newTestServer(t)
	reads := 0
	var readErr error
	now := time.Date(2026, 12, 29, 12, 0, 0, 0, time.UTC)
	srv.agyModels = &agyModels{now: func() time.Time { return now }, read: func(context.Context) ([]harnesses.ModelInfo, error) {
		reads++
		if readErr != nil {
			return nil, readErr
		}
		return []harnesses.ModelInfo{{ID: "gemini-4-neon-medium", Name: "Gemini Neon (Medium)"}}, nil
	}}
	want := "gemini-4-neon-medium=Gemini Neon (Medium)"
	for range 2 {
		if reply := getModels(t, ts.URL, "antigravity"); ids(reply) != want || reply["error"] != "" {
			t.Fatalf("antigravity = %+v; want %s", reply, want)
		}
	}
	if reads != 1 {
		t.Fatalf("agy was read %d times for two page loads; want once", reads)
	}

	// Once the list is old it is read again; a failed read offers no model.
	now = now.Add(agyModelsFresh)
	readErr = harnesses.ErrAgyNotSignedIn
	reply := getModels(t, ts.URL, "antigravity")
	if ids(reply) != "" {
		t.Fatalf("agy unreadable: models = %q; want none", ids(reply))
	}
	if msg, _ := reply["error"].(string); !strings.Contains(msg, "is not signed in on the computer that runs the fleet.") || !strings.Contains(msg, "choose Other… to type a model name") || reply["signed_out"] != true {
		t.Fatalf("agy unreadable: error = %q; want the reason and that a name can be typed", msg)
	}
	readErr = errors.New("agy models failed: exit status 1")
	now = now.Add(agyModelsRetry)
	if reply := getModels(t, ts.URL, "antigravity"); !strings.Contains(reply["error"].(string), "list: agy models failed: exit status 1. Choose Other…") || reply["signed_out"] != false {
		t.Fatalf("agy failed: %+v; want agy's reason, not a sign-in", reply)
	}
	// A failure is retried sooner, and a new sign-in reads at once.
	readErr = nil
	now = now.Add(agyModelsRetry)
	if reply := getModels(t, ts.URL, "antigravity"); ids(reply) != want {
		t.Fatalf("after the retry: %q; want %s", ids(reply), want)
	}
	srv.signedIn("antigravity")
	_ = getModels(t, ts.URL, "antigravity")
	if reads != 5 {
		t.Fatalf("agy reads = %d; want 5 (first, stale, two retries, after a sign-in)", reads)
	}
}

// fakeBroker answers the broker admin socket protocol with reply.
func fakeBroker(t *testing.T, reply func(map[string]any) map[string]any) string {
	t.Helper()
	dir, err := os.MkdirTemp("", "vm")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	sock := filepath.Join(dir, "admin.sock")
	ln, err := net.Listen("unix", sock)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { ln.Close() })
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			var req map[string]any
			line, _ := bufio.NewReader(c).ReadString('\n')
			_ = json.Unmarshal([]byte(line), &req)
			_ = json.NewEncoder(c).Encode(reply(req))
			c.Close()
		}
	}()
	return sock
}

// A running frontier job's thread shows its grant's live usage; a job with
// no grant (local model) shows none.
func TestRunningThreadShowsItsWorkersLiveUsage(t *testing.T) {
	ctx := context.Background()
	srv, ts, st := newTestServer(t)
	worker := harnesses.WorkerName("d-run")
	srv.broker = harnesses.BrokerAdminClient{SocketPath: fakeBroker(t, func(req map[string]any) map[string]any {
		return map[string]any{"ok": true, "grants": map[string]any{worker: map[string]any{
			"worker": worker, "provider": "claude", "input_tokens": 1200, "output_tokens": 80, "requests": 3, "denied": 0, "budget": nil, "active": 1}}}
	})}
	for _, id := range []string{"d-run", "d-local"} {
		if err := st.CreateThread(ctx, store.Thread{ID: id, Kind: "direct", Contact: "claude", Repo: "org/r", State: "running"}); err != nil {
			t.Fatal(err)
		}
		if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "w-" + id, SourceKind: "direct", ExternalID: id, Repo: "org/r",
			AgentID: "claude", PayloadJSON: `{"thread_id":"` + id + `"}`}, time.Now()); err != nil {
			t.Fatal(err)
		}
		if _, err := st.TransitionWorkItem(ctx, "w-"+id, store.WorkStateRunning, "agent", "", "", time.Now()); err != nil {
			t.Fatal(err)
		}
	}
	get := func(id string) map[string]any {
		resp, err := http.Get(ts.URL + "/api/threads/" + id)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		var out map[string]any
		_ = json.NewDecoder(resp.Body).Decode(&out)
		return out
	}
	u, _ := get("d-run")["live_usage"].(map[string]any)
	if u == nil || u["provider"] != "claude" || u["input_tokens"] != 1200.0 || u["requests"] != 3.0 || u["active"] != 1.0 {
		t.Fatalf("live_usage = %+v", u)
	}
	if lu, ok := get("d-local")["live_usage"]; ok {
		t.Fatalf("local job live_usage = %+v; want none", lu)
	}
}

// vap-trzoj: the periodic check of named models asks Antigravity's list too,
// and only about Gemini ids, the only names that list holds.
func TestThePeriodicModelCheckCoversAntigravity(t *testing.T) {
	srv, ts, _ := newTestServer(t)
	srv.agyModels = &agyModels{read: func(context.Context) ([]harnesses.ModelInfo, error) {
		return []harnesses.ModelInfo{{ID: "gemini-4-neon-medium"}}, nil
	}}
	cfg, _ := getSettingsReply(t, ts.URL)
	for _, review := range []string{"gemini-withdrawn", "claude-via-agy"} {
		code, out := putFleet(t, ts.URL, cfg.Version, `{"usage_threshold":70,"local_endpoint":"","review_models":{"antigravity":"`+review+`"}}`)
		if code != http.StatusOK {
			t.Fatalf("save %s = %d %v", review, code, out)
		}
		cfg, _ = getSettingsReply(t, ts.URL)
		done, cancel := context.WithCancel(context.Background())
		cancel() // one check, then it returns
		srv.CheckModels(done)
	}
	var missing []string
	for _, e := range srv.Models().Entries() {
		if e.Provider == "antigravity" {
			missing = append(missing, e.Named)
		}
	}
	if !slices.Equal(missing, []string{"gemini-withdrawn"}) {
		t.Fatalf("antigravity models found missing = %v, want only gemini-withdrawn", missing)
	}
}
