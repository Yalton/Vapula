package harnesses

import (
	"context"
	"fmt"
	"maps"
	"slices"
	"sort"
	"strings"
	"sync"
	"time"

	"gopkg.in/yaml.v3"
)

// A model the owner named for an agent can stop working: the provider
// refuses it (a retired or unoffered model), or the provider's model list no
// longer has it. Vapula then uses the same provider's medium-tier model in
// its place, and the agent's next provider when there is none. The owner's
// setting is never changed; the substitute ends when the model works again
// or the owner names another (vap-m8ue).

// ModelTiers is the tier table: per provider, tier name to models in order
// of preference (config/model_tiers.yaml).
type ModelTiers struct {
	Tiers map[string]map[string][]string `yaml:"tiers"`
}

// ParseModelTiers reads a tier table.
func ParseModelTiers(data []byte) (ModelTiers, error) {
	var t ModelTiers
	if err := yaml.Unmarshal(data, &t); err != nil {
		return ModelTiers{}, fmt.Errorf("model tiers: %w", err)
	}
	return t, nil
}

// Medium is provider's medium-tier models in order of preference.
func (t ModelTiers) Medium(provider string) []string {
	return t.Tiers[provider]["medium"]
}

// Reasons a named model has a substitute.
const (
	ModelRefused = "refused" // the provider refused it on a job
	ModelMissing = "missing" // the provider's model list no longer has it
)

// refusedModelMemory is how long a refused model keeps its substitute
// before Vapula tries it again, in case the refusal was the provider's
// mistake.
const refusedModelMemory = 24 * time.Hour

// ModelSubstitute is one named model Vapula does not use now, and what it
// uses instead ("" when the provider has no medium-tier model to offer).
type ModelSubstitute struct {
	Provider string    `json:"provider"`
	Named    string    `json:"named"`
	Use      string    `json:"use,omitempty"`
	Reason   string    `json:"reason"`
	Detail   string    `json:"detail,omitempty"`
	Since    time.Time `json:"since"`
}

type modelKey struct{ provider, model string }

// ModelSubstitutes is the fleet's record of named models that do not work
// and the medium-tier models used in their place. It is shared by the
// scheduler (job starts and reviews) and the server (the settings page and
// the periodic check). The zero value has no tiers and never substitutes.
type ModelSubstitutes struct {
	Tiers ModelTiers
	// List is provider's current model list (nil, err when it cannot be
	// read, which is never taken as a model being gone).
	List func(ctx context.Context, provider string) ([]ModelInfo, error)
	// OnNew is told of each named model that gets a substitute record for
	// the first time (one bead per model, not per job).
	OnNew func(ModelSubstitute)
	Now   func() time.Time

	mu      sync.Mutex
	entries map[modelKey]ModelSubstitute
	listed  map[string]map[string]bool // provider's last model list that could be read
}

func (m *ModelSubstitutes) now() time.Time {
	if m.Now != nil {
		return m.Now()
	}
	return time.Now()
}

// Refused records that provider refused model on a job.
func (m *ModelSubstitutes) Refused(provider, model, detail string) {
	m.note(provider, model, ModelRefused, detail)
}

func (m *ModelSubstitutes) note(provider, model, reason, detail string) {
	provider, model = strings.TrimSpace(provider), strings.TrimSpace(model)
	if m == nil || provider == "" || provider == "local" || model == "" {
		return
	}
	m.mu.Lock()
	if m.entries == nil {
		m.entries = map[modelKey]ModelSubstitute{}
	}
	k := modelKey{provider, model}
	old, had := m.entries[k]
	now := m.now().UTC()
	e := ModelSubstitute{Provider: provider, Named: model, Reason: reason, Detail: tailRunes(strings.TrimSpace(detail), 300), Since: now}
	// A repeat keeps the first time, except a refusal after the old one's
	// memory ran out: that refusal starts a new day.
	if had && old.Reason == reason && !(reason == ModelRefused && now.Sub(old.Since) >= refusedModelMemory) {
		e.Since = old.Since
	}
	m.entries[k] = e
	m.mu.Unlock()
	if !had && m.OnNew != nil {
		e.Use, _ = m.Use(provider, model, "")
		m.OnNew(e)
	}
}

