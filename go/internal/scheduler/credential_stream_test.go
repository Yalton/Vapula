package scheduler

import (
	"strings"
	"testing"
)

// The diff is read in pieces, so a credential across two of them, far into a
// long line, is still found, and only added lines count.
func TestACredentialIsFoundAcrossPiecesOfALongLine(t *testing.T) {
	const token = "ya29.abcdefghijklmnopqrstuvwxyz012345"
	for name, c := range map[string]struct {
		diff string
		want bool
	}{
		"across the piece boundary": {"+" + strings.Repeat("x", 64<<10-10) + token + "\n", true},
		"far into a long line":      {"+" + strings.Repeat("x", 1<<20) + token, true},
		"in a removed long line":    {"-" + strings.Repeat("x", 1<<20) + token + "\n+clean\n", false},
		"after a long added line":   {"+" + strings.Repeat("x", 1<<20) + "\n " + token + "\n", false},
	} {
		got, err := addsCredential(strings.NewReader(c.diff), nil)
		if err != nil || got != c.want {
			t.Errorf("%s: found=%v err=%v, want %v", name, got, err, c.want)
		}
	}
}
