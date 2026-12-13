package server

import (
	"net/http"
	"strings"
	"testing"
	"time"
)

func postLogin(t *testing.T, url, password string) int {
	t.Helper()
	resp, err := http.Post(url+"/login", "application/json", strings.NewReader(`{"password":"`+password+`"}`))
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	return resp.StatusCode
}

// The sixth wrong password in the window is refused with 429, and so is the
// right one until the window passes (vap-83y9).
func TestLoginRefusesTheSixthWrongPassword(t *testing.T) {
	_, ts, _ := newTestServer(t, WithPassword("s3cr3t"))
	for i := 1; i <= loginGuessLimit; i++ {
		if got := postLogin(t, ts.URL, "wrong"); got != http.StatusUnauthorized {
			t.Fatalf("wrong password %d: %d", i, got)
		}
	}
	if got := postLogin(t, ts.URL, "wrong"); got != http.StatusTooManyRequests {
		t.Fatalf("sixth wrong password: %d", got)
	}
	if got := postLogin(t, ts.URL, "s3cr3t"); got != http.StatusTooManyRequests {
		t.Fatalf("right password inside the window: %d", got)
	}
}

// A right password gives its slot back, so the owner's own logins never
// count against them.
func TestLoginRightPasswordsDoNotCount(t *testing.T) {
	_, ts, _ := newTestServer(t, WithPassword("s3cr3t"))
	for i := 0; i < 2*loginGuessLimit; i++ {
		if got := postLogin(t, ts.URL, "s3cr3t"); got != http.StatusOK {
			t.Fatalf("login %d: %d", i, got)
		}
	}
}

// After the window a right password works again; another address is not
// held by the first one's guesses; the cap across addresses lifts in a
// minute.
func TestLoginLimitWindows(t *testing.T) {
	l := newLoginLimiter()
	t0 := time.Date(2026, 12, 13, 1, 0, 0, 0, time.UTC)
	for i := 0; i < loginGuessLimit; i++ {
		if !l.reserve("192.0.2.9", t0.Add(time.Duration(i)*time.Second)) {
			t.Fatalf("guess %d refused", i)
		}
	}
	if l.reserve("192.0.2.9", t0.Add(10*time.Second)) {
		t.Fatal("sixth guess allowed")
	}
	if !l.reserve("192.0.2.2", t0.Add(10*time.Second)) {
		t.Fatal("another address held by the first one's guesses")
	}
	after := t0.Add(loginGuessWindow + 5*time.Second)
	if !l.reserve("192.0.2.9", after) {
		t.Fatal("guess after the window refused")
	}

	g := newLoginLimiter()
	for i := 0; i < loginGlobalLimit; i++ {
		g.reserve("203.0.113."+string(rune('a'+i%26))+string(rune('a'+i/26)), t0)
	}
	if g.reserve("198.51.100.1", t0.Add(time.Second)) {
		t.Fatal("cap across addresses not applied")
	}
	if !g.reserve("198.51.100.1", t0.Add(loginGlobalWindow+time.Second)) {
		t.Fatal("cap across addresses did not lift")
	}
}
