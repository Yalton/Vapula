package server

import (
	"context"
	"encoding/json"
	"errors"
	"log"
	"maps"
	"math"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"vapula.dev/vapula/internal/harnesses"
)

// Where the usage guard's readings come from, the last good one of each
// provider, which outlives a restart, and the answer file of the usage hook.

// usageReading is how much of its week a provider has used.
type usageReading struct {
	Used     float64    `json:"used_percent"`
	ResetsAt *time.Time `json:"resets_at"`
	// ReadAt is when the provider's own numbers were read.
	ReadAt time.Time `json:"read_at"`
	// FiveHour and FiveHourResetsAt are the five-hour window of the same read,
	// where the provider has one.
	FiveHour         *float64   `json:"five_hour_percent,omitempty"`
	FiveHourResetsAt *time.Time `json:"five_hour_resets_at,omitempty"`
}

// anyProvider keys a failure of the whole source.
const anyProvider = ""

// usageSource reads the providers' week. readings and failures are keyed by
// the source's provider names; a provider it cannot read has no reading.
type usageSource interface {
	Read(now time.Time) (readings map[string]usageReading, failures map[string]string)
}

// brokerUsageSource reads the credential broker's status op.
type brokerUsageSource struct {
	status func() (map[string]harnesses.BrokerProviderStatus, error)
}

func (b brokerUsageSource) Read(now time.Time) (map[string]usageReading, map[string]string) {
	statuses, err := b.status()
	if err != nil {
		return nil, map[string]string{anyProvider: "the credential broker cannot be read: " + err.Error()}
	}
	readings, failures := map[string]usageReading{}, map[string]string{}
	for name, st := range statuses {
		if st.State != "ok" {
			failures[name] = strings.TrimSuffix(st.State+": "+st.Detail, ": ")
			continue
		}
		used, ok := st.Window["seven_day"].(float64)
		if !ok || math.IsNaN(used) || used < 0 {
			continue
		}
		r := usageReading{Used: used, ReadAt: st.ReadAt}
		if r.ReadAt.IsZero() {
			r.ReadAt = now // a broker from before it reported the time
		}
		if at := windowReset(st.Window, "seven_day"); !at.IsZero() {
			r.ResetsAt = &at
		}
		if five, ok := st.Window["five_hour"].(float64); ok && !math.IsNaN(five) {
			r.FiveHour = &five
			if at := windowReset(st.Window, "five_hour"); !at.IsZero() {
				r.FiveHourResetsAt = &at
			}
		}
		readings[name] = r
	}
	return readings, failures
}

// usageSources reads several sources as one.
type usageSources []usageSource

func (u usageSources) Read(now time.Time) (map[string]usageReading, map[string]string) {
	readings, failures := map[string]usageReading{}, map[string]string{}
	for _, source := range u {
		got, why := source.Read(now)
		maps.Copy(readings, got)
		maps.Copy(failures, why)
	}
	return readings, failures
}

// agyUsageRefresh is how often agy is asked, well within max_age_minutes.
const agyUsageRefresh = 10 * time.Minute

// agyUsageSource reads Antigravity's week, which the broker does not meter.
// A read starts a container, so it runs in the background and Read gives what
// the last one found. It always names antigravity among the failures, empty
// when fine, so a broker that is down is not blamed for it.
type agyUsageSource struct {
	read func() (usageReading, error)

	mu      sync.Mutex
	askedAt time.Time
	reading bool
	last    map[string]usageReading
	why     string
}

func newAgyUsageSource(image string) *agyUsageSource {
	return &agyUsageSource{read: func() (usageReading, error) {
		used, reset, err := harnesses.ReadAgyWeek(context.Background(), "", image, harnesses.AgyAuthDir())
		r := usageReading{Used: used, ReadAt: time.Now()}
		if !reset.IsZero() {
			r.ResetsAt = &reset
		}
		return r, err
	}}
}

func (a *agyUsageSource) Read(now time.Time) (map[string]usageReading, map[string]string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	if !a.reading && now.Sub(a.askedAt) >= agyUsageRefresh {
		a.reading, a.askedAt = true, now
		go a.refresh()
	}
	return a.last, map[string]string{"antigravity": a.why}
}

