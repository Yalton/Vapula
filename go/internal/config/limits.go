package config

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// Limits are vapulad's operational limits: how long a job waits, retries and
// repairs before it gives up. They come from the optional "limits" section of
// ~/.config/vapula/config.json; a missing key keeps its default.
type Limits struct {
	// LeaseTTL is how long a claimed work item's lease lasts.
	LeaseTTL time.Duration
	// MaxBatch is the most work items one scheduler tick claims.
	MaxBatch int
	// MaxLaunchFailures is how many failed worker launches an item gets
	// before it goes to the owner.
	MaxLaunchFailures int
	// MaxStarts is how often one job is started, whatever queued it again,
	// before it stops (vap-oxa29).
	MaxStarts int
	// MaxInfraRequeues is how many times an item is requeued because the
	// model server stayed down; each requeue already retried for
	// ModelRetryWindow.
	MaxInfraRequeues int
	// ModelRetryWindow is how long a turn retries a failing model server.
	ModelRetryWindow time.Duration
	// FrontierRetryWindow is how long a turn retries a failing frontier
	// provider before the job moves to the next provider.
	FrontierRetryWindow time.Duration
	// MaxRepairs is how many repair turns a failing verify command gets.
	MaxRepairs int
	// IdleTimeout stops a worker with no activity for this long, unless the
	// agent sets its own idle_minutes. Zero means no idle stop.
	IdleTimeout time.Duration
	// CIPollInterval, CIWaitTimeout (for each running check) and
	// CIQueueTimeout (for a free runner) bound waiting for a PR's CI.
	CIPollInterval time.Duration
	CIWaitTimeout  time.Duration
	CIQueueTimeout time.Duration
	// MaxRebases is how many times a PR is rebased after a merge conflict, or
	// because a fast-forward-only base moved on.
	MaxRebases int
	// MaxCIRepairs is how many agent rounds a PR whose CI failed gets.
	MaxCIRepairs int
	// MaxReviewRepairs is how many agent rounds fix what the PR reviewer
	// asked to change before the PR goes to the owner (vap-fx5p).
	MaxReviewRepairs int
	// ForgeRetryWindow is how long a job retries a forge that answers and
	// fails before it is requeued; PublishRetryWindow is the same once the
	// work is committed and only publishing remains. Neither runs while the
	// forge is away (nothing answers for it): the job waits where it is.
	ForgeRetryWindow   time.Duration
	PublishRetryWindow time.Duration
	// CheckinInterval is how often a running job's record gets a line saying
	// what its agent did since the last one (vap-bzdl). Zero turns it off.
	CheckinInterval time.Duration
}

// DefaultLimits returns the limits vapulad uses when config.json sets none.
func DefaultLimits() Limits {
	return Limits{
		LeaseTTL:            5 * time.Minute,
		MaxBatch:            4,
		MaxLaunchFailures:   3,
		MaxStarts:           10,
		MaxInfraRequeues:    3,
		ModelRetryWindow:    20 * time.Minute,
		FrontierRetryWindow: 3 * time.Minute,
		MaxRepairs:          2,
		IdleTimeout:         30 * time.Minute,
		CIPollInterval:      15 * time.Second,
		CIWaitTimeout:       15 * time.Minute,
		CIQueueTimeout:      6 * time.Hour,
		MaxRebases:          2,
		MaxCIRepairs:        3,
		MaxReviewRepairs:    2,
		ForgeRetryWindow:    2 * time.Minute,
		PublishRetryWindow:  15 * time.Minute,
		CheckinInterval:     30 * time.Minute,
	}
}

// LimitField describes one key of the "limits" section.
type LimitField struct {
	Key         string
	Description string
	// Duration is true for keys written as Go durations ("15m"), false for
	// counts.
	Duration bool
	get      func(*Limits) any
	set      func(*Limits, json.RawMessage) error
}

// Value returns the field's value in l: a time.Duration or an int.
func (f LimitField) Value(l Limits) any { return f.get(&l) }

// Zero is refused except where a field allows it: the scheduler treats a zero
// limit as "use the default", so a 0 in the file would not mean what it says.
func durationField(key, desc string, allowZero bool, p func(*Limits) *time.Duration) LimitField {
	return LimitField{Key: key, Description: desc, Duration: true,
		get: func(l *Limits) any { return *p(l) },
		set: func(l *Limits, raw json.RawMessage) error {
			var s string
			if err := json.Unmarshal(raw, &s); err != nil {
				return fmt.Errorf("limits.%s: want a duration such as \"15m\"", key)
			}
			d, err := time.ParseDuration(s)
			if err != nil || d < 0 || (d == 0 && !allowZero) {
				return fmt.Errorf("limits.%s: %q is not a positive duration", key, s)
			}
			*p(l) = d
			return nil
		}}
}

func countField(key, desc string, p func(*Limits) *int) LimitField {
	return LimitField{Key: key, Description: desc,
		get: func(l *Limits) any { return *p(l) },
		set: func(l *Limits, raw json.RawMessage) error {
			var n int
			if err := json.Unmarshal(raw, &n); err != nil || n < 1 {
				return fmt.Errorf("limits.%s: want a whole number of at least 1", key)
			}
			*p(l) = n
			return nil
		}}
}