// out reports whether model on provider must not be used now; the lock is
// held.
func (m *ModelSubstitutes) outLocked(provider, model string, now time.Time) bool {
	e, ok := m.entries[modelKey{provider, model}]
	if !ok {
		return false
	}
	if e.Reason == ModelRefused && now.Sub(e.Since) >= refusedModelMemory {
		delete(m.entries, modelKey{provider, model})
		return false
	}
	return true
}

// Use is the model to run on provider for the named model: named itself
// when it works, else the first medium-tier model that is not out, is not
// avoid (the model that wrote the work, for a review) and is on the
// provider's model list when that list is known. ok is false when there is
// no such model and the provider should be left out.
func (m *ModelSubstitutes) Use(provider, named, avoid string) (model string, ok bool) {
	named = strings.TrimSpace(named)
	if m == nil {
		return named, named != avoid || avoid == ""
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	now := m.now()
	if !m.outLocked(provider, named, now) && (avoid == "" || named != avoid) {
		return named, true
	}
	listed := m.listed[provider]
	for _, cand := range m.Tiers.Medium(provider) {
		if cand == named || cand == avoid || m.outLocked(provider, cand, now) {
			continue
		}
		if listed != nil && !listed[cand] {
			continue
		}
		return cand, true
	}
	return "", false
}

// Apply is eng with each named model that does not work replaced by its
// substitute, and each provider with none left out. avoid is the model that
// wrote the work on avoidProvider, which a review does not use (the review
// drops a provider whose named model wrote the work before this). A pinned engine keeps its model
// when there is no substitute: the job fails on it and moves on as before.
func (m *ModelSubstitutes) Apply(eng AgentEngine, avoidProvider, avoid string) AgentEngine {
	if m == nil {
		return eng
	}
	if len(eng.Models) > 0 {
		models := maps.Clone(eng.Models)
		for p, named := range models {
			a := ""
			if p == avoidProvider {
				a = avoid
			}
			use, ok := m.Use(p, named, a)
			if !ok {
				delete(models, p)
				continue
			}
			models[p] = use
		}
		eng.Models = models
	}
	if !eng.Picks() && strings.TrimSpace(eng.Model) != "" {
		if use, ok := m.Use(strings.TrimSpace(eng.Provider), eng.Model, ""); ok {
			eng.Model = use
		}
	}
	return eng
}

// Check reads each provider's model list and records the named models it
// no longer has; a model back on the list loses its "missing" record. A
// provider whose list cannot be read is skipped: an unread list never makes
// a model missing.
func (m *ModelSubstitutes) Check(ctx context.Context, named map[string][]string) {
	if m == nil || m.List == nil {
		return
	}
	providers := slices.Sorted(maps.Keys(named))
	for _, p := range providers {
		list, err := m.List(ctx, p)
		if err != nil || len(list) == 0 {
			continue
		}
		have := map[string]bool{}
		for _, mi := range list {
			have[mi.ID] = true
		}
		m.mu.Lock()
		if m.listed == nil {
			m.listed = map[string]map[string]bool{}
		}
		m.listed[p] = have
		for k, e := range m.entries {
			if k.provider == p && e.Reason == ModelMissing && have[k.model] {
				delete(m.entries, k)
			}
		}
		m.mu.Unlock()
		for _, model := range named[p] {
			if model = strings.TrimSpace(model); model != "" && !have[model] {
				m.note(p, model, ModelMissing, "not on the provider's model list")
			}
		}
	}
}

// Entries is the substitutes for the named models in force now, each with the
// model used in its place.
func (m *ModelSubstitutes) Entries() []ModelSubstitute {
	if m == nil {
		return nil
	}
	m.mu.Lock()
	keys := make([]modelKey, 0, len(m.entries))
	now := m.now()
	for k := range m.entries {
		if m.outLocked(k.provider, k.model, now) {
			keys = append(keys, k)
		}
	}
	out := make([]ModelSubstitute, 0, len(keys))
	for _, k := range keys {
		out = append(out, m.entries[k])
	}
	m.mu.Unlock()
	for i := range out {
		out[i].Use, _ = m.Use(out[i].Provider, out[i].Named, "")
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].Provider != out[j].Provider {
			return out[i].Provider < out[j].Provider
		}
		return out[i].Named < out[j].Named
	})
	return out
}
