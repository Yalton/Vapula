package store

import (
	"strings"
	"testing"
)

func TestCleanDetailTextKeepsTheStartAndTheEnd(t *testing.T) {
	text := "start " + strings.Repeat("middle ", 500) + "token=abc123 the real cause"
	got := CleanDetailText(text, 200)
	if n := len([]rune(got)); n != 200 {
		t.Fatalf("got %d runes: %q", n, got)
	}
	if !strings.HasPrefix(got, "start ") || !strings.HasSuffix(got, "[redacted credential] the real cause") {
		t.Fatalf("got %q", got)
	}
	if short := CleanDetailText("one\n  line", 200); short != "one line" {
		t.Fatalf("short = %q", short)
	}
}
