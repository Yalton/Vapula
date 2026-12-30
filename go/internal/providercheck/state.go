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

// State is what checks remember between deploys.
type State struct {
	Checks []time.Time `json:"checks"`
	Failed []string    `json:"failed"`
	// CapAlerted is when a skip over the cap was last filed.
	CapAlerted time.Time `json:"cap_alerted"`
}

// LoadState reads path; a missing file is an empty state, and so is one that
// cannot be read, which is also an error.
func LoadState(path string) (State, error) {
	var s State
	raw, err := os.ReadFile(path)
	if errors.Is(err, fs.ErrNotExist) {
		return s, nil
	}
	if err != nil {
		return s, err
	}
	if err := json.Unmarshal(raw, &s); err != nil {
		return State{}, err
	}
	return s, nil
}

// Save writes the state to path, whole or not at all.
func (s State) Save(path string) error {
	raw, err := json.Marshal(s)
	if err != nil {
		return err
	}
	if err := os.WriteFile(path+".new", raw, 0o600); err != nil {
		return err
	}
	return os.Rename(path+".new", path)
}

// AlertCap reports whether this skip over the cap is filed: once a day.
func (s *State) AlertCap(now time.Time) bool {
	if now.Sub(s.CapAlerted) < 24*time.Hour {
		return false
	}
	s.CapAlerted = now
	return true
}

// OverCap reports whether the day's checks are used up.
func (s *State) OverCap(now time.Time) bool {
	s.Checks = slices.DeleteFunc(s.Checks, func(t time.Time) bool { return now.Sub(t) >= 24*time.Hour })
	return len(s.Checks) >= DailyChecks
}
