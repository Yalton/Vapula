package store

import (
	"context"
	"testing"
	"time"
)

// Ending logins keeps only the named one, whatever second each was made in.
func TestEndWebSessionsExceptKeepsOnlyTheNamedLogin(t *testing.T) {
	st := openTestStore(t)
	ctx := context.Background()
	now := time.Now()
	for _, h := range []string{"keep", "other1", "other2"} {
		if err := st.SaveWebSession(ctx, h, now, now.Add(time.Hour)); err != nil {
			t.Fatal(err)
		}
	}
	if err := st.EndWebSessionsExcept(ctx, "keep"); err != nil {
		t.Fatal(err)
	}
	for h, want := range map[string]bool{"keep": true, "other1": false, "other2": false} {
		_, exp, err := st.WebSession(ctx, h)
		if err != nil {
			t.Fatal(err)
		}
		if got := !exp.IsZero(); got != want {
			t.Errorf("%s survives = %v, want %v", h, got, want)
		}
	}
}
