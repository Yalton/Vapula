package adapters

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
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
