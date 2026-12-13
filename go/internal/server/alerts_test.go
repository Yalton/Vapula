package server

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/store"
)

// The Settings page lists what the controller recorded, a repeat counts on the first entry,
// and the owner can dismiss one alert or all of them (vap-gu45).
func TestTheOwnerSeesAndDismissesControllerAlerts(t *testing.T) {
	st, err := store.Open(t.TempDir() + "/vapula.db")
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	srv := New(config.Config{StateDir: t.TempDir()}, st)
	call := func(method, path, body string) (int, []byte) {
		req := httptest.NewRequest(method, path, bytes.NewBufferString(body))
		w := httptest.NewRecorder()
		srv.Handler().ServeHTTP(w, req)
		return w.Code, w.Body.Bytes()
	}
	type alert struct {
		Text   string  `json:"text"`
		Time   string  `json:"time"`
		First  string  `json:"first"`
		Count  int     `json:"count"`
		Thread *string `json:"thread"`
	}
	list := func() []alert {
		code, body := call("GET", "/api/alerts", "")
		var out []alert
		if code != http.StatusOK || json.Unmarshal(body, &out) != nil {
			t.Fatalf("alerts: %d %s", code, body)
		}
		return out
	}
	ctx := t.Context()
	t0 := time.Date(2026, 12, 12, 9, 0, 0, 0, time.UTC)
	must := func(err error) {
		if err != nil {
			t.Fatal(err)
		}
	}
	must(st.RecordAlert(ctx, "Disk usage at /state is 81% (29 GiB free, alert threshold 80%)", t0))
	must(st.RecordAlert(ctx, "callback to https://example.invalid/hook failed: token=abc123", t0.Add(time.Minute)))
	must(st.RecordAlert(ctx, "Disk usage at /state is 81%   (29 GiB free, alert threshold 80%)", t0.Add(2*time.Minute)))

	got := list()
	if len(got) != 2 {
		t.Fatalf("alerts = %+v, want 2", got)
	}
	disk := got[0]
	if !strings.HasPrefix(disk.Text, "Disk usage") || disk.Count != 2 || disk.First != "2026-12-12T09:00:00Z" ||
		disk.Time != "2026-12-12T09:02:00Z" || disk.Thread != nil {
		t.Fatalf("newest alert = %+v, want the disk alert seen twice", disk)
	}
	if text := got[1].Text; strings.Contains(text, "example.invalid") || strings.Contains(text, "abc123") {
		t.Fatalf("alert text keeps an endpoint or a credential: %q", text)
	}

	if code, body := call("POST", "/api/alerts/dismiss", `{"text":"nothing like it","time":"2026-12-12T09:00:00Z"}`); code != http.StatusNotFound {
		t.Fatalf("dismissing an unknown alert: %d %s, want 404", code, body)
	}
	if code, _ := call("POST", "/api/alerts/dismiss", `{"text":"x"}`); code != http.StatusBadRequest {
		t.Fatalf("dismiss without a time: %d, want 400", code)
	}
	// The page names an alert by its first-seen time, which a repeat does not move.
	body, _ := json.Marshal(map[string]string{"text": disk.Text, "time": disk.First})
	if code, out := call("POST", "/api/alerts/dismiss", string(body)); code != http.StatusOK {
		t.Fatalf("dismiss: %d %s", code, out)
	}
	if got := list(); len(got) != 1 || strings.HasPrefix(got[0].Text, "Disk usage") {
		t.Fatalf("after dismissing the disk alert: %+v", got)
	}
	if code, _ := call("POST", "/api/alerts/dismiss", `{"all":true}`); code != http.StatusOK {
		t.Fatalf("dismiss all: %d", code)
	}
	if got := list(); len(got) != 0 {
		t.Fatalf("after dismissing all: %+v", got)
	}

	for i := 0; i < 25; i++ {
		must(st.RecordAlert(ctx, "alert "+string(rune('a'+i)), t0.Add(time.Duration(i)*time.Second)))
	}
	if got := list(); len(got) != 20 || got[0].Text != "alert y" {
		t.Fatalf("after 25 alerts: %d kept, newest %q; want the newest 20", len(got), got[0].Text)
	}
}

// An alert about a job opens it: GET /api/alerts gives the job's thread,
// the contact it sits under and its title (vap-wmv6). An alert whose
// thread is gone, or that is about no job, has no link.
func TestAnAlertAboutAJobLinksToTheJob(t *testing.T) {
	st, err := store.Open(t.TempDir() + "/vapula.db")
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	ctx := t.Context()
	if err := st.CreateThread(ctx, store.Thread{ID: "bead-r-1", Kind: "ticket", Contact: "local", Repo: "org/r", Title: "r-1: Add work"}); err != nil {
		t.Fatal(err)
	}
	t0 := time.Date(2026, 12, 12, 9, 0, 0, 0, time.UTC)
	for _, a := range []struct{ msg, repo, thread string }{
		{"org/r r-1: launch failed after 3 attempts", "org/r", "bead-r-1"},
		{"org/r r-2: forge kept failing", "org/r", "bead-gone"},
		{"Disk usage at /state is 91%", "", ""},
	} {
		if err := st.RecordJobAlert(ctx, a.msg, a.repo, a.thread, t0); err != nil {
			t.Fatal(err)
		}
		t0 = t0.Add(time.Minute)
	}
	srv := New(config.Config{StateDir: t.TempDir()}, st)
	w := httptest.NewRecorder()
	srv.Handler().ServeHTTP(w, httptest.NewRequest("GET", "/api/alerts", nil))
	var got []map[string]any
	if w.Code != http.StatusOK || json.Unmarshal(w.Body.Bytes(), &got) != nil || len(got) != 3 {
		t.Fatalf("alerts: %d %s", w.Code, w.Body.String())
	}
	by := map[string]map[string]any{}
	for _, a := range got {
		by[strings.SplitN(a["text"].(string), ":", 2)[0]] = a
	}
	if a := by["org/r r-1"]; a["thread"] != "bead-r-1" || a["contact"] != "local" || a["job"] != "r-1: Add work" || a["repo"] != "org/r" {
		t.Fatalf("job alert = %v", a)
	}
	if a := by["org/r r-2"]; a["thread"] != nil || a["contact"] != nil || a["repo"] != "org/r" {
		t.Fatalf("alert for a deleted thread = %v", a)
	}
	if a := by["Disk usage at /state is 91%"]; a["thread"] != nil || a["repo"] != nil {
		t.Fatalf("alert about no job = %v", a)
	}
}
