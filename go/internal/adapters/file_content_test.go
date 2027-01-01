package adapters

import (
	"context"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func TestForgejoFileContentDecodesTheFile(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/v1/repos/org/rules/contents/fleet/visibility.json" {
			http.NotFound(w, r)
			return
		}
		_, _ = w.Write([]byte(`{"encoding":"base64","content":"eyJyZXBvcyI6W119"}`))
	}))
	t.Cleanup(ts.Close)
	f := NewForgeRouter(NewForgejoClient(ts.URL, "tok", time.Second), nil)
	raw, err := f.FileContent(context.Background(), "org", "rules", "fleet/visibility.json")
	if err != nil || string(raw) != `{"repos":[]}` {
		t.Fatalf("FileContent = %q, %v", raw, err)
	}
}
