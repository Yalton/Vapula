package server

import (
	"context"
	"errors"
	"fmt"
	"sync"
	"time"

	"vapula.dev/vapula/internal/harnesses"
)

// agyModels is the Gemini model list Settings offers for Antigravity:
// `agy models` (harnesses.ListAgyModels) followed by the models agy runs but
// does not list (harnesses.AgyKnownModels). Each read starts a container, so
// a list is kept for agyModelsFresh, and a failed read for agyModelsRetry.
// When agy cannot be read the known models are still offered, with the reason.
type agyModels struct {
	mu   sync.Mutex
	read func(ctx context.Context) ([]harnesses.ModelInfo, error)
	now  func() time.Time

	at     time.Time
	models []harnesses.ModelInfo
	err    error
}

const (
	agyModelsFresh = 30 * time.Minute
	agyModelsRetry = time.Minute
)

func newAgyModels(image string) *agyModels {
	return &agyModels{read: func(ctx context.Context) ([]harnesses.ModelInfo, error) {
		return harnesses.ListAgyModels(ctx, "", image, harnesses.AgyAuthDir())
	}}
}

// list is the models to offer, and why agy's own list is missing when it is.
func (a *agyModels) list(ctx context.Context) ([]harnesses.ModelInfo, error) {
	a.mu.Lock()
	defer a.mu.Unlock()
	now := time.Now()
	if a.now != nil {
		now = a.now()
	}
	keep := agyModelsFresh
	if a.err != nil {
		keep = agyModelsRetry
	}
	if a.at.IsZero() || now.Sub(a.at) >= keep {
		// One page closing must not cut the read short for the next one.
		a.models, a.err = a.read(context.WithoutCancel(ctx))
		// Stamped after the read, which can take its whole timeout: a hung
		// agy is then not started again by every page until it is due.
		a.at = time.Now()
		if a.now != nil {
			a.at = a.now()
		}
	}
	models := harnesses.WithAgyKnownModels(a.models)
	switch {
	case errors.Is(a.err, harnesses.ErrAgyNotSignedIn):
		return models, fmt.Errorf("Vapula could not read the full Gemini model list: %w. "+
			"The models known to work are listed; choose Other… to type another name.", harnesses.ErrAgyNotSignedIn)
	case a.err != nil:
		return models, fmt.Errorf("Vapula could not read the full Gemini model list: %v. The models known to work are listed; choose Other… to type another name.", a.err)
	}
	return models, nil
}

// forget has the next list read agy again, as after a new sign-in.
func (a *agyModels) forget() {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.at = time.Time{}
}
