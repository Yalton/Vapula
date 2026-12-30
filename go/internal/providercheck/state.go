package providercheck

import (
	"encoding/json"
	"errors"
	"io/fs"
	"os"
	"slices"
	"time"
)

// DailyChecks is how many checks that use allowance may run in 24 hours
// (the owner, 2026-12-29).
const DailyChecks = 4

// keepFailed bounds the failed builds remembered.
const keepFailed = 20

// State is what checks remember between deploys.
type State struct {
	Checks []time.Time `json:"checks"`
	Failed []string    `json:"failed"`
}

// LoadState reads path; a missing file is an empty state.
func LoadState(path string) (State, error) {
	var s State
	raw, err := os.ReadFile(path)
	if errors.Is(err, fs.ErrNotExist) {
		return s, nil
	}
	if err != nil {
		return s, err
	}
	return s, json.Unmarshal(raw, &s)
}

// Save writes the state to path.
func (s State) Save(path string) error {
	raw, err := json.Marshal(s)
	if err != nil {
		return err
	}
	return os.WriteFile(path, raw, 0o600)
}

// OverCap reports whether the day's checks are used up.
func (s *State) OverCap(now time.Time) bool {
	s.Checks = slices.DeleteFunc(s.Checks, func(t time.Time) bool { return now.Sub(t) >= 24*time.Hour })
	return len(s.Checks) >= DailyChecks
}

// Record notes how the check of build ended: a failed build is not checked
// again, and a build that passed is forgotten as failed.
func (s *State) Record(build string, blocked bool) {
	s.Failed = slices.DeleteFunc(s.Failed, func(b string) bool { return b == build })
	if blocked {
		s.Failed = append(s.Failed, build)
		if len(s.Failed) > keepFailed {
			s.Failed = s.Failed[len(s.Failed)-keepFailed:]
		}
	}
}