func (a *agyUsageSource) refresh() {
	r, err := a.read()
	a.mu.Lock()
	defer a.mu.Unlock()
	a.reading, a.last, a.why = false, nil, ""
	if err != nil {
		a.why = err.Error()
		log.Printf("usage guard: Antigravity's week: %v", err)
		return
	}
	a.last = map[string]usageReading{"antigravity": r}
}

// fileUsageSource is the fake reader of test configurations (config.json
// usage_guard.readings_file): the readings are what the file holds.
type fileUsageSource struct{ path string }

func (f fileUsageSource) Read(time.Time) (map[string]usageReading, map[string]string) {
	var readings map[string]usageReading
	raw, err := os.ReadFile(f.path)
	if err == nil {
		err = json.Unmarshal(raw, &readings)
	}
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		return nil, map[string]string{anyProvider: err.Error()}
	}
	return readings, nil
}

// usageGuard keeps each provider's last good reading in file.
type usageGuard struct {
	source usageSource
	file   string

	mu     sync.Mutex
	loaded bool
	last   map[string]usageReading
}

func newUsageGuard(stateDir, fakeReadings string, broker func() (map[string]harnesses.BrokerProviderStatus, error)) *usageGuard {
	g := &usageGuard{source: brokerUsageSource{status: broker}}
	if fakeReadings != "" {
		log.Printf("usage guard: readings come from the test file %s, not from the providers", fakeReadings)
		g.source = fileUsageSource{path: fakeReadings}
	}
	if stateDir != "" {
		g.file = filepath.Join(stateDir, "usage-readings.json")
	}
	return g
}

// readings is the last good reading of each provider after asking the source
// once more, and what failed this time.
func (g *usageGuard) readings(now time.Time) (map[string]usageReading, map[string]string) {
	got, failures := g.source.Read(now)
	g.mu.Lock()
	defer g.mu.Unlock()
	if !g.loaded {
		g.loaded, g.last = true, map[string]usageReading{}
		if raw, err := os.ReadFile(g.file); err == nil {
			if err := json.Unmarshal(raw, &g.last); err != nil || g.last == nil {
				log.Printf("usage guard: the saved readings are broken: %v", err)
				g.last = map[string]usageReading{}
			}
		}
	}
	changed := false
	for name, r := range got {
		if old, ok := g.last[name]; !ok || r.ReadAt.After(old.ReadAt) {
			g.last[name], changed = r, true
		}
	}
	if changed && g.file != "" {
		raw, err := json.Marshal(g.last)
		if err == nil {
			err = writeFileAtomic(g.file, raw)
		}
		if err != nil {
			log.Printf("usage guard: save the readings: %v", err)
		}
	}
	return maps.Clone(g.last), failures
}

// usageAnswerRefresh is how often vapulad reads again and rewrites the answer
// file; well within the time a reading counts.
const usageAnswerRefresh = 5 * time.Minute

// WriteUsageAnswer saves the answer file of the usage hook on this machine,
// where settings name it.
func (s *Server) WriteUsageAnswer() error {
	answer, g, err := s.usageProviders()
	if err != nil {
		return err
	}
	path := *g.AnswerFile
	if path == "" {
		return nil
	}
	if rest, ok := strings.CutPrefix(path, "~/"); ok {
		home, err := os.UserHomeDir()
		if err != nil {
			return err
		}
		path = filepath.Join(home, rest)
	}
	raw, err := json.Marshal(answer)
	if err != nil {
		return err
	}
	return writeFileAtomic(path, raw)
}

// WatchUsage keeps the readings and the answer file fresh until ctx ends, and
// sends alert when a reading with a weekly line goes missing.
func (s *Server) WatchUsage(ctx context.Context, alert OwnerAlerter) {
	tick := time.NewTicker(usageAnswerRefresh)
	defer tick.Stop()
	for {
		if err := s.WriteUsageAnswer(); err != nil {
			log.Printf("usage guard: write the answer file: %v", err)
		}
		s.checkUsageReadings(ctx, alert)
		select {
		case <-ctx.Done():
			return
		case <-tick.C:
		}
	}
}
