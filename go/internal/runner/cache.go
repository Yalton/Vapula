package runner

import (
	"fmt"
	"regexp"
	"sort"
	"sync"
	"time"
)

var reCacheName = regexp.MustCompile(`^[a-z0-9][a-z0-9_-]{0,31}$`)

// CacheManager tracks repo-scoped cache volumes and warm working-tree slots.
type CacheManager struct {
	mu    sync.Mutex
	slots map[string]time.Time // slotKey -> lastUsed
}

// NewCacheManager creates a CacheManager.
func NewCacheManager() *CacheManager {
	return &CacheManager{slots: make(map[string]time.Time)}
}

// CacheVolumeName returns a deterministic Docker volume name scoped to repo and cache name.
func CacheVolumeName(repo, cacheName string) (string, error) {
	if !reCacheName.MatchString(cacheName) {
		return "", fmt.Errorf("invalid cache name %q", cacheName)
	}
	return fmt.Sprintf("vapula-cache-%s-%s", CacheScope(repo), cacheName), nil
}

// SlotVolumeName returns the Docker volume name for a warm working-tree slot.
func SlotVolumeName(slotKey string) string {
	return "vapula-slot-" + slotKey
}

// TouchSlot records recent use of slotKey.
func (m *CacheManager) TouchSlot(slotKey string, now time.Time) {
	if slotKey == "" {
		return
	}
	m.mu.Lock()
	m.slots[slotKey] = now
	m.mu.Unlock()
}

// ActiveSlots returns sorted slot keys currently warm on this runner.
func (m *CacheManager) ActiveSlots() []string {
	m.mu.Lock()
	defer m.mu.Unlock()
	out := make([]string, 0, len(m.slots))
	for k := range m.slots {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}

// PruneOlderThan removes tracked slots older than cutoff and returns pruned keys.
func (m *CacheManager) PruneOlderThan(cutoff time.Time) []string {
	m.mu.Lock()
	defer m.mu.Unlock()
	var pruned []string
	for k, ts := range m.slots {
		if ts.Before(cutoff) {
			delete(m.slots, k)
			pruned = append(pruned, k)
		}
	}
	sort.Strings(pruned)
	return pruned
}
