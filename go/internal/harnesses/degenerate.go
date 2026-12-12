package harnesses

import (
	"errors"
	"fmt"
	"unicode"
)

// ErrModelDegenerate marks a run stopped because the model's output
// degenerated: it kept streaming text that repeats itself, with no tool
// call (vap-39xd). It is the model failing, not the model server, so the job
// fails with the reason and is not run on the same model again.
var ErrModelDegenerate = errors.New("the model's output degenerated")

// The novelty rule: of the last noveltyWindow characters a model streamed
// since its last tool call, fewer than noveltyMinDistinct of the
// noveltyGram-character substrings are distinct. Whitespace is dropped, so
// "/ // ///" and "//////" read alike.
//
// Tuned on 2026-12-12 against the saved worker transcripts on devbox and 300
// Claude Code sessions: no normal run went below 0.84 (repetitive code such
// as a JSON list scored 0.58), while a sentence or paragraph repeated in a
// loop scored under 0.02 and '/' chunks scored 0. A loop whose period is
// longer than noveltyWindow*noveltyMinDistinct characters is not caught.
const (
	noveltyWindow      = 8000
	noveltyGram        = 16
	noveltyMinDistinct = 0.1
	// noveltyEvery is how many new characters pass between checks.
	noveltyEvery = 1000
)

// noveltyGuard watches the text one turn streams between tool calls and
// trips when it stops bringing anything new. It is fed by every harness: the
// ACP session's chunks and the stream-json readers' text blocks.
type noveltyGuard struct {
	buf     []rune // normalized text since the last tool call, at most noveltyWindow
	since   int    // runes added since the last check
	tripped bool
	ratio   float64 // the distinct share when it tripped
	sample  string  // the text at the end of the window when it tripped
}

// toolCall starts over: a model that acts is not stuck.
func (g *noveltyGuard) toolCall() {
	g.buf, g.since = g.buf[:0], 0
}

// text adds streamed text and reports whether this call tripped the guard
// (true once; later calls return false).
func (g *noveltyGuard) text(t string) bool {
	if g.tripped {
		return false
	}
	for _, r := range t {
		if unicode.IsSpace(r) {
			continue
		}
		g.buf = append(g.buf, r)
		g.since++
	}
	if over := len(g.buf) - noveltyWindow; over > 0 {
		g.buf = append(g.buf[:0], g.buf[over:]...)
	}
	if len(g.buf) < noveltyWindow || g.since < noveltyEvery {
		return false
	}
	g.since = 0
	r := distinctShare(g.buf, noveltyGram)
	if r >= noveltyMinDistinct {
		return false
	}
	g.tripped, g.ratio = true, r
	g.sample = string(g.buf[len(g.buf)-min(80, len(g.buf)):])
	return true
}

// reason says what the guard saw, for the job's failure reason.
func (g *noveltyGuard) reason() string {
	return fmt.Sprintf("the model streamed %d characters with no tool call in which only %.0f%% of the text was new (it ended %q)",
		noveltyWindow, g.ratio*100, g.sample)
}

// distinctShare is the share of distinct k-rune substrings of s.
func distinctShare(s []rune, k int) float64 {
	n := len(s) - k + 1
	if n <= 0 {
		return 1
	}
	seen := make(map[string]struct{}, n)
	for i := 0; i < n; i++ {
		seen[string(s[i:i+k])] = struct{}{}
	}
	return float64(len(seen)) / float64(n)
}
