package verify

import (
	"context"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestSmokeCheckReadOnlyEnforcementAndProbe(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/healthz" {
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"ok":true}`))
			return
		}
		w.WriteHeader(http.StatusServiceUnavailable)
	}))
	defer srv.Close()

	// 1. Valid GET smoke check loaded from .fleet.json
	sc, err := ParseSmokeCheck([]byte(`{
		"verify_command": "pytest -q",
		"smoke_check": {"url": "`+srv.URL+`/healthz", "expect_status": 200, "expect_body_contains": "\"ok\":true"}
	}`))
	if err != nil || sc == nil {
		t.Fatalf("ParseSmokeCheck = (%+v, %v)", sc, err)
	}
	res := RunSmokeCheck(context.Background(), sc)
	if !res.Passed || res.StatusCode != 200 {
		t.Fatalf("expected smoke pass, got %+v", res)
	}

	// 2. Failing status check
	failRes := RunSmokeCheck(context.Background(), &SmokeCheckSpec{URL: srv.URL + "/down", ExpectStatus: 200})
	if failRes.Passed || failRes.StatusCode != 503 {
		t.Fatalf("expected smoke failure 503, got %+v", failRes)
	}

	// 3. Strictly refuse mutating HTTP methods (POST/DELETE/PUT)
	for _, bad := range []string{"POST", "PUT", "DELETE", "PATCH"} {
		if _, err := ParseSmokeCheck([]byte(`{
			"smoke_check": {"url": "`+srv.URL+`/healthz", "method": "`+bad+`"}
		}`)); err == nil {
			t.Fatalf("expected error for mutating smoke_check method %s", bad)
		}
	}
}
