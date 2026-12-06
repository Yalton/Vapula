package runner

import (
	"errors"
	"math"
	"testing"
)

const testTicketSecret = "0123456789abcdef0123456789abcdef"

func TestTicketCanonicalRequestAndPythonGoldenVectors(t *testing.T) {
	req := map[string]any{
		"cmd":    []string{"pytest", "-q"},
		"html":   "<a&b>",
		"whole":  42.0,
		"nested": map[string]any{"b": 1, "a": true},
	}
	canon, err := CanonicalRequest(req)
	if err != nil {
		t.Fatalf("CanonicalRequest: %v", err)
	}
	wantCanon := `{"cmd":["pytest","-q"],"html":"<a&b>","nested":{"a":true,"b":1},"whole":42}`
	if string(canon) != wantCanon {
		t.Fatalf("canon = %s, want %s", canon, wantCanon)
	}

	// Golden vectors generated from controller/vapula/run_ticket.py.
	wantStart := "v2.1700000300.d29ya3N0YXRpb24.cBDqGGycxNgcpQdM4b4uZbQxid0LgoxgBWfl-2TGy4Q.HcwuDlEmZiBeTpDWw2Rkde4ZKkghiwSt9aHNkBr00Ig"
	gotStart, err := SignTicket(testTicketSecret, "run-abc-123", "workstation", 1700000300, canon, "")
	if err != nil {
		t.Fatalf("SignTicket start: %v", err)
	}
	if gotStart != wantStart {
		t.Fatalf("start ticket = %q, want %q", gotStart, wantStart)
	}

	wantRepo := "v2.1700000300.d29ya3N0YXRpb24.cBDqGGycxNgcpQdM4b4uZbQxid0LgoxgBWfl-2TGy4Q.b3JnL3NhbXBsZS1yZXBv.Eodd-xi2PF455YE7IBgB8WeJ6ufWOmxYnrqNOOTceg8"
	gotRepo, err := SignTicket(testTicketSecret, "run-abc-123", "workstation", 1700000300, canon, "org/sample-repo")
	if err != nil {
		t.Fatalf("SignTicket repo: %v", err)
	}
	if gotRepo != wantRepo {
		t.Fatalf("repo ticket = %q, want %q", gotRepo, wantRepo)
	}

	wantStatus := "v2.1700000300.d29ya3N0YXRpb24.-.i8L6cY0rlkvDmAIxfAGQLsB5vqU0kGLgGuwhGM0sGbE"
	gotStatus, err := SignTicket(testTicketSecret, "run-abc-123", "workstation", 1700000300, nil, "")
	if err != nil {
		t.Fatalf("SignTicket status: %v", err)
	}
	if gotStatus != wantStatus {
		t.Fatalf("status ticket = %q, want %q", gotStatus, wantStatus)
	}

	if got := SlotKey("workstation", "org/sample-repo", "main"); got != "474784f93fa56c7d48a686df7f4d2d23" {
		t.Fatalf("SlotKey = %q, want 474784f93fa56c7d48a686df7f4d2d23", got)
	}
	if got := CacheScope("org/sample-repo"); got != "a39d678d27c122e7" {
		t.Fatalf("CacheScope = %q, want a39d678d27c122e7", got)
	}

	verified, err := VerifyTicket(testTicketSecret, "run-abc-123", gotRepo, 1700000000, MaxLifetime)
	if err != nil {
		t.Fatalf("VerifyTicket repo: %v", err)
	}
	if verified.Client != "workstation" || verified.Repo != "org/sample-repo" || verified.Expires != 1700000300 {
		t.Fatalf("unexpected verified ticket: %+v", verified)
	}
	if err := CheckRequest(verified, canon); err != nil {
		t.Fatalf("CheckRequest exact bytes: %v", err)
	}
}

func TestTicketRejectionsAndSecurityOrdering(t *testing.T) {
	canon, _ := CanonicalRequest(map[string]any{"cmd": []string{"go", "test"}})
	tok, err := SignTicket(testTicketSecret, "run-1", "cli", 1700000300, canon, "")
	if err != nil {
		t.Fatalf("SignTicket: %v", err)
	}

	assertReason := func(err error, want string) {
		t.Helper()
		var te *TicketError
		if !errors.As(err, &te) {
			t.Fatalf("expected *TicketError(%q), got %v", want, err)
		}
		if te.Reason != want {
			t.Fatalf("reason = %q, want %q", te.Reason, want)
		}
	}

	// Wrong run ID fails MAC before expiry check even if expired.
	_, err = VerifyTicket(testTicketSecret, "run-2", tok, 1700000999, MaxLifetime)
	assertReason(err, ReasonBadSignature)

	// Expired genuine ticket.
	_, err = VerifyTicket(testTicketSecret, "run-1", tok, 1700000300, MaxLifetime)
	assertReason(err, ReasonExpired)

	// Expiry too far ahead.
	_, err = VerifyTicket(testTicketSecret, "run-1", tok, 1699999000, MaxLifetime)
	assertReason(err, ReasonTooFarAhead)

	// Malformed v1 ticket.
	_, err = VerifyTicket(testTicketSecret, "run-1", "v1.1700000300.Y2xp.-.mac", 1700000000, MaxLifetime)
	assertReason(err, ReasonMalformed)

	// Different request bytes rejected.
	verified, err := VerifyTicket(testTicketSecret, "run-1", tok, 1700000000, MaxLifetime)
	if err != nil {
		t.Fatalf("VerifyTicket: %v", err)
	}
	assertReason(CheckRequest(verified, []byte(`{"cmd":["other"]}`)), ReasonOtherRequest)

	// Status-only ticket rejected for start.
	statusTok, _ := SignTicket(testTicketSecret, "run-1", "cli", 1700000300, nil, "")
	statusTicket, err := VerifyTicket(testTicketSecret, "run-1", statusTok, 1700000000, MaxLifetime)
	if err != nil {
		t.Fatalf("VerifyTicket status: %v", err)
	}
	assertReason(CheckRequest(statusTicket, canon), ReasonNotForStart)
}

func TestTicketCanonicalRejectsNonFiniteAndDeepNesting(t *testing.T) {
	if _, err := CanonicalRequest(map[string]any{"x": math.NaN()}); err == nil {
		t.Fatal("expected NaN error")
	}
	if _, err := CanonicalRequest(map[string]any{"x": math.Inf(1)}); err == nil {
		t.Fatal("expected +Inf error")
	}
	deep := map[string]any{"leaf": 1}
	for i := 0; i < 20; i++ {
		deep = map[string]any{"n": deep}
	}
	if _, err := CanonicalRequest(deep); err == nil {
		t.Fatal("expected max nesting depth error")
	}
}
