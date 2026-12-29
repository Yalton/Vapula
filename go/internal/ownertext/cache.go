package ownertext

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"sync"
	"time"
)

// Summaries keeps one summary per job state, so the model is asked once
// per stop and never while a page loads. Summary answers at once, with the
// fallback until the model's draft is ready; one background worker drafts
// in turn, so summaries never put more than one request at a time on the
// model server. The zero value is not usable; use NewSummaries.
type Summaries struct {
	writer  Writer
	timeout time.Duration
	logf    func(string, ...any)

	mu      sync.Mutex
	done    map[string]string
	pending map[string]bool
	queue   chan request
	start   sync.Once
	// downUntil: the model failed, so no draft is asked for before then.
	downUntil time.Time
	now       func() time.Time
}

type request struct {
	key string
	f   Facts
}

const (
	maxEntries   = 2000
	queueLen     = 64
	draftTimeout = 3 * time.Minute
	// downPause is how long a failed model is left alone; its jobs keep
	// the fallback and are asked for again after it.
	downPause = 5 * time.Minute
)

// NewSummaries drafts with w; a nil w always uses the fallback.
func NewSummaries(w Writer, logf func(string, ...any)) *Summaries {
	return &Summaries{writer: w, timeout: draftTimeout, logf: logf,
		done: map[string]string{}, pending: map[string]bool{}, queue: make(chan request, queueLen), now: time.Now}
}

// Key names a job state: the job and everything a summary is written from.
func Key(id string, f Facts) string {
	h := sha256.Sum256([]byte(f.State + "\x00" + f.Phase + "\x00" + f.ErrorKind + "\x00" + f.Title + "\x00" + f.Detail))
	return id + ":" + hex.EncodeToString(h[:8])
}

// Summary is the summary for f under key: the checked draft when there is
// one, else the fallback, asking for a draft in the background. A stop that
// needs nothing from the owner keeps its fixed sentence.
func (s *Summaries) Summary(key string, f Facts) string {
	if s == nil || NothingForOwner(f) {
		return Fallback(f)
	}
	s.mu.Lock()
	if text, ok := s.done[key]; ok {
		s.mu.Unlock()
		return text
	}
	ask := s.writer != nil && !s.pending[key] && !s.now().Before(s.downUntil)
	if ask {
		s.pending[key] = true
	}
	s.mu.Unlock()
	if ask {
		s.start.Do(func() { go s.work() })
		select {
		case s.queue <- request{key, f}:
		default:
			s.mu.Lock()
			delete(s.pending, key) // full: asked again on a later load
			s.mu.Unlock()
		}
	}
	return Fallback(f)
}

// Now drafts f's summary within wait, for a message sent once (the feed),
// and keeps it; past wait, or with no usable draft, it is the fallback.
func (s *Summaries) Now(ctx context.Context, key string, f Facts, wait time.Duration) string {
	if s == nil || s.writer == nil || NothingForOwner(f) {
		return Fallback(f)
	}
	s.mu.Lock()
	text, ok := s.done[key]
	s.mu.Unlock()
	if ok {
		return text
	}
	ctx, cancel := context.WithTimeout(ctx, wait)
	defer cancel()
	text, ok = s.draft(ctx, f)
	if ok {
		s.keep(key, text)
	}
	return text
}

func (s *Summaries) work() {
	for r := range s.queue {
		ctx, cancel := context.WithTimeout(context.Background(), s.timeout)
		text, ok := s.draft(ctx, r.f)
		cancel()
		if ok {
			s.keep(r.key, text)
		}
		s.mu.Lock()
		delete(s.pending, r.key)
		s.mu.Unlock()
	}
}

// draft is the model's checked draft, or the fallback. ok is false when
// the model could not be asked, so the fallback is not kept: a draft is
// asked for again once the model has had downPause to come back. A draft
// that breaks the rules is kept as the fallback, so it is not asked again.
func (s *Summaries) draft(ctx context.Context, f Facts) (string, bool) {
	text, err := s.writer.Write(ctx, f)
	if err != nil {
		s.log("ownertext: model draft failed, using the fixed sentence: %v", err)
		s.mu.Lock()
		s.downUntil = s.now().Add(downPause)
		s.mu.Unlock()
		return Fallback(f), false
	}
	text = Tidy(text)
	if err := CheckFor(f, text); err != nil {
		s.log("ownertext: model draft rejected (%v), using the fixed sentence", err)
		return Fallback(f), true
	}
	return text, true
}

func (s *Summaries) keep(key, text string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if len(s.done) >= maxEntries {
		s.done = map[string]string{}
	}
	s.done[key] = text
}

func (s *Summaries) log(format string, args ...any) {
	if s.logf != nil {
		s.logf(format, args...)
	}
}