// LimitFields lists the keys of the "limits" section in display order.
func LimitFields() []LimitField {
	return []LimitField{
		durationField("lease_ttl", "how long a claimed work item's lease lasts", false, func(l *Limits) *time.Duration { return &l.LeaseTTL }),
		countField("max_batch", "most work items one scheduler tick claims", func(l *Limits) *int { return &l.MaxBatch }),
		countField("max_launch_failures", "failed worker launches before the item goes to the owner", func(l *Limits) *int { return &l.MaxLaunchFailures }),
		countField("max_starts", "starts one job gets, across provider changes, the ladder, reviews and restarts, before it stops", func(l *Limits) *int { return &l.MaxStarts }),
		countField("max_infra_requeues", "requeues for a model server that stays down before the owner is told", func(l *Limits) *int { return &l.MaxInfraRequeues }),
		durationField("model_retry_window", "how long a turn retries a failing model server", false, func(l *Limits) *time.Duration { return &l.ModelRetryWindow }),
		durationField("frontier_retry_window", "how long a turn retries a failing frontier provider before the job moves to the next one", false, func(l *Limits) *time.Duration { return &l.FrontierRetryWindow }),
		countField("max_repairs", "repair turns for a failing verify command", func(l *Limits) *int { return &l.MaxRepairs }),
		durationField("idle_timeout", "stop a worker idle this long, unless its agent sets idle_minutes (0s: never)", true, func(l *Limits) *time.Duration { return &l.IdleTimeout }),
		durationField("ci_poll_interval", "how often a PR's CI is checked", false, func(l *Limits) *time.Duration { return &l.CIPollInterval }),
		durationField("ci_wait_timeout", "how long one check of a PR may run", false, func(l *Limits) *time.Duration { return &l.CIWaitTimeout }),
		durationField("ci_queue_timeout", "how long the checks of a PR may wait for a free runner", false, func(l *Limits) *time.Duration { return &l.CIQueueTimeout }),
		countField("max_rebases", "rebases of a PR after a merge conflict or a fast-forward-only base that moved on", func(l *Limits) *int { return &l.MaxRebases }),
		countField("max_ci_repairs", "agent rounds that fix a PR whose CI failed", func(l *Limits) *int { return &l.MaxCIRepairs }),
		countField("max_review_repairs", "agent rounds that fix what the PR reviewer asked to change", func(l *Limits) *int { return &l.MaxReviewRepairs }),
		durationField("forge_retry_window", "how long a job retries a forge that answers with errors before it is requeued; a forge that is away is waited for", false, func(l *Limits) *time.Duration { return &l.ForgeRetryWindow }),
		durationField("checkin_interval", "how often a running job's record says what its agent did since the last check-in (0s: never)", true, func(l *Limits) *time.Duration { return &l.CheckinInterval }),
		durationField("publish_retry_window", "the same, once the work is committed and only publishing remains", false, func(l *Limits) *time.Duration { return &l.PublishRetryWindow }),
	}
}

// LoadedLimits is the limits vapulad runs with and which keys config.json set.
type LoadedLimits struct {
	Limits Limits
	// Path is the config file read; FromFile names the keys it set.
	Path     string
	FromFile map[string]bool
}

// DefaultVapulaConfigPath is ~/.config/vapula/config.json.
func DefaultVapulaConfigPath() string {
	home, err := os.UserHomeDir()
	if err != nil {
		return ""
	}
	return filepath.Join(home, ".config", "vapula", "config.json")
}

// LoadLimits reads the "limits" section of the config file at path. A missing
// file or section gives the defaults; an unknown key or a bad value is an
// error, so a typo does not silently leave a default in place.
func LoadLimits(path string) (LoadedLimits, error) {
	out := LoadedLimits{Limits: DefaultLimits(), Path: path, FromFile: map[string]bool{}}
	if path == "" {
		return out, nil
	}
	raw, err := os.ReadFile(path)
	if os.IsNotExist(err) {
		return out, nil
	}
	if err != nil {
		return out, err
	}
	var file struct {
		Limits map[string]json.RawMessage `json:"limits"`
	}
	if err := json.Unmarshal(raw, &file); err != nil {
		return out, fmt.Errorf("%s: %w", path, err)
	}
	fields := map[string]LimitField{}
	for _, f := range LimitFields() {
		fields[f.Key] = f
	}
	for key, val := range file.Limits {
		f, ok := fields[key]
		if !ok {
			return out, fmt.Errorf("%s: unknown key limits.%s", path, key)
		}
		if err := f.set(&out.Limits, val); err != nil {
			return out, fmt.Errorf("%s: %w", path, err)
		}
		out.FromFile[key] = true
	}
	return out, nil
}

// FormatDuration writes d the way a person would put it in the config file:
// "15m" rather than time.Duration's "15m0s".
func FormatDuration(d time.Duration) string {
	s := d.String()
	if strings.HasSuffix(s, "m0s") {
		s = strings.TrimSuffix(s, "0s")
	}
	if strings.HasSuffix(s, "h0m") {
		s = strings.TrimSuffix(s, "0m")
	}
	return s
}
