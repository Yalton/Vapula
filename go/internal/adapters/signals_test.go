package adapters

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"unicode/utf8"
)

func TestNtfyPushSendsHeadersAndRetriesOnce(t *testing.T) {
	var calls atomic.Int32
	var got *http.Request
	var body string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if calls.Add(1) == 1 {
			w.WriteHeader(http.StatusBadGateway)
			return
		}
		raw, _ := io.ReadAll(r.Body)
		got, body = r.Clone(context.Background()), string(raw)
	}))
	defer srv.Close()
	c := NtfyClient{URL: srv.URL + "/vapula", Token: "tk", HTTP: srv.Client()}
	err := c.Push(context.Background(), NtfyMessage{Title: "Vapula: needs you – org/r", Message: "r-1\nverify failed", Priority: "high", Tags: []string{"rotating_light"}, Click: "https://forge.example/pr/1"})
	if err != nil {
		t.Fatalf("push: %v", err)
	}
	if calls.Load() != 2 {
		t.Fatalf("calls = %d, want a retry after the 502", calls.Load())
	}
	if got.URL.Path != "/vapula" || got.Header.Get("Authorization") != "Bearer tk" || got.Header.Get("Priority") != "high" ||
		got.Header.Get("Title") != "Vapula: needs you ? org/r" || got.Header.Get("Click") == "" || body != "r-1\nverify failed" {
		t.Fatalf("request = %s %v body=%q", got.URL.Path, got.Header, body)
	}
}

func TestNtfyPushDoesNotRetryARefusal(t *testing.T) {
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		w.WriteHeader(http.StatusForbidden)
	}))
	defer srv.Close()
	err := NtfyClient{URL: srv.URL + "/t", Token: "secret-token", HTTP: srv.Client()}.Push(context.Background(), NtfyMessage{Message: "x"})
	if err == nil || calls.Load() != 1 {
		t.Fatalf("err=%v calls=%d, want one refused call", err, calls.Load())
	}
	if strings.Contains(err.Error(), "secret-token") || strings.Contains(err.Error(), srv.URL) {
		t.Fatalf("error names the token or URL: %v", err)
	}
}

// A page longer than the pager's limit is cut back to whole lines, or — with
// no whole line to keep — to whole sentences, and never inside a character;
// a first sentence too long for the page is replaced by a short complete
// fallback rather than cut off (vap-i6ch: an owner must never read a
// sentence cut off on the phone).
func TestANtfyPageTooLongIsCutAtWholeLines(t *testing.T) {
	push := func(t *testing.T, msg string) string {
		t.Helper()
		var body string
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			raw, _ := io.ReadAll(r.Body)
			body = string(raw)
		}))
		defer srv.Close()
		if err := (NtfyClient{URL: srv.URL + "/vapula", HTTP: srv.Client()}).Push(context.Background(), NtfyMessage{Message: msg}); err != nil {
			t.Fatalf("push: %v", err)
		}
		return body
	}
	t.Run("whole lines", func(t *testing.T) {
		var b strings.Builder
		var lines []string
		for i := 0; b.Len() < 5000; i++ {
			line := fmt.Sprintf("Line %d: the review of pull request #%d could not finish — an agent is looking into it.", i, i)
			lines = append(lines, line)
			b.WriteString(line)
			b.WriteString("\n")
		}
		got := push(t, b.String())
		if len(got) > NtfyMessageMax || !utf8.ValidString(got) || !strings.HasSuffix(got, "…") {
			t.Fatalf("body %d bytes, valid %v, ends with the ellipsis %v", len(got), utf8.ValidString(got), strings.HasSuffix(got, "…"))
		}
		kept := strings.TrimSuffix(got, "…")
		for _, line := range strings.Split(kept, "\n") {
			if !slices.Contains(lines, line) {
				t.Fatalf("a sentence was cut off: %q", line)
			}
		}
		if len(kept)+1 >= b.Len() {
			t.Fatalf("nothing was cut: kept %d of %d bytes", len(kept), b.Len())
		}
	})
	t.Run("no line break, whole sentences", func(t *testing.T) {
		var b strings.Builder
		for i := 0; b.Len() < 5000; i++ {
			fmt.Fprintf(&b, "The review of pull request #%d could not finish. ", i)
		}
		got := push(t, b.String())
		if len(got) > NtfyMessageMax || !utf8.ValidString(got) || !strings.HasSuffix(got, "…") {
			t.Fatalf("body %d bytes, valid %v: %q", len(got), utf8.ValidString(got), got)
		}
		kept := strings.TrimSuffix(got, "…")
		if !strings.HasSuffix(kept, ".") || !strings.HasPrefix(kept, "The review of pull request #0 ") {
			t.Fatalf("kept text does not end at a whole sentence: %q", kept[max(0, len(kept)-30):])
		}
	})
	t.Run("one oversized sentence", func(t *testing.T) {
		got := push(t, strings.Repeat("word ", 900)+"end")
		if got != tooLongPage {
			t.Fatalf("body = %q, want the short complete fallback", got)
		}
	})
	t.Run("no break at all", func(t *testing.T) {
		got := push(t, strings.Repeat("é", 3000)) // 6000 bytes, no sentence end at all
		if got != tooLongPage {
			t.Fatalf("body = %q, want the short complete fallback", got)
		}
	})
}

func TestAgoraPostSendsTheContract(t *testing.T) {
	var got map[string]any
	var auth string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || r.URL.Path != "/api/posts" {
			t.Errorf("%s %s", r.Method, r.URL.Path)
		}
		auth = r.Header.Get("Authorization")
		_ = json.NewDecoder(r.Body).Decode(&got)
		w.WriteHeader(http.StatusCreated)
	}))
	defer srv.Close()
	err := AgoraClient{URL: srv.URL + "/", Token: "tk", HTTP: srv.Client()}.Post(context.Background(), AgoraPost{
		Headline: strings.Repeat("h", 300), Summary: "s", Link: "not a url", Body: "b", Tag: "Order:X",
	})
	if err != nil {
		t.Fatalf("post: %v", err)
	}
	if auth != "Bearer tk" || len(got["headline"].(string)) != 200 || got["body"] != "b" {
		t.Fatalf("auth=%q body=%v", auth, got)
	}
	if _, ok := got["tag"]; ok {
		t.Fatalf("a tag Agora refuses was sent: %v", got["tag"])
	}
	if _, ok := got["link"]; ok {
		t.Fatalf("a link that is not http(s) was sent: %v", got["link"])
	}
}
