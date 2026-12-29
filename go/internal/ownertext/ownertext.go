// Package ownertext writes the few plain sentences the owner reads first
// about a job that stopped (vap-xw46): in the Inbox, on the job page banner
// and in the outcome feed. A cue (Needs you, or For your information) leads
// one or two short sentences that say what happened and what the owner
// should do. They carry no ids, hashes, commands, file names or process
// numbers; the agent's full report stays behind Details.
//
// A Writer drafts the text. LocalModel is the one implemented: the fleet's
// own model server, never a paid provider. Every draft is checked by Check,
// and a draft that breaks a rule, or no draft at all because the model is
// down, is replaced by Fallback, a fixed sentence per kind of stop.
package ownertext

import (
	"context"
	"errors"
	"fmt"
	"regexp"
	"strings"
)

// Facts are what a summary is written from.
type Facts struct {
	Repo        string // owner/name
	Title       string
	Instruction string
	// State is the job's state as the owner sees it: blocked, needs_owner,
	// stalled, usage-wait, failed.
	State     string
	Phase     string // the work item's phase, "" when unknown
	ErrorKind string
	// Detail is the agent's or Vapula's full report (the thread's reason).
	Detail string
}

// Writer drafts a summary. A draft is only a draft: callers pass it to
// Check, and use Fallback when it fails.
type Writer interface {
	Write(ctx context.Context, f Facts) (string, error)
}

// MaxSentences bounds a summary.
const MaxSentences = 2

const (
	maxChars         = 300
	maxSentenceWords = 32
)

var (
	sentenceEnd = regexp.MustCompile(`[.!?]+(\s+|$)`)
	// Things the owner should never have to read in a summary.
	forbidden = []struct {
		re   *regexp.Regexp
		what string
	}{
		{regexp.MustCompile("`"), "a backtick"},
		{regexp.MustCompile(`\b\d{4,}\b`), "a long number"},
		{regexp.MustCompile(`(?i)\bpids?\b|\bprocess \d`), "a process number"},
		{regexp.MustCompile(`#\d+`), "a pull request or issue number"},
		{regexp.MustCompile(`\b[A-Za-z][A-Za-z0-9]*-[A-Za-z0-9]*\d[A-Za-z0-9]*\b`), "an id"},
		{regexp.MustCompile(`\S/\S`), "a path"},
		{regexp.MustCompile(`(?i)\b[\w-]+\.(go|py|ts|tsx|js|mjs|json|ya?ml|toml|md|sh|sql|txt|lock|env)\b`), "a file name"},
		{regexp.MustCompile(`(?i)https?:|\bwww\.`), "a link"},
		{regexp.MustCompile(`(?m)^\s*([#*>|-]|\d+\.)\s`), "markdown"},
		{regexp.MustCompile(`[{}\[\]<>=$]`), "code"},
	}
)

// hexRun is a hash-like run: seven or more hex digits. Check rejects one
// that mixes digits and letters, so a word such as "defaced" passes.
var hexRun = regexp.MustCompile(`(?i)\b[0-9a-f]{7,}\b`)

// Check reports why text is not a summary the owner should read, or nil.
func Check(text string) error {
	t := strings.TrimSpace(text)
	if t == "" {
		return errors.New("empty")
	}
	if len(t) > maxChars {
		return fmt.Errorf("longer than %d characters", maxChars)
	}
	if strings.Contains(t, "\n\n") {
		return errors.New("more than one paragraph")
	}
	if n := len(Sentences(t)); n > MaxSentences {
		return fmt.Errorf("%d sentences, more than %d", n, MaxSentences)
	}
	for _, s := range Sentences(t) {
		if len(strings.Fields(s)) > maxSentenceWords {
			return fmt.Errorf("a sentence longer than %d words", maxSentenceWords)
		}
	}
	for _, m := range hexRun.FindAllString(t, -1) {
		if strings.ContainsAny(m, "0123456789") && strings.ContainsAny(strings.ToLower(m), "abcdef") {
			return errors.New("has a hash")
		}
	}
	for _, f := range forbidden {
		if f.re.MatchString(t) {
			return errors.New("has " + f.what)
		}
	}
	return nil
}

// saysNothingToDo matches a draft telling the owner there is nothing to do.
var saysNothingToDo = regexp.MustCompile(`(?i)nothing (more |else )?(for you )?to do|nothing (you need|needed from you|is needed from you)|no (further )?action (is )?(needed|required)|no need (for you )?to`)

// heldForOwner matches a draft saying the job was stopped for the owner to
// check, which a job that changed nothing must say: else it reads as done.
var heldForOwner = regexp.MustCompile(`(?i)for you to (check|review|confirm|decide)`)

// CheckFor is Check for a summary of f: a stop the owner must act on may
// not tell them there is nothing to do.
func CheckFor(f Facts, text string) error {
	if err := Check(text); err != nil {
		return err
	}
	if !NothingForOwner(f) && saysNothingToDo.MatchString(text) {
		return errors.New("says there is nothing to do, but the owner must act")
	}
	if Kind(f) == KindNoChange && !heldForOwner.MatchString(text) {
		return errors.New("does not say why the job is held for the owner")
	}
	return nil
}

// Sentences splits text at full stops, question and exclamation marks.
func Sentences(text string) []string {
	var out []string
	rest := strings.TrimSpace(text)
	for rest != "" {
		loc := sentenceEnd.FindStringIndex(rest)
		if loc == nil {
			out = append(out, rest)
			break
		}
		out = append(out, strings.TrimSpace(rest[:loc[1]]))
		rest = strings.TrimSpace(rest[loc[1]:])
	}
	return out
}

// Tidy is a draft with its whitespace collapsed and surrounding quotes
// dropped, as models often wrap their answer.
func Tidy(text string) string {
	t := strings.Join(strings.Fields(text), " ")
	t = strings.Trim(t, "\"“”' ")
	return t
}
